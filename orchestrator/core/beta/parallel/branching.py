# Copyright 2019-2026 SURF, GÉANT, ESnet.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Branch execution support for the worker executor.

Handles the fork step a branching step creates, the per-branch step log, the relations between the fork and its branch
steps, and the result of each branch. The executor in :mod:`orchestrator.core.beta.parallel.executor` builds on this.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import NamedTuple
from uuid import UUID

import structlog
from psycopg.errors import UniqueViolation
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import contains_eager, joinedload

from orchestrator.core.db import ProcessStepTable, db
from orchestrator.core.db.database import transactional
from orchestrator.core.db.models import BRANCH_POSITION_CONSTRAINT_NAME, ProcessStepRelationTable
from orchestrator.core.services.processes import pop_internal_state_keys, set_step_times
from orchestrator.core.types import ErrorDict
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.utils.errors import error_state_to_dict
from orchestrator.core.workflow import (
    STEP_STARTED_AT_KEY,
    BranchKind,
    Complete,
    Failed,
    Process,
    Step,
    StepList,
    StepLogFuncInternal,
    StepStatus,
    Success,
    Suspend,
    _without_engine_paused,
    done,
    is_step_group_in_progress,
    make_step_function,
)
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


class BranchProgress(StrEnum):
    """How far a branch has got, told by its latest row."""

    #: The latest row is a Start or a Resumed row: the branch has not run a step since it started or was resumed.
    PENDING = "pending"
    #: The latest row is a step that succeeded or was skipped: the next step of the branch has to run.
    RUNNING = "running"
    #: The latest row is a Paused row: the branch stopped at its next step because the workflow engine is paused, and
    #: waits for an unpause to send it again.
    PAUSED = "paused"
    #: The latest row is the Done row that a branch writes after its last step.
    DONE = "done"
    #: The latest row is a step that did not succeed: the branch ends there.
    FAILED = "failed"

    @property
    def is_finished(self) -> bool:
        """Whether the branch has ended, successfully or not, so that it does not have to run again."""
        return self in (BranchProgress.DONE, BranchProgress.FAILED)

    @property
    def is_stopped(self) -> bool:
        """Whether the branch has no step to run: it has ended, or it is paused until an unpause sends it again."""
        return self.is_finished or self is BranchProgress.PAUSED


#: The progress a step row implies. A branch supports no state but success and failure, so a status that is not listed
#: (waiting, suspend, abort, ...) ends the branch as a failure. Counting the finished branches and resolving the fork
#: both read this table, so they cannot disagree.
_PROGRESS_BY_STATUS: dict[StepStatus, BranchProgress] = {
    StepStatus.SUCCESS: BranchProgress.RUNNING,
    StepStatus.SKIPPED: BranchProgress.RUNNING,
    StepStatus.COMPLETE: BranchProgress.DONE,
}


#: The steps that give the Paused and the Resumed row of a branch their name. They never run: a branch logs them with
#: the result that gives the row its status.
_PAUSED_STEP = make_step_function(lambda state: Suspend(state), "Paused")
_RESUMED_STEP = make_step_function(lambda state: Success(state), "Resumed")

#: The key in the state of a Paused or a Resumed row that tells it from a step of the branch with the same name and
#: status. Only the writers of those rows set it, and a branch continues from the state of a step row, so no step sees
#: it.
BRANCH_MARKER_KEY = "__branch_marker"
_PAUSED_MARKER = "paused"
_RESUMED_MARKER = "resumed"


def branch_step_name(branch_index: int, step_name: str) -> str:
    """Return the name of a branch step's row in the process log.

    Args:
        branch_index: Index of the branch the step belongs to.
        step_name: Name of the step itself.

    Returns:
        The step name prefixed with the branch, for example ``"[Branch 0] Provision"``.
    """
    return f"[Branch {branch_index}] {step_name}"


def reconstruct_branch(parallel_step: Step, branch_index: int) -> StepList:
    """Return the step list to run for ``branch_index`` of ``parallel_step``, for a Celery worker.

    Args:
        parallel_step: A step created by :func:`orchestrator.core.beta.parallel.dsl.parallel` or
            :func:`orchestrator.core.beta.parallel.dsl.map_parallel`.
        branch_index: Zero-based index of the branch to reconstruct.

    Raises:
        ValueError: If ``parallel_step`` doesn't fan out, so it has no branch to reconstruct.
        IndexError: If ``branch_index`` is out of range (static parallel only).
    """
    if parallel_step.branching is None:
        raise ValueError(f"Step '{parallel_step.name}' is not a parallel step")
    return parallel_step.branching.reconstruct_branch(branch_index)


class BranchPositionChangedError(Exception):
    """The branch has a row after the row that a step logger of the branch expected to write after."""


class BranchPauseError(Exception):
    """The Paused row of a branch could not be written: the step that the paused engine did not run has no row."""


class BranchStepGroupError(Exception):
    """A step group of a branch failed on an error that escaped the log of its sub steps, with the state of that error.

    Whether the row of the group is durable is not known to the logger of the branch: the branch recovers from its rows,
    as for any step whose row could not be written, see :func:`escalate_step_group_failure`.
    """

    def __init__(self, error_state: ErrorDict) -> None:
        super().__init__(error_state.get("error"))
        self.error_state = error_state


def _takes_a_written_branch_position(error: IntegrityError) -> bool:
    """Return whether ``error`` is a relation row that takes a position in its branch that another row has."""
    return (
        isinstance(error.orig, UniqueViolation) and error.orig.diag.constraint_name == BRANCH_POSITION_CONSTRAINT_NAME
    )


def _latest_branch_relation(
    fork_step_id: UUID, branch_index: int, *, without_markers: bool = False
) -> ProcessStepRelationTable:
    """Return the relation row with the highest ``order_id`` of ``branch_index``, with its step row loaded.

    With ``without_markers`` the Paused and the Resumed rows are left out: the row of the latest step is returned.
    """
    stmt = (
        select(ProcessStepRelationTable)
        .where(
            ProcessStepRelationTable.parent_step_id == fork_step_id,
            ProcessStepRelationTable.branch_index == branch_index,
        )
        .order_by(ProcessStepRelationTable.order_id.desc())
        .limit(1)
    )
    if without_markers:
        stmt = (
            stmt.join(ProcessStepRelationTable.child_step)
            .where(~ProcessStepTable.state.has_key(BRANCH_MARKER_KEY))
            .options(contains_eager(ProcessStepRelationTable.child_step))
        )
    else:
        stmt = stmt.options(joinedload(ProcessStepRelationTable.child_step))
    return db.session.execute(stmt).scalar_one()


def _latest_step_relation(latest_relation: ProcessStepRelationTable) -> ProcessStepRelationTable:
    """Return the relation of the row that a step of the branch wrote last, given the latest relation of the branch.

    That is ``latest_relation`` itself unless it is a Paused or a Resumed row, which no step wrote: the branch is then
    read again for the step row before them, the Start row at the earliest.
    """
    if _marker_of(latest_relation) is None:
        return latest_relation
    return _latest_branch_relation(latest_relation.parent_step_id, latest_relation.branch_index, without_markers=True)


def make_branch_dblogstep(
    process_id: UUID,
    parent_step_id: UUID,
    branch_index: int,
    current_user: str,
    latest_order_id: int,
) -> StepLogFuncInternal:
    """Create a step logger for a parallel branch that writes its own ProcessStepTable rows.

    Each branch step is persisted individually and linked to the parent fork step
    via ProcessStepRelationTable. The logger flushes but does not commit: it runs inside the transaction that
    ``_exec_step`` opens around it, which commits. A row that cannot be written therefore raises from that
    transaction.

    The logger writes its rows after the row at ``latest_order_id``, the latest row of the branch when the logger is
    created (see :attr:`BranchPosition.order_id`), so ``branch_progress`` finds the row it wrote last as the latest.
    Every row of a branch takes the position right after the latest row, so the positions of a branch have no gaps,
    and the database keeps one row per position (``uq_process_step_relations_branch_position``). A row is therefore
    written only while the row before it is the latest row of the branch, whatever the isolation level: when another
    worker that runs the same branch wrote a row there first, the write raises :class:`BranchPositionChangedError`.
    A logger whose write raised is not used again; its caller reads the position of the branch again and creates a
    new logger there.

    A step group logs all its sub-steps into one row, with the state keys that the main log reads: the name and
    importance of the group, and ``__remove_keys``. ``__replace_last_state`` updates the latest step row of the branch
    instead of adding one: the row of the group, also when a Paused and a Resumed row come after it. It raises
    :class:`BranchPositionChangedError` when the latest row of the branch is not the row this logger wrote last.
    Updating a row takes no new position, so the database cannot refuse it: the check reads the latest row, and a
    worker that writes a row right after that read is not noticed. The Start row is never replaced: a step that asks
    for it as the first step of a branch gets a row of its own.

    The failure of a step group whose write of a sub step raised is not logged by this logger: see
    :func:`escalate_step_group_failure`.
    """
    latest_order_id_written = latest_order_id

    def replace_latest_row(p: Process, state: State, importance: str, step_start_time: float | None) -> Process | None:
        latest_relation = _latest_branch_relation(parent_step_id, branch_index)
        if latest_relation.order_id != latest_order_id_written:
            raise BranchPositionChangedError(
                f"Branch {branch_index} has a row at order_id {latest_relation.order_id}, not {latest_order_id_written}"
            )
        latest_step_relation = _latest_step_relation(latest_relation)
        if _is_start_row(latest_step_relation):
            return None
        child_step = latest_step_relation.child_step
        child_step.status = p.status
        child_step.state = state
        child_step.importance = importance
        previous_start = child_step.started_at
        set_step_times(child_step, step_start_time)
        # A step group that resumes has a new start time. The row keeps its earlier start time.
        if previous_start is not None:
            child_step.started_at = min(previous_start, child_step.started_at)
        db.session.flush()
        return p.__class__(child_step.state)

    def branch_dblogstep(step_: Step, p: Process) -> Process:
        nonlocal latest_order_id_written
        state = p.unwrap()
        step_name, importance_override, replaces_latest_row = pop_internal_state_keys(state, step_.name)
        importance = importance_override or step_.importance
        # The step logger of the main log pops this key as well. The row must not store it.
        step_start_time = state.pop(STEP_STARTED_AT_KEY, None)
        if replaces_latest_row and (replaced := replace_latest_row(p, state, importance, step_start_time)) is not None:
            return replaced

        order_id = latest_order_id_written + 1
        child_step = ProcessStepTable(
            process_id=process_id,
            name=branch_step_name(branch_index, step_name),
            importance=importance,
            status=p.status,
            state=state,
            created_by=current_user,
        )
        set_step_times(child_step, step_start_time)
        db.session.add(child_step)
        db.session.flush()
        db.session.add(
            ProcessStepRelationTable(
                parent_step_id=parent_step_id,
                child_step_id=child_step.step_id,
                order_id=order_id,
                branch_index=branch_index,
            )
        )
        try:
            db.session.flush()
        except IntegrityError as e:
            if _takes_a_written_branch_position(e):
                raise BranchPositionChangedError(f"Branch {branch_index} has a row at order_id {order_id}") from e
            raise
        latest_order_id_written = order_id
        return p.__class__(child_step.state)

    return branch_dblogstep


def log_branch_step_failure(
    dblogstep: StepLogFuncInternal, step_: Step, error: Exception, replaces_latest_row: bool = False
) -> Process:
    """Write the failure of ``step_`` as its row in the branch, in a transaction of its own.

    Mirrors ``safe_logstep``: a step row that could not be written, at a flush or at the commit, is written again as a
    failed row. The same row is written for a step that raised before its result could be logged. ``dblogstep`` is
    created at the position the caller read after the failure, so the failed row is written only at that position.
    A step group that is in progress has its row already, which the failure replaces: ``replaces_latest_row``.
    """
    error_state = error.error_state if isinstance(error, BranchStepGroupError) else error_state_to_dict(error)
    with transactional(db, logger):
        return dblogstep(step_, Failed(error_state | ({"__replace_last_state": True} if replaces_latest_row else {})))


def escalate_step_group_failure(dblogstep: StepLogFuncInternal) -> StepLogFuncInternal:
    """Wrap ``dblogstep``, the step logger of a branch, so that a step group that failed on an escaped error recovers.

    The log of a sub step that raised escapes the group, and the step around the group turns it into a failed result
    without ``__replace_last_state``, which the logger cannot tell from a failed step. Whether the row of the group is
    durable is known to the rows only, read after the rollback, so that result is not logged here: it is raised, and
    the branch recovers as for a step whose row raised
    (:func:`orchestrator.core.beta.parallel.executor._recover_branch`). A position conflict is raised as such, so that
    it is recognised again. The step logger of the group's sub steps is not wrapped.
    """

    def log(step_: Step, p: Process) -> Process:
        state = p.unwrap()
        if step_.sub_steps is None or not p.isfailed() or state.get("__replace_last_state"):
            return dblogstep(step_, p)
        if state.get("class") == BranchPositionChangedError.__name__:
            raise BranchPositionChangedError(state.get("error"))
        raise BranchStepGroupError(state)

    return log


def log_branch_done(dblogstep: StepLogFuncInternal, result: Process) -> Process:
    """Write the Done row of a branch from ``result``, the result of its last step, in a transaction of its own.

    The row holds the state as the last step left it: the ``done`` step is not run, so its row gets no start time of
    its own.
    """
    with transactional(db, logger):
        return dblogstep(done[0], Complete(result.unwrap()))


def log_branch_paused(dblogstep: StepLogFuncInternal, result: Process) -> Process:
    """Write the Paused row of a branch from ``result``, the paused result of its next step.

    The row holds the state the branch stopped with, which is ``result`` without the marker it carries in memory, and
    the marker of the row. A branch that stopped in a step group keeps the marker of the group in the state. Does not
    commit: the caller holds the lock of the fork row, see :func:`orchestrator.core.beta.parallel.executor._log_pause`.
    """
    state = _without_engine_paused(result).unwrap()
    return dblogstep(_PAUSED_STEP, Suspend(state | {BRANCH_MARKER_KEY: _PAUSED_MARKER}))


def write_branch_resumed_rows(process_id: UUID, fork_step_id: UUID, current_user: str) -> list[int]:
    """Write the Resumed row of every branch of a fork whose latest row is its Paused row, and return their indices.

    A Resumed row takes the position right after the Paused row, so a branch that is sent again continues from there.
    Once it is written, the branch is not paused any more: a second call writes nothing for it. A branch that a worker
    wrote a row of after the rows were read is not paused any more either, and is left out.

    Does not commit: the caller holds the lock of the fork row, and commits before it sends the branches.
    """
    paused = [
        history[0]
        for history in _branch_histories(_select_branch_relations(fork_step_id)).values()
        if _progress_of(history) is BranchProgress.PAUSED
    ]
    return [
        relation.branch_index
        for relation in paused
        if _write_branch_resumed_row(process_id, fork_step_id, relation, current_user)
    ]


def _write_branch_resumed_row(
    process_id: UUID, fork_step_id: UUID, paused_relation: ProcessStepRelationTable, current_user: str
) -> bool:
    """Write the Resumed row of a branch after ``paused_relation``, its Paused row, and return whether it was written.

    The row is not written when the position after the Paused row was taken meanwhile. The attempt is a savepoint, so
    the refused write leaves the other rows of the transaction as they are.
    """
    dblogstep = make_branch_dblogstep(
        process_id, fork_step_id, paused_relation.branch_index, current_user, paused_relation.order_id
    )
    state = paused_relation.child_step.state | {BRANCH_MARKER_KEY: _RESUMED_MARKER}
    try:
        with db.session.begin_nested():
            dblogstep(_RESUMED_STEP, Success(state))
    except BranchPositionChangedError:
        logger.info("Another worker wrote a row of the branch first", branch_index=paused_relation.branch_index)
        return False
    return True


def write_branch_start_rows(
    process_id: UUID,
    fork_step_id: UUID,
    initial_state: State,
    item_seeds: list[State] | None,
    branch_indices: Sequence[int],
    current_user: str,
) -> None:
    """Write the Start row of every branch in ``branch_indices``, each with its relation row.

    The Start row is the first row of a branch, at ``order_id`` 0: the fork is new, and it inherits only the branches
    that need no Start row. Its own ``state`` holds the item seed of the branch, which is an empty state for
    ``parallel()``: it shows which item the branch handles. The relation row holds the full input of the branch in
    ``seed_state``: the state the parallel step got, merged with the item seed. A branch task reads its input from
    there, so its message needs only ids.

    Does not commit: the caller writes the fork row in the same transaction.
    """
    start_rows = [
        ProcessStepTable(
            process_id=process_id,
            name=branch_step_name(branch_index, "Start"),
            status=StepStatus.SUCCESS,
            state=item_seeds[branch_index] if item_seeds is not None else {},
            created_by=current_user,
        )
        for branch_index in branch_indices
    ]
    db.session.add_all(start_rows)
    db.session.flush()

    db.session.add_all(
        ProcessStepRelationTable(
            parent_step_id=fork_step_id,
            child_step_id=start_row.step_id,
            order_id=0,
            branch_index=branch_index,
            seed_state=initial_state | start_row.state,
        )
        for branch_index, start_row in zip(branch_indices, start_rows, strict=True)
    )


def _select_branch_relations(fork_step_id: UUID, branch_index: int | None = None) -> Sequence[ProcessStepRelationTable]:
    """Return the relations of ``fork_step_id``, latest step first within each branch.

    The ``child_step`` is eagerly loaded because it is ``lazy="raise"``; callers read its status and state. One query
    serves both the latest result per branch and the relations to inherit on a retry. Only the relations of
    ``branch_index`` are returned when it is given.
    """
    stmt = (
        select(ProcessStepRelationTable)
        .where(ProcessStepRelationTable.parent_step_id == fork_step_id)
        .options(joinedload(ProcessStepRelationTable.child_step))
        .order_by(ProcessStepRelationTable.branch_index, ProcessStepRelationTable.order_id.desc())
    )
    if branch_index is not None:
        stmt = stmt.where(ProcessStepRelationTable.branch_index == branch_index)
    return db.session.execute(stmt).scalars().all()


def _branch_histories(relations: Iterable[ProcessStepRelationTable]) -> dict[int, list[ProcessStepRelationTable]]:
    """Return, per branch index, the relation rows of the branch latest first, from relations ordered that way."""
    return {
        branch_index: list(history)
        for branch_index, history in itertools.groupby(relations, key=lambda rel: rel.branch_index)
    }


def _marker_of(relation: ProcessStepRelationTable) -> str | None:
    """Return the marker of the row that ``relation`` points at: ``"paused"`` or ``"resumed"``, ``None`` for a step.

    Only the Paused and the Resumed row that the engine pause writes have a marker, so a step of the branch that is
    named "Paused" is a step like any other, as a step that is named "Start" is not the Start row (see
    :func:`_is_start_row`).
    """
    return relation.child_step.state.get(BRANCH_MARKER_KEY)


def _step_relations(history: Sequence[ProcessStepRelationTable]) -> list[ProcessStepRelationTable]:
    """Return the relations of ``history``, the rows of a branch latest first, without its Paused and Resumed rows."""
    return [relation for relation in history if _marker_of(relation) is None]


def _is_start_row(relation: ProcessStepRelationTable) -> bool:
    """Return whether ``relation`` points at the Start row of its branch.

    The relation row of a Start row is the only one that holds a seed, so a step of the branch that is named "Start"
    as well is not mistaken for it.
    """
    return relation.seed_state is not None


def _progress(latest_step_is_start: bool, latest_step_status: str, latest_marker: str | None) -> BranchProgress:
    """Return how far a branch has got, from what its latest rows say.

    The Paused and the Resumed row are markers, not steps: the branch is as far as its latest step row says, with two
    exceptions for a branch that still has a step to run. When its latest row is a Paused row it is paused, and when it
    is a Resumed row it may run. A step group that goes on after a Resumed row updates its own row, so a failure
    there is the failure of the branch, whatever the latest row is.

    Args:
        latest_step_is_start: Whether the latest step row, the latest row that is no marker, is the Start row.
        latest_step_status: The status of the latest step row.
        latest_marker: The marker of the latest row of the branch, ``None`` when that row is a step.
    """
    progress = (
        BranchProgress.PENDING
        if latest_step_is_start
        else _PROGRESS_BY_STATUS.get(StepStatus(latest_step_status), BranchProgress.FAILED)
    )
    if latest_marker is None or progress not in (BranchProgress.PENDING, BranchProgress.RUNNING):
        return progress
    return BranchProgress.PAUSED if latest_marker == _PAUSED_MARKER else BranchProgress.PENDING


def _progress_of(history: Sequence[ProcessStepRelationTable]) -> BranchProgress:
    """Return how far a branch has got, from its relation rows latest first, see :func:`_progress`."""
    latest_step = _step_relations(history)[0]
    return _progress(_is_start_row(latest_step), latest_step.child_step.status, _marker_of(history[0]))


def is_branch_resumed(fork_step_id: UUID, branch_index: int) -> bool:
    """Return whether a branch waits for the task that an unpause sent: its latest row is a Resumed row and it may run.

    A step group that goes on after a Resumed row updates its own row, so the Resumed row stays the latest row of a
    branch that failed in that group. That branch has ended and waits for no task.
    """
    with transactional(db, logger):
        relations = _select_branch_relations(fork_step_id, branch_index)
        return _marker_of(relations[0]) == _RESUMED_MARKER and _progress_of(relations) is BranchProgress.PENDING


class _ProgressRow(NamedTuple):
    """What the classification of a branch needs of one of its rows: no state, and no seed."""

    branch_index: int
    step_id: UUID
    status: str
    #: The marker of a Paused or a Resumed row, ``None`` for the row of a step.
    marker: str | None
    is_start: bool


def _select_progress_rows(fork_step_id: UUID) -> Sequence[_ProgressRow]:
    """Return the two rows per branch that tell how far it has got, latest first within each branch.

    Those are its latest row and its latest step row, the latest row that is no marker: the same row when the latest
    row is a step. The database picks them, and reads from them only their status, the marker of their state and
    whether their relation row has a seed, so neither the state nor the seed of any row is sent.
    """
    # The marker of a Paused or a Resumed row, as text. It is NULL for the row of a step.
    marker = ProcessStepTable.state[BRANCH_MARKER_KEY].astext
    # Rank the rows of each branch of the fork, latest first. The query does not send the state or the seed of a row.
    ranked = (
        select(
            ProcessStepRelationTable.branch_index,
            ProcessStepRelationTable.order_id,
            ProcessStepRelationTable.child_step_id.label("step_id"),
            ProcessStepTable.status,
            marker.label("marker"),
            # Only the Start row of a branch has a seed.
            ProcessStepRelationTable.seed_state.isnot(None).label("is_start"),
            # The value is 1 for the latest row of the branch. That row can be a marker or a step.
            func.row_number()
            .over(partition_by=ProcessStepRelationTable.branch_index, order_by=ProcessStepRelationTable.order_id.desc())
            .label("latest"),
            # The rows of a branch are in two groups: markers and steps. The query ranks each group separately.
            # The value is 1 for the latest marker row and for the latest step row.
            func.row_number()
            .over(
                partition_by=[ProcessStepRelationTable.branch_index, marker.is_(None)],
                order_by=ProcessStepRelationTable.order_id.desc(),
            )
            .label("latest_of_its_kind"),
        )
        .join(ProcessStepTable, ProcessStepRelationTable.child_step_id == ProcessStepTable.step_id)
        .where(ProcessStepRelationTable.parent_step_id == fork_step_id)
        .subquery()
    )
    # For each branch, keep the latest row and the latest step row. These can be the same row.
    stmt = (
        select(ranked.c.branch_index, ranked.c.step_id, ranked.c.status, ranked.c.marker, ranked.c.is_start)
        .where(or_(ranked.c.latest == 1, and_(ranked.c.marker.is_(None), ranked.c.latest_of_its_kind == 1)))
        .order_by(ranked.c.branch_index, ranked.c.order_id.desc())
    )
    return [_ProgressRow(*row) for row in db.session.execute(stmt)]


def branch_progress(fork_step_id: UUID) -> dict[int, tuple[BranchProgress, UUID]]:
    """Return, per branch index, how far the branch has got and the ``step_id`` of the latest step row that tells so.

    The latest step row of a branch is the one with the highest ``order_id`` that is not a Paused or a Resumed row,
    which no step wrote. A branch without a row is not in the result. The rows are not loaded: a caller that needs the
    state of a row loads that row.

    Args:
        fork_step_id: Step ID of the fork the branches belong to.
    """
    histories = itertools.groupby(_select_progress_rows(fork_step_id), key=lambda row: row.branch_index)
    return {branch_index: _progress_and_latest_step(list(rows)) for branch_index, rows in histories}


def _progress_and_latest_step(rows: Sequence[_ProgressRow]) -> tuple[BranchProgress, UUID]:
    """Return the progress of a branch and the id of its latest step row, from its rows latest first."""
    latest_step = next(row for row in rows if row.marker is None)
    return _progress(latest_step.is_start, latest_step.status, rows[0].marker), latest_step.step_id


class BranchPosition(NamedTuple):
    """Where a branch is: how far it has got, the state it continues with and how many steps it has run."""

    progress: BranchProgress
    #: The state to continue with: the seed of the branch, or the state of the latest step row of the latest attempt.
    state: State
    #: The number of steps the latest attempt has finished, which is the position in the step list of the branch. A
    #: step group that is in progress is not finished: it is the step at this position.
    steps_done: int
    #: The ``order_id`` of the latest row of the branch: the next row of the branch is written after it.
    order_id: int
    #: Whether the latest row is a step group that stopped before its last sub-step. The group runs again, from the
    #: sub-step after the one that its row names, and replaces that row.
    step_group_in_progress: bool = False
    #: Whether the latest row is a Paused or a Resumed row, which no step of the branch wrote.
    latest_row_is_marker: bool = False


def branch_position(fork_step_id: UUID, branch_index: int, branch: StepList) -> BranchPosition:
    """Return where ``branch_index`` of a fork is, from the rows of that branch.

    The latest attempt of a branch is everything after its latest Start row. The branch continues after the last step
    row of that attempt, with the state of that row, or with the seed of the Start row when the attempt has no step row.
    The Start row of a branch holds the input of the branch in the ``seed_state`` of its relation row. A Paused and a
    Resumed row are markers, not steps (see :func:`_marker_of`): the branch continues after the last step, from the
    state of its row, and the next row is written after the markers (``order_id``). When that last step row is that
    of the step group at its position in ``branch`` and the group has not run its last sub-step (see
    :func:`orchestrator.core.workflow.is_step_group_in_progress`), the group is the step the branch continues with, not
    one it has finished: the state of its row tells where the group goes on. A row of a plain step, or one with the
    marker of another group, is a finished step, whatever state it carries.

    Args:
        fork_step_id: Step ID of the fork the branch belongs to.
        branch_index: Index of the branch.
        branch: The steps of the branch, to tell which step the latest row belongs to.

    Raises:
        ValueError: If the fork has no Start row for the branch, so there is nothing to run the branch with.
    """
    with transactional(db, logger):
        # Get the rows of the latest attempt. These are the rows after the latest Start row. The latest row is first.
        relations = _select_branch_relations(fork_step_id, branch_index)
        attempt = list(itertools.takewhile(lambda rel: not _is_start_row(rel), relations))
        if len(attempt) == len(relations):
            raise ValueError(f"Fork step {fork_step_id} has no Start row for branch {branch_index}")

        # Get the step rows of that attempt, without the markers. Then get the latest step row.
        steps_done = len(steps := _step_relations(attempt))
        latest_step = steps[0].child_step if steps else None
        latest_process = Process.from_status(StepStatus(latest_step.status), latest_step.state) if latest_step else None

        # Find if the latest step row is a step group that did not finish. The Done row is after the last step, thus no
        # step of the branch has the position of the Done row.
        step_of_latest_row = branch[steps_done - 1 : steps_done] if steps_done > 0 else []
        in_progress = (
            latest_process is not None
            and bool(step_of_latest_row)
            and is_step_group_in_progress(latest_process, step_of_latest_row[0])
        )

        return BranchPosition(
            _progress_of(relations),
            latest_step.state if latest_step else relations[len(attempt)].seed_state,
            steps_done - in_progress,
            relations[0].order_id,
            step_group_in_progress=in_progress,
            latest_row_is_marker=_marker_of(relations[0]) is not None,
        )


def pending_branch_indices(fork_step_id: UUID, n_branches: int) -> list[int]:
    """Return the indices of the branches of a fork that still have to run, in branch order.

    A branch has to run unless it is done or failed in this fork. A branch that a retry inherits from an earlier fork
    keeps its rows, including its Done row, so it does not have to run.

    Args:
        fork_step_id: Step ID of the fork the branches belong to.
        n_branches: Number of branches of the fork.
    """
    progress = branch_progress(fork_step_id)
    return [
        branch_index
        for branch_index in range(n_branches)
        if branch_index not in progress or not progress[branch_index][0].is_finished
    ]


def _inherited_branch_relations(
    process_id: UUID, name: str, branch_kind: BranchKind, n_branches: int
) -> list[ProcessStepRelationTable]:
    """Return the relation rows that a new fork of a parallel step inherits from its latest failed fork.

    Those are all rows of the branches that ended with their Done row in that fork, as they were recorded there: the
    latest step of each branch determines its result, and the earlier ones are its history. Only a branch the new
    attempt still has (``n_branches``) is inherited. Without a failed fork there is nothing to inherit.
    """
    prior_failed_id = db.session.scalars(
        select(ProcessStepTable.step_id)
        .where(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.name == name,
            ProcessStepTable.branch_kind == branch_kind,
            ProcessStepTable.status == StepStatus.FAILED,
        )
        .order_by(ProcessStepTable.completed_at.desc())
        .limit(1)
    ).first()
    if prior_failed_id is None:
        return []

    relations = _select_branch_relations(prior_failed_id)
    done_branches = {
        idx
        for idx, history in _branch_histories(relations).items()
        if idx < n_branches and _progress_of(history) is BranchProgress.DONE
    }
    return [rel for rel in relations if rel.branch_index in done_branches]


def create_fork_step(
    *,
    process_id: UUID,
    name: str,
    branch_kind: BranchKind,
    initial_state: State,
    item_seeds: list[State] | None,
    n_branches: int,
    current_user: str,
) -> UUID:
    """Create a new fork step for this (process, branch group) and the Start row of every branch it has to run.

    Always inserts a fresh fork row — mirrors orchestrator-core's existing retry
    pattern where each new attempt of a step gets its own row, leaving prior
    failed rows untouched as history. When a prior *failed* fork for the same
    parallel group exists, its successful branch relations are inherited by the
    new fork so its relation rows and the join see the full set of finished branches; the failed/pending branches
    are re-dispatched. An inherited branch keeps the rows of the earlier fork, its Start row included, so it gets no
    new Start row. Only a branch the new attempt still has is inherited, and only when its latest row is its Done
    row: a branch that stopped anywhere else did not finish.

    The fork row's ``state`` is the state the parallel step got, without any item seed: the join writes it back
    when every branch succeeded. The fork row starts as ``waiting``, so it is not counted as a done step until a
    join resolves it. When every branch is inherited, no branch runs and nothing resolves the fork row later: it is
    created as ``success`` with every branch counted.

    The process row is not touched: the process awaits its branches once the parent has saved the result of the
    parallel step, which is what a join waits for before it continues the workflow.

    Uses a separate ``database_scope()`` session so the change is committed
    independently of the caller's transaction. This ensures the fork step and the Start rows are
    visible to the branch tasks, which run in their own database sessions.

    Returns the fork step_id (not the ORM object) to avoid stale-object issues.
    """
    with db.database_scope():
        inherited_relations = _inherited_branch_relations(process_id, name, branch_kind, n_branches)
        inherited_branches = {rel.branch_index for rel in inherited_relations}
        pending_branches = [idx for idx in range(n_branches) if idx not in inherited_branches]
        now = nowtz()
        fork_step = ProcessStepTable(
            process_id=process_id,
            name=name,
            status=StepStatus.WAITING if pending_branches else StepStatus.SUCCESS,
            state=initial_state,
            created_by=current_user,
            branch_count=n_branches,
            branch_kind=branch_kind,
            branches_completed=len(inherited_branches),
            started_at=now,
            completed_at=now,
        )
        db.session.add(fork_step)
        db.session.flush()

        # Each copy keeps its order_id. The order_id is part of the primary key, thus the sequence of the copies is not
        # important.
        db.session.add_all(
            ProcessStepRelationTable(
                parent_step_id=fork_step.step_id,
                child_step_id=rel.child_step_id,
                order_id=rel.order_id,
                branch_index=rel.branch_index,
                seed_state=rel.seed_state,
            )
            for rel in inherited_relations
        )
        write_branch_start_rows(
            process_id, fork_step.step_id, initial_state, item_seeds, pending_branches, current_user
        )
        db.session.commit()
        return fork_step.step_id
