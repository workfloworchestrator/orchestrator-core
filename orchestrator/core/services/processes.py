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
import secrets
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures.thread import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import datetime
from functools import partial
from http import HTTPStatus
from typing import Any, NamedTuple
from uuid import UUID, uuid4

import structlog
from deepmerge.merger import Merger
from deprecated import deprecated
from more_itertools import last
from pytz import utc
from requests.adapters import MaxRetryError
from sqlalchemy import ColumnElement, Select, delete, exists, select
from sqlalchemy.exc import NoResultFound, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased, joinedload, selectinload
from sqlalchemy.orm.strategy_options import _AbstractLoad

from nwastdlib.ex import show_ex
from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.api.error_handling import raise_status
from orchestrator.core.db import (
    EngineSettingsTable,
    ProcessStepTable,
    ProcessSubscriptionTable,
    ProcessTable,
    db,
)
from orchestrator.core.db.database import transactional
from orchestrator.core.db.models import FAILED_REASON_LENGTH, TRACEBACK_LENGTH, ProcessStepRelationTable
from orchestrator.core.distlock import distlock_manager
from orchestrator.core.distlock.distlock_manager import DistLock
from orchestrator.core.schemas.engine_settings import WorkerStatus
from orchestrator.core.search.core.types import EntityType
from orchestrator.core.search.indexing.hooks import index_entity, index_process_and_subscriptions
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.input_state import store_input_state
from orchestrator.core.services.process_subscription import store_process_subscription_relation
from orchestrator.core.services.workflows import get_workflow_by_name
from orchestrator.core.settings import ExecutorType, app_settings
from orchestrator.core.types import BroadcastFunc
from orchestrator.core.utils.auth import AuthContext
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.utils.errors import (
    ApiException,
    InconsistentDataError,
    StartPredicateError,
    WorkflowNotAuthorizedError,
    WorkflowNotFoundError,
    error_state_to_dict,
)
from orchestrator.core.utils.json import json_dumps, json_loads
from orchestrator.core.websocket import (
    broadcast_invalidate_status_counts,
    broadcast_process_update_to_websocket,
    broadcast_process_update_to_websocket_async,
)
from orchestrator.core.workflow import (
    CALLBACK_TOKEN_KEY,
    DEFAULT_CALLBACK_PROGRESS_KEY,
    STEP_STARTED_AT_KEY,
    Failed,
    PredicateContext,
    ProcessStat,
    ProcessStatus,
    RunPredicateFail,
    RunPredicatePass,
    Step,
    StepList,
    StepStatus,
    Success,
    Workflow,
    abort_wf,
    default_user_inputs,
    fail_awaiting_wf,
    is_step_group_in_progress,
)
from orchestrator.core.workflow import Process as WFProcess
from orchestrator.core.workflows import get_workflow
from orchestrator.core.workflows.removed_workflow import removed_workflow
from orchestrator.core.workflows.utils import MODIFY_VALIDATED_KEYS, ensure_validated_keys_unchanged
from pydantic_forms.core import post_form
from pydantic_forms.exceptions import FormValidationError
from pydantic_forms.types import State, UUIDstr

logger = structlog.get_logger(__name__)


def merge_state(base: State, nxt: State) -> State:
    """Recursively merge `nxt` into `base`.

    Dict values under a shared key are merged recursively; any other type mismatch or
    scalar/list value in `nxt` overrides the value in `base`.
    """
    return base | {
        k: merge_state(base[k], v) if isinstance(base.get(k), dict) and isinstance(v, dict) else v
        for k, v in nxt.items()
    }


class _DeprecatedStateMerger(Merger):
    @deprecated(
        reason=(
            "StateMerger is deprecated in favor of the pure `merge_state()` function and will be removed in "
            "6.0.0. See https://workfloworchestrator.org/orchestrator-core/guides/upgrading/5.5/"
        )
    )
    def merge(self, base: State, nxt: State) -> State:  # type: ignore[override]
        return super().merge(base, nxt)


StateMerger = _DeprecatedStateMerger([(dict, ["merge"])], ["override"], ["override"])

ProcessHandlerFunc = Callable[[ProcessTable, WFProcess], ProcessTable]

SYSTEM_USER = "SYSTEM"

_workflow_executor = None
_active_threadpool_jobs = 0
_active_jobs_lock = threading.Lock()

START_WORKFLOW_REMOVED_ERROR_MSG = "This workflow cannot be started because it has been removed"
RESUME_WORKFLOW_REMOVED_ERROR_MSG = "This workflow cannot be resumed because it has been removed"


def _safe_broadcast_process_update(process_id: UUID, broadcast_func: BroadcastFunc | None) -> None:
    if not broadcast_func:
        return

    try:
        broadcast_func(process_id)
    except Exception:
        logger.exception("Failed to broadcast process update", process_id=process_id)


def get_execution_context() -> dict[ExecutorFunction, Callable]:
    if app_settings.EXECUTOR == ExecutorType.WORKER:
        from orchestrator.core.services.executors.celery import CELERY_EXECUTION_CONTEXT

        return CELERY_EXECUTION_CONTEXT

    from orchestrator.core.services.executors.threadpool import THREADPOOL_EXECUTION_CONTEXT

    return THREADPOOL_EXECUTION_CONTEXT


def _increment_active_jobs() -> None:
    """Increment the count of active threadpool jobs."""
    global _active_threadpool_jobs
    with _active_jobs_lock:
        _active_threadpool_jobs += 1


def _decrement_active_jobs() -> None:
    """Decrement the count of active threadpool jobs."""
    global _active_threadpool_jobs
    with _active_jobs_lock:
        _active_threadpool_jobs = max(0, _active_threadpool_jobs - 1)


def get_active_threadpool_jobs_count() -> int:
    """Get the current count of active threadpool jobs.

    Returns:
        Number of jobs currently being executed by the threadpool
    """
    with _active_jobs_lock:
        return _active_threadpool_jobs


class _ActiveJobTracker:
    """Context manager to track active jobs for ThreadPool executor."""

    def __init__(self) -> None:
        self.is_threadpool = app_settings.EXECUTOR == ExecutorType.THREADPOOL

    def __enter__(self) -> "_ActiveJobTracker":
        if self.is_threadpool:
            _increment_active_jobs()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.is_threadpool:
            _decrement_active_jobs()


def get_thread_pool() -> ThreadPoolExecutor:
    """Get and optionally initialise a ThreadPoolExecutor.

    Returns:
        ThreadPoolExecutor

    """
    global _workflow_executor
    if _workflow_executor is None:
        _workflow_executor = ThreadPoolExecutor(max_workers=app_settings.MAX_WORKERS)
    return _workflow_executor


def shutdown_thread_pool() -> None:
    """Gracefully shutdown existing ThreadPoolExecutor and delete it."""
    global _workflow_executor
    if isinstance(_workflow_executor, ThreadPoolExecutor):
        _workflow_executor.shutdown(wait=True)
        _workflow_executor = None


def _db_create_process(stat: ProcessStat) -> None:
    wf_table = get_workflow_by_name(stat.workflow.name)
    if not wf_table:
        raise AssertionError(f"No workflow found with name: {stat.workflow.name}")

    p = ProcessTable(
        process_id=stat.process_id,
        workflow_id=wf_table.workflow_id,
        last_status=ProcessStatus.CREATED,
        created_by=stat.current_user,
        is_task=wf_table.is_task,
    )
    db.session.add(p)


def delete_process(process_id: UUID) -> None:
    with transactional(db, logger):
        db.session.execute(delete(ProcessTable).where(ProcessTable.process_id == process_id))
    index_entity(EntityType.PROCESS, str(process_id), process_id)
    broadcast_invalidate_status_counts()


def _default_process_func(p: ProcessTable, process_state: WFProcess) -> ProcessTable:
    """Default behaviour for setting the `last_status` and Assignee of a process."""
    step_state: State = process_state.unwrap()
    if process_state.isfailed() and p.is_task:
        # Check if we need a special failed status:
        match step_state.get("class"):
            case InconsistentDataError.__name__:
                p.last_status = ProcessStatus.INCONSISTENT_DATA
            case MaxRetryError.__name__ | ApiException.__name__:
                p.last_status = ProcessStatus.API_UNAVAILABLE
            case _:
                p.last_status = ProcessStatus.FAILED

    return p


#: The Process Step handler function is called before each step is to be stored in the database.
#: By default, it will set the last status of the process.
#: This function can be replaced by a custom `ProcessHandlerFunc` if the user needs custom behavior.
PROCESS_STEP_HANDLER: ProcessHandlerFunc = _default_process_func


def _update_process(process_id: UUID, step: Step, process_state: WFProcess) -> ProcessTable:
    """Update the status, the last step and the failure details of a process with the result of ``step``.

    The Waiting result of a step that fans out into branches makes the process await its branches, a status that
    accepts no resume. Only the parent saves that result; the join records the outcome of the group, which is never
    Waiting, with :func:`record_step_outcome`.

    Args:
        process_id: Process to update.
        step: The step the result belongs to.
        process_state: The result of the step.
    """
    try:
        p = db.session.get_one(ProcessTable, process_id)
    except NoResultFound as e:
        raise ValueError(f"Failed to write step to process: process with PID {process_id} not found") from e

    p.last_step = step.name
    awaits_branches = process_state.iswaiting() and step.branching is not None
    p.last_status = ProcessStatus.AWAITING_BRANCHES if awaits_branches else process_state.overall_status
    p.assignee = step.assignee

    step_state: State = process_state.unwrap()
    if process_state.isfailed() or process_state.iswaiting():
        failed_reason = step_state.get("error")
        # pop also removes the traceback from the dict
        traceback = step_state.pop("traceback", None)

        # Truncate failed_reason (from end) and traceback (from start) to fit database constraints
        p.failed_reason = failed_reason[:FAILED_REASON_LENGTH] if failed_reason else failed_reason
        p.traceback = traceback[-TRACEBACK_LENGTH:] if traceback else traceback
    else:
        p.failed_reason = None
        p.traceback = None

    return PROCESS_STEP_HANDLER(p, process_state)


def record_step_outcome(process_id: UUID, step: Step, process_state: WFProcess) -> None:
    """Update the status, the last step and the failure details of a process with the outcome of ``step``.

    Writes no step row: the caller owns the step log. The process step handler runs, as it does for a logged step.
    """
    _update_process(process_id, step, process_state)


def ensure_correct_process_status(process_id: UUID, last_status: str) -> None:
    p = db.session.get(ProcessTable, process_id)
    if p is None:
        raise ValueError(f"Process with id {process_id} does not exist")
    if p.last_status != last_status:
        raise AssertionError(f"Process {process_id} has last_status {p.last_status}, expected: {last_status}")


def _latest_main_log_step_select(process_id: UUID | InstrumentedAttribute[UUID]) -> Select[Any]:
    """Select the step that completed last in the main log of the process.

    ``process_id`` can be a column of an enclosing query, which makes this a correlated subquery.
    """
    return (
        select(ProcessStepTable)
        .where(
            ProcessStepTable.process_id == process_id,
            ProcessStepTable.step_id.notin_(_branch_child_step_ids_select(process_id)),
        )
        .order_by(ProcessStepTable.completed_at.desc())
        .limit(1)
    )


def latest_main_log_step(process_id: UUID) -> ProcessStepTable | None:
    """Return the step that completed last in the main log of the process, or ``None`` when it has none."""
    return db.session.scalars(_latest_main_log_step_select(process_id)).first()


def is_latest_main_log_step(step: ProcessStepTable) -> bool:
    """Return whether ``step`` is the step that completed last in the main log of its process."""
    latest_step_id = db.session.scalar(
        _latest_main_log_step_select(step.process_id).with_only_columns(ProcessStepTable.step_id)
    )
    return latest_step_id is not None and latest_step_id == step.step_id


def _is_failed_step_group_row(step: Step, process_state: WFProcess, last_db_step: ProcessStepTable) -> bool:
    """Return whether ``process_state``, a failure of the step group ``step``, belongs on its row ``last_db_step``.

    The group failed without a result of its own sub steps, so the database decides: its row is the latest row of the
    main log only if it is durable, and a row of another step, with the marker of another group or none, is not its row.
    """
    if not process_state.isfailed() or step.sub_steps is None:
        return False
    last_state = WFProcess.from_status(StepStatus(last_db_step.status), last_db_step.state)
    return last_state is not None and is_step_group_in_progress(last_state, step)


class InternalStateKeys(NamedTuple):
    """The internal state keys that customise how a step is logged, see :func:`pop_internal_state_keys`."""

    step_name: str
    importance: str | None
    replaces_last_state: bool


def set_step_times(step_row: ProcessStepTable, step_start_time: float | None) -> None:
    """Set the start time and the completion time of the row of a step.

    The start time comes from ``STEP_STARTED_AT_KEY``. A step without it, such as the Start step, starts when it
    completes. Both times are set here, so the database default does not decide them: tests fail when steps share a
    timestamp.

    Args:
        step_row: The row of the step.
        step_start_time: The start time of the step as a timestamp, or ``None``.
    """
    now = nowtz()
    step_row.started_at = datetime.fromtimestamp(step_start_time, tz=utc) if step_start_time else now
    step_row.completed_at = now


def pop_internal_state_keys(state: State, default_step_name: str) -> InternalStateKeys:
    """Remove the internal keys that customise how a step is logged from ``state``, and return their values.

    The keys are used for this purpose only and are not stored: ``__step_name_override``,
    ``__step_importance_override``, ``__replace_last_state`` and ``__remove_keys``, together with the keys that the
    last one lists. A ``__remove_keys`` value that is not iterable is logged and removes no key.

    Args:
        state: The state of the step result. It is changed in place.
        default_step_name: The name to return when the state does not override it.
    """
    step_name = state.pop("__step_name_override", default_step_name)
    importance = state.pop("__step_importance_override", None)
    replaces_last_state = bool(state.pop("__replace_last_state", None))
    try:
        keys_to_remove = state.get("__remove_keys", [])
        for k in keys_to_remove:
            state.pop(k, None)
    except TypeError:
        logger.error("Value for '__keys_to_remove' is not iterable.")
    finally:
        state.pop("__remove_keys", None)
    return InternalStateKeys(step_name, importance, replaces_last_state)


def _get_current_step_to_update(
    stat: ProcessStat, p: ProcessTable, step: Step, process_state: WFProcess, fork_step: ProcessStepTable | None = None
) -> ProcessStepTable:
    """Checks if last error state is identical to determine if we add a new step or update the last one.

    There are some special internal keys checked to customise how the step is updated in the database.
    These keys are only used for this purpose and not stored in the database.
    - '__step_name_override' - When this key is present, the value will be used as the ProcessStepTable.name
    - '__step_importance_override' - When this key is present, the value will be used as the ProcessStepTable.importance
    - '__replace_last_state' - When the value for this key is truthy, the previous state in the db will be overridden.
      The previous state is that of the latest row of the main log, or of ``fork_step`` when it is given.
    - A step group that fails without asking to replace the last state, because logging one of its sub steps raised,
      replaces the latest row of the main log when that is the row of the group, and adds a row otherwise. The group
      has a durable row only if the commit of its first sub step succeeded.
    - '__remove_keys' - Removes the keys in this given list from the state
    """
    step_state: State = process_state.unwrap()
    current_step = None
    # Exclude rows that are branch children of a parallel fork step. Otherwise the
    # last-completed query picks the last-finishing branch and ``__replace_last_state``
    # overwrites that branch's state with the parent workflow's state.
    last_db_step = fork_step if fork_step is not None else latest_main_log_step(p.process_id)

    step_name, step_importance, asked_to_replace = pop_internal_state_keys(step_state, step.name)

    # We don't have __last_step_started in __remove_keys because the way __remove_keys is populated appears like it would overwrite
    # what's put there in the step decorator in certain cases (step groups and callback steps)
    step_start_time = step_state.pop(STEP_STARTED_AT_KEY, None)

    if process_state.isfailed() or process_state.iswaiting():
        # A fork row waits for its branches by itself; the Waiting result of the parallel step is not a repeated
        # attempt of that waiting step.
        if (
            last_db_step is not None
            and last_db_step.branch_kind is None
            and last_db_step.status == process_state.status
            and last_db_step.name == step.name
            and last_db_step.created_by == stat.current_user
            and last_db_step.state.get("error") == step_state.get("error")
            and last_db_step.state.get("details") == step_state.get("details")
        ):
            state_ex_info = {
                "retries": last_db_step.state.get("retries", 0) + 1,
                "completed_at": last_db_step.state.get("completed_at", []) + [str(last_db_step.completed_at)],
            }

            # write new state info and execution date, also in the state that a replace below writes
            step_state = step_state | state_ex_info
            last_db_step.state = step_state
            logger.info(
                "Updating existing process step with state info about the error",
                retries=state_ex_info["retries"],
            )
            current_step = last_db_step

    # Replaced after the check above, so that the check compares the result with the row as it was before this save
    if last_db_step is not None and (asked_to_replace or _is_failed_step_group_row(step, process_state, last_db_step)):
        current_step = last_db_step
        current_step.status = process_state.status
        current_step.state = step_state
        if step_importance is not None:
            current_step.importance = step_importance

    if current_step is None:
        # add a new entry to the process stat
        current_step = ProcessStepTable(
            process_id=stat.process_id,
            name=step_name,
            importance=step_importance or step.importance,
            status=process_state.status,
            state=step_state,
            created_by=stat.current_user,
        )
    # Preserve a fork step's original timestamps. Its started_at/completed_at were
    # set by ``create_fork_step`` before branches ran. Bumping them here would push
    # the fork step after its child branch rows in the UI, which orders by completed_at.
    is_fork_step = current_step.branch_kind is not None
    if not is_fork_step:
        set_step_times(current_step, step_start_time)
    return current_step


class ForkSave(NamedTuple):
    """How to save the result of a step that fans out into branches, decided under the lock of its fork row."""

    #: The fork row. The Waiting result is saved on it, instead of on the latest row of the main log.
    fork_step: ProcessStepTable
    #: The result to log instead of the Waiting result, because the fork row was resolved before the save.
    result: WFProcess | None = None

    @property
    def records_result(self) -> bool:
        """Whether ``result`` is recorded on the process: not for an Abort or a Complete, as the process ended."""
        return self.result is not None and not (self.result.isabort() or self.result.iscomplete())


#: Set by a step that fans out into branches, right before it returns its result: the function takes the decision
#: on saving that result, under the lock of the fork row. The save of that step consumes it, see ``_take_fork_save``.
fork_save_var: ContextVar[Callable[[], ForkSave] | None] = ContextVar("fork_save", default=None)


def _take_fork_save(step: Step, process_state: WFProcess) -> ForkSave | None:
    """Take the decision on saving the result of a step that fans out into branches, or ``None``.

    The save of such a step consumes ``fork_save_var``, whatever its result. The decision is taken for a Waiting result,
    and for a Success result of a fork row that is created resolved, and before anything is written, so the fork row is
    locked before the process row that the save writes next. A decision that replaces the step's own Success by a
    Success is dropped: that Success is saved on the fork row, which the decision names.
    """
    if step.branching is None:
        return None
    decide = fork_save_var.get()
    fork_save_var.set(None)
    if decide is None or not (process_state.iswaiting() or process_state.issuccess()):
        return None

    fork_save = decide()
    if process_state.issuccess() and fork_save.result is not None and fork_save.result.issuccess():
        return ForkSave(fork_save.fork_step)
    return fork_save


def _log_resolved_fork(
    stat: ProcessStat, step: Step, result: WFProcess, records_result: bool, broadcast_func: BroadcastFunc | None
) -> WFProcess:
    """Log ``result``, of a fork row that was resolved before the parent saved its step, and return it.

    No step row is written: the fork row is resolved already. The result is recorded on the process when
    ``records_result``, which is not so when the process ended (see :attr:`ForkSave.records_result`).
    """
    if records_result:
        p = _update_process(stat.process_id, step, result)
        db.session.add(p)
        if broadcast_func:
            broadcast_func(p.process_id)
    return result


def _db_log_step(
    stat: ProcessStat,
    step: Step,
    process_state: WFProcess,
    broadcast_func: BroadcastFunc | None = None,
) -> WFProcess:
    """Write the current step to the db.

    Args:
        stat: ProcessStat of process
        step: Current step
        process_state: State of process after current step. The Waiting or Success result of a step that fans out into
            branches is saved as ``fork_save_var`` decides, see :class:`ForkSave`: on its fork row, or replaced by the
            result of a fork row that was resolved already, which leaves that row as it is.
        broadcast_func: Optional function to broadcast process data

    Returns:
        WFProcess: The process as stored in the database

    """
    fork_save = _take_fork_save(step, process_state)
    if fork_save is not None and fork_save.result is not None:
        return _log_resolved_fork(stat, step, fork_save.result, fork_save.records_result, broadcast_func)

    p = _update_process(stat.process_id, step, process_state)
    current_step = _get_current_step_to_update(
        stat, p, step, process_state, fork_step=fork_save.fork_step if fork_save else None
    )

    # Serialize state to a plain dict now, before the outer transactional() flushes it.
    # This ensures the next step never receives live SubscriptionModel instances and
    # avoids re-evaluating expensive @computed_field properties on flush.
    current_step.state = json_loads(json_dumps(current_step.state))

    db.session.add(p)
    db.session.add(current_step)

    if broadcast_func:
        broadcast_func(p.process_id)

    return process_state.__class__(current_step.state)


def safe_logstep(
    stat: ProcessStat,
    step: Step,
    process_state: WFProcess,
    broadcast_func: BroadcastFunc | None = None,
) -> WFProcess:
    """Log step and handle failures in logging.

    We need to be robust in failures to write steps to database. If that happens we try again with the failure.
    If that is also failing we give up by raising an exception which should be caught and written by _db_log_process_ex

    If the broadcast_func raises an exception, the process will go to a failed state.
    """

    try:
        return _db_log_step(stat, step, process_state, broadcast_func=broadcast_func)
    except Exception as e:
        logger.exception("Failed to save step", stat=stat, step=step, process_state=process_state)
        failure = Failed(error_state_to_dict(e))

        # Try writing the failure, but return the original exception on success
        # on a second failure the exception should be handled higher
        return _db_log_step(stat, step, failure, broadcast_func=broadcast_func)


def _db_log_process_ex(process_id: UUID, ex: Exception) -> None:
    """Write the exception to the process or task when everything else has failed.

    Args:
        process_id: the process_id of the workflow process
        ex: the Exception message

    Returns: None, there is no one to listen at this point

    """

    p = db.session.get(ProcessTable, process_id)
    if p is None:
        logger.error(
            "Failed to write failure to database: Process with PID %s not found",
            process_id,
            process_id=process_id,
        )
        return

    logger.warning("Writing only process state to DB as step couldn't be found", process_id=process_id)
    p.last_step = "Unknown"
    if p.last_status != ProcessStatus.WAITING:
        p.last_status = ProcessStatus.FAILED
    failed_reason = str(ex)
    traceback = show_ex(ex)
    # Truncate failed_reason (from end) and traceback (from start) to fit database constraints
    p.failed_reason = failed_reason[:FAILED_REASON_LENGTH] if failed_reason else failed_reason
    p.traceback = traceback[-TRACEBACK_LENGTH:] if traceback else traceback
    db.session.add(p)
    try:
        db.session.commit()
    except Exception:
        logger.exception("Commit failed, rolling back", process_id=process_id)
        db.session.rollback()
        raise


def process_steps_loader() -> _AbstractLoad:
    """Loader option for ``ProcessTable.steps`` including the branch relations of parallel fork steps.

    The relations are configured with ``lazy="raise"``, so every query whose result is serialised with child steps
    (see ``enrich_step_details``) must apply this option. :func:`load_process` does not depend on it.
    """
    return (
        selectinload(ProcessTable.steps)
        .selectinload(ProcessStepTable.child_step_relations)
        .selectinload(ProcessStepRelationTable.child_step)
    )


def _get_process(process_id: UUID) -> ProcessTable:
    stmt = (
        select(ProcessTable)
        .where(ProcessTable.process_id == process_id)
        .options(
            process_steps_loader(),
            joinedload(ProcessTable.process_subscriptions).joinedload(ProcessSubscriptionTable.subscription),
        )
    )
    process = db.session.execute(stmt).unique().scalar_one_or_none()
    if not process:
        raise_status(HTTPStatus.NOT_FOUND, f"Process with process_id {process_id} not found")

    return process


async def get_process_async(
    process_id: UUID, session: AsyncSession, options: Sequence[Any] | None = None
) -> ProcessTable:
    """Async counterpart to :func:`_get_process` for use in async endpoints.

    Args:
        process_id: The process_id
        session: Async database session
        options: Additional SQLAlchemy loader options, e.g. to eagerly load relationships that
            would otherwise trigger an implicit (unsupported) lazy load on an async session.
            The workflow and steps of the process are always loaded.

    Returns: A process object

    """
    stmt = (
        select(ProcessTable)
        .where(ProcessTable.process_id == process_id)
        .options(
            joinedload(ProcessTable.workflow),
            process_steps_loader(),
            *(options or []),
        )
    )
    result = await session.execute(stmt)
    process = result.unique().scalar_one_or_none()

    if not process:
        raise_status(HTTPStatus.NOT_FOUND, f"Process with process_id {process_id} not found")

    return process


def _run_process_async(process_id: UUID, f: Callable, broadcast_func: BroadcastFunc | None = None) -> UUID:

    def run() -> WFProcess:
        with _ActiveJobTracker():
            try:
                with db.database_scope():
                    try:
                        logger.new(process_id=str(process_id))
                        result = f()
                    except Exception as ex:
                        # We still have access to the database, so we can log at least something
                        _db_log_process_ex(process_id, ex)
                        result = Failed(ex)
                    finally:
                        db.session.commit()
                    _safe_broadcast_process_update(process_id, broadcast_func)
            except Exception as ex:
                # We lost access to database here, so we can only log
                logger.exception("Unknown workflow failure", process_id=process_id)
                result = Failed(ex)
            else:
                # A fresh scope: the workflow's own scope just closed above. Deliberately outside
                # the except above so a strict-mode indexing failure propagates on its own terms,
                # instead of being logged as "Unknown workflow failure" and masked as Failed(ex).
                with db.database_scope():
                    index_process_and_subscriptions(process_id, result)

            return result

    if app_settings.EXECUTOR == ExecutorType.THREADPOOL:
        workflow_executor = get_thread_pool()
        process_handle = workflow_executor.submit(run)

        # Wait for the thread to return.
        if app_settings.TESTING:
            process_handle.result()
    elif app_settings.EXECUTOR == ExecutorType.WORKER:
        # No need to run in a thread, just run.
        run()
    else:
        raise RuntimeError("Unknown Executor type")
    return process_id


async def authorize_start_workflow(workflow_key: str, user_model: OIDCUserModel | None) -> Workflow:
    """Check that the user may start a workflow by evaluating the workflow's ``authorize_callback``.

    Every entry point that starts a process on behalf of a user (REST, GraphQL, ...) must call this before
    ``start_process``. The service layer itself does not check, because system initiated starts (e.g. the scheduler)
    have no user.

    Args:
        workflow_key: name of the workflow to start
        user_model: the user that wants to start the workflow

    Returns:
        The workflow the user is allowed to start.

    Raises:
        WorkflowNotFoundError: if there is no workflow registered under ``workflow_key``.
        WorkflowNotAuthorizedError: if the workflow's ``authorize_callback`` returns False.
    """
    if not (workflow := get_workflow(workflow_key)):
        raise WorkflowNotFoundError(workflow_key)

    context = AuthContext(user=user_model, workflow=workflow, action="start_workflow")
    if not await workflow.authorize_callback(context):
        raise WorkflowNotAuthorizedError(workflow_key)

    return workflow


def create_process(
    workflow_key: str,
    user_inputs: list[State] | None = None,
    user: str = SYSTEM_USER,
    user_model: OIDCUserModel | None = None,
) -> ProcessStat:
    # ATTENTION!! When modifying this function make sure you make similar changes to `run_workflow` in the test code

    if user_inputs is None:
        user_inputs = default_user_inputs()

    process_id = uuid4()
    workflow = get_workflow(workflow_key)

    if not workflow:
        raise_status(HTTPStatus.NOT_FOUND, "Workflow does not exist")

    if workflow.run_predicate is not None:
        context = PredicateContext(workflow=workflow, workflow_key=workflow_key)
        match workflow.run_predicate(context):
            case RunPredicateFail(message=message):
                raise StartPredicateError(workflow_key, message)
            case RunPredicatePass():
                pass

    initial_state = {
        "process_id": process_id,
        "reporter": user,
        "workflow_name": workflow_key,
        "workflow_target": workflow.target,
    }

    try:
        state = post_form(workflow.initial_input_form, initial_state, user_inputs)
    except FormValidationError:
        logger.exception("Validation errors", user_inputs=user_inputs)
        raise

    pstat = ProcessStat(
        process_id,
        workflow=workflow,
        state=Success(state | initial_state),
        log=workflow.steps,
        current_user=user,
        user_model=user_model,
    )

    def _sid_in_initial_user_input(user_inputs: list[State] | None) -> UUIDstr | None:
        # Prefer the validated state over the raw input: a later form page cannot have changed the former.
        raw_sid = user_inputs[0].get("subscription_id") if user_inputs else None
        return state.get("subscription_id", raw_sid) if raw_sid else None

    def _is_proper_workflow(workflow_name: str) -> bool:
        """Returns true if the workflow exists in the database and is NOT a task."""
        workflow_table = get_workflow_by_name(workflow_name)
        return not workflow_table.is_task if workflow_table else True

    with transactional(db, logger):
        _db_create_process(pstat)
        # Only store the Process Subscription relation in workflows where a subscription ID is present.
        # For creation workflows where this is not the case, this is handled in
        # `SubscriptionModel.from_product_id()`.
        # For tasks, this is never stored.
        if (subscription_id := _sid_in_initial_user_input(user_inputs)) and _is_proper_workflow(workflow.name):
            store_process_subscription_relation(process_id=process_id, subscription_id=subscription_id)
        store_input_state(process_id, state | initial_state, "initial_state")

    # For a create workflow the subscription doesn't exist yet and will be indexed later.
    index_process_and_subscriptions(process_id, pstat.state)

    return pstat


def start_process(
    workflow_key: str,
    user_inputs: list[State] | None = None,
    user: str = SYSTEM_USER,
    user_model: OIDCUserModel | None = None,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Start a process for workflow.

    Args:
        workflow_key: name of workflow
        user_inputs: List of form inputs from frontend
        user: User who starts this process
        user_model: Full OIDCUserModel with claims, etc
        broadcast_func: Optional function to broadcast process data

    Returns:
        process id

    """
    pstat = create_process(workflow_key, user_inputs=user_inputs, user=user, user_model=user_model)

    start_func = get_execution_context()[ExecutorFunction.START]
    return start_func(pstat, user=user, user_model=user_model, broadcast_func=broadcast_func)


def restart_process(
    process: ProcessTable,
    *,
    user: str | None = None,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Restart a process that is stuck on status CREATED.

    Args:
        process: Process from database
        user: user who resumed this process
        broadcast_func: Optional function to broadcast process data

    Returns:
        process id

    """
    pstat = load_process(process)

    start_func = get_execution_context()[ExecutorFunction.START]
    return start_func(pstat, user=user, broadcast_func=broadcast_func)


RESUMABLE_STATUSES = (
    ProcessStatus.SUSPENDED,  # Can be resumed
    ProcessStatus.WAITING,  # Can be retried
    ProcessStatus.AWAITING_CALLBACK,  # Can be resumed
    ProcessStatus.FAILED,  # Can be retried
    ProcessStatus.API_UNAVAILABLE,  # subtype of FAILED
    ProcessStatus.INCONSISTENT_DATA,  # subtype of FAILED
    ProcessStatus.RESUMED,  # re-resume stuck process
)


def can_be_resumed(status: ProcessStatus) -> bool:
    return status in RESUMABLE_STATUSES


def resume_process(
    process: ProcessTable,
    *,
    user_inputs: list[State] | None = None,
    user: str | None = None,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Resume a failed or suspended process.

    Args:
        process: Process from database
        user_inputs: Optional user input from forms
        user: user who resumed this process
        broadcast_func: Optional function to broadcast process data

    Returns:
        process id

    """
    pstat = load_process(process)

    if pstat.workflow == removed_workflow:
        raise ValueError(RESUME_WORKFLOW_REMOVED_ERROR_MSG)

    state = pstat.state.unwrap()
    # A step group that a pause stopped did not suspend: its next sub-step has not run, so there is no form to answer.
    # An input step in the group suspends the process when it runs, and that resume posts its form.
    step_to_resume = pstat.log[0]
    form = None if is_step_group_in_progress(pstat.state, step_to_resume) else step_to_resume.form
    try:
        user_input = post_form(form, state, user_inputs=user_inputs or [{}])
        # The state holds what the first form page validated: the suspended step form can repeat it, not change it.
        ensure_validated_keys_unchanged(state, user_input, MODIFY_VALIDATED_KEYS)
    except FormValidationError:
        logger.exception("Validation errors", user_inputs=user_inputs)
        raise

    # Not committing the SessionTransaction here; triggering the execution takes care of this.
    store_input_state(pstat.process_id, user_input, "user_input")

    resume_func = get_execution_context()[ExecutorFunction.RESUME]
    return resume_func(process, user=user, broadcast_func=broadcast_func)


def callback_token_matches(token_from_state: object, token: object) -> bool:
    """Compare a supplied callback token to the stored one in constant time.

    Args:
        token_from_state: The token stored in the process state, if any.
        token: The token supplied by the caller.

    Returns:
        True only if both are strings and equal. Anything else (missing or non-string values) never matches. Tokens are
        compared as UTF-8 bytes because ``secrets.compare_digest`` raises TypeError for non-ASCII ``str`` input.
    """
    match (token_from_state, token):
        case (str() as expected, str() as supplied):
            return secrets.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))
        case _:
            return False


def ensure_correct_callback_token(pstat: ProcessStat, *, token: str) -> None:
    """Ensure that a callback token matches the expected value in state.

    Args:
        pstat: ProcessStat of process.
        token: The token which was generated for the process.

    Raises:
        AssertionError: if the supplied token does not match the generated process token.

    """
    state = pstat.state.unwrap()

    # Check if the token matches, in constant time
    if not callback_token_matches(state.get(CALLBACK_TOKEN_KEY), token):
        raise AssertionError("Invalid token")


def replace_current_step_state(process: ProcessTable, *, new_state: State) -> None:
    """Replace the state of the current step in a process.

    Args:
        process: Process from database
        new_state: The new state

    """
    current_step = process.steps[-1]
    current_step.state = new_state
    db.session.add(current_step)


def replace_current_step_state_async(process: ProcessTable, *, new_state: State, session: AsyncSession) -> None:
    """Replace the state of the current step in a process.

    Args:
        process: Process from database, loaded through ``session``
        new_state: The new state
        session: Async database session

    """
    current_step = process.steps[-1]
    current_step.state = new_state
    session.add(current_step)


def continue_awaiting_process(
    process: ProcessTable,
    *,
    token: str,
    input_data: State,
    broadcast_func: BroadcastFunc | None = None,
) -> UUID:
    """Continue a process awaiting data from a callback.

    Args:
        process: Process from database
        token: The token which was generated for the process. This must match.
        input_data: Data posted to the callback
        broadcast_func: Optional function to broadcast process data

    Returns:
        process id

    """

    pstat = load_process(process)
    state = pstat.state.unwrap()

    ensure_correct_callback_token(pstat, token=token)

    # We need to pass the callback data to the worker executor. Currently, this is not supported.
    # Therefore, we update the step state in the db and kick-off resume_workflow
    # Possible improvement: Allow passing additional data to be merged to the state upon resume_workflow
    result_key = state.get("__callback_result_key", "callback_result")
    state = {**state, result_key: input_data}

    # Not committing the SessionTransaction here; triggering the execution takes care of this.
    replace_current_step_state(process, new_state=state)

    # Trigger the "resume" function.
    resume_func = get_execution_context()[ExecutorFunction.RESUME]
    return resume_func(process, broadcast_func=broadcast_func)


def update_awaiting_process_progress(
    process: ProcessTable,
    *,
    token: str,
    data: str | State,
) -> UUID:
    """Update progress for a process awaiting data from a callback.

    Args:
        process: Process from database
        token: The token which was generated for the process. This must match.
        data: Progress data posted to the callback

    Returns:
        process id

    Raises:
        AssertionError: if the supplied token does not match the generated process token.

    """
    pstat = load_process(process)

    ensure_correct_callback_token(pstat, token=token)

    state = pstat.state.unwrap()
    progress_key = DEFAULT_CALLBACK_PROGRESS_KEY
    state = {**state, progress_key: data} | {"__remove_keys": [progress_key]}

    # Commit the SessionTransaction before the "output" of this function: a websocket event
    with transactional(db, logger):
        replace_current_step_state(process, new_state=state)

    # Emit the websocket event
    broadcast_process_update_to_websocket(process.process_id)

    return process.process_id


async def update_awaiting_process_progress_async(
    process: ProcessTable,
    *,
    token: str,
    data: str | State,
    session: AsyncSession,
) -> UUID:
    """Update progress for a process awaiting data from a callback.

    Args:
        process: Process from database, loaded through ``session``
        token: The token which was generated for the process. This must match.
        data: Progress data posted to the callback
        session: Async database session that loaded ``process``

    Returns:
        process id

    Raises:
        AssertionError: if the supplied token does not match the generated process token.

    """
    pstat = load_process(process)

    ensure_correct_callback_token(pstat, token=token)

    state = pstat.state.unwrap()
    progress_key = DEFAULT_CALLBACK_PROGRESS_KEY
    state = {**state, progress_key: data} | {"__remove_keys": [progress_key]}

    # Commit the transaction before the "output" of this function: a websocket event
    replace_current_step_state_async(process, new_state=state, session=session)
    await session.commit()

    # Emit the websocket event
    await broadcast_process_update_to_websocket_async(process.process_id)

    return process.process_id


class ProcessResumeSnapshot(NamedTuple):
    """The part of a process' state that a resume authorization is valid for."""

    status: ProcessStatus
    last_step_id: UUID | None


def resume_snapshot(process: ProcessTable) -> ProcessResumeSnapshot:
    """Return the state of `process` that the resume or retry authorization applies to.

    The callback that guards a resume depends on the status and on the step the process is stuck on, so both are
    recorded. A retry that failed again leaves a new step behind, so a changed step id is detected as well.
    The steps of the process are loaded, so call this where a blocking database call is allowed.
    """
    last_step = last(process.steps, None)
    return ProcessResumeSnapshot(process.last_status, last_step.step_id if last_step else None)


def _renew_resume_all_lock(lock: DistLock, expiration_seconds: int) -> None:
    """Renew the resume-all lock so the total run may exceed the initial expiration.

    A failed renewal must not stop resuming the remaining processes.
    """
    try:
        distlock_manager.extend_sync(lock, expiration_seconds)
    except Exception:
        logger.exception("Failed to extend resume-all lock")


async def _async_resume_processes(
    processes: Sequence[ProcessTable],
    user_name: str,
    authorized: Mapping[UUID, ProcessResumeSnapshot],
    broadcast_func: Callable | None = None,
) -> bool:
    """Asynchronously resume multiple failed processes.

    The resume runs in the background, some time after the caller authorized it. A process is only resumed while it
    is still in the state the user was authorized for (same status, same last step); otherwise it is skipped.

    The lock is renewed before each process, so a run lasting longer than the initial lock expiration
    keeps its lock as long as each individual resume finishes within that expiration.

    Args:
        processes: Processes from database
        user_name: User who requested resuming the processes
        authorized: Per process id, the state the user was authorized to resume it from, see `resume_snapshot`
        broadcast_func: The broadcast functionality

    Returns:
        True if the resume-all operation has been started.
        False if it has not been started because it is already running.

    """
    lock_expiration = max(30, len(processes) // 10)
    if not (lock := await distlock_manager.get_lock("resume-all", lock_expiration)):
        return False

    def run() -> None:
        try:
            for _proc in processes:
                _renew_resume_all_lock(lock, lock_expiration)
                try:
                    process = _get_process(_proc.process_id)
                    if (snapshot := resume_snapshot(process)) != authorized.get(_proc.process_id):
                        # Process has changed since the user was authorized to resume it
                        logger.warning(
                            "Cannot resume a process that changed after authorization",
                            process_id=_proc.process_id,
                            authorized=authorized.get(_proc.process_id),
                            current=snapshot,
                        )
                    elif process.last_status == ProcessStatus.RUNNING:
                        # Process has been started by something else in the meantime
                        logger.info("Cannot resume a running process", process_id=_proc.process_id)
                    elif process.last_status == ProcessStatus.RESUMED:
                        # Process has been resumed by something else in the meantime
                        logger.info("Cannot resume a resumed process", process_id=_proc.process_id)
                    else:
                        resume_process(process, user=user_name, broadcast_func=broadcast_func)
                except Exception:
                    logger.exception("Failed to resume process", process_id=_proc.process_id)
            logger.info("Completed resuming processes")
        finally:
            distlock_manager.release_sync(lock)

    # Start all jobs in the background. BackgroundTasks might be more suited.
    workflow_executor = get_thread_pool()
    process_handle = workflow_executor.submit(run)
    if app_settings.TESTING:
        process_handle.result()
    return True


def abort_process(process: ProcessTable, user: str, broadcast_func: Callable | None = None) -> WFProcess:
    pstat = load_process(process)

    pstat.current_user = user
    result = abort_wf(pstat, partial(safe_logstep, broadcast_func=broadcast_func))
    # `abort_wf` has committed by now, so a fresh scope sees the final state. Indexing on its own
    # session keeps a failed indexing query from leaving the caller's session needing a rollback.
    with db.database_scope():
        index_process_and_subscriptions(pstat.process_id, result)
    return result


def fail_awaiting_process(process: ProcessTable, broadcast_func: BroadcastFunc | None = None) -> WFProcess:
    """Fail a process that has been stuck awaiting a callback past its timeout."""
    pstat = load_process(process)
    result = fail_awaiting_wf(pstat, partial(safe_logstep, broadcast_func=broadcast_func))
    # Own scope, as in `abort_process`: the sweep workflow calls this from inside a step and keeps
    # using its session for the remaining steps, so indexing must not be able to poison it.
    with db.database_scope():
        index_process_and_subscriptions(pstat.process_id, result)
    return result


def _recoverwf(wf: Workflow, log: list[WFProcess]) -> tuple[WFProcess, StepList]:
    """Recover workflow state and remaining steps from the given 'Process step' objects.

    Returns:
      - The state accumulated up until the last cleared (completed) step\
      - The remaining steps to execute (including Failed, Suspended, (A)waiting steps and a step group in progress)
        The latest step group row is in progress when a pause stopped the group before its last sub-step.
    """

    def is_cleared(p: WFProcess) -> bool:
        return not (p.isfailed() or p.issuspend() or p.iswaiting() or p.isawaitingcallback())

    persistent = [p for p in log if is_cleared(p)]
    stepcount = len(persistent)

    def is_paused_step_group(p: WFProcess) -> bool:
        """Whether the latest row is the checkpoint of the step group at its position, that a pause stopped."""
        step_at_position = wf.steps[stepcount - 1 : stepcount] if stepcount else []
        return bool(step_at_position) and is_step_group_in_progress(p, step_at_position[0])

    # Only the latest row can be the checkpoint of a step group: an earlier row that still has the key of its group
    # was left by a run that went on after the group, and counts as cleared.
    if log and is_paused_step_group(log[-1]):
        stepcount -= 1
        state = log[-1]
    elif log and (log[-1].issuspend() or log[-1].isawaitingcallback()):
        # Use the state from the suspended/awaiting steps
        state = log[-1]
    elif persistent:
        # Otherwise, use the state from the last cleared step.
        state = persistent[-1]
    else:
        state = Success({})

    # Calculate the remaining Step functions that still need to be executed.
    # If the StepList has changed since the process was started, it is not possible to do this perfectly based on the ProcessSteps log in the database.
    # It is not advisable to add or remove a step from a workflow other than at the end, or a running workflow may skip or re-execute a step and will probably result in errors.
    # Adding or removing a step at the end (before the `done` step) is ok, because these steps have not run yet.
    # A step with status Completed will always be treated as the last step.
    rest = StepList() if state.iscomplete() else wf.steps[stepcount:]

    return state, rest


def _restore_log(steps: Iterator[ProcessStepTable]) -> list[WFProcess]:
    """Deserialize ProcessStepTable objects into foldable 'Process step' objects."""

    def deserialize(step: ProcessStepTable) -> WFProcess:
        if not (wf_process := WFProcess.from_status(step.status, step.state)):
            raise ValueError(f"Unable to deserialize step from it's status {step.status}")
        return wf_process

    return [deserialize(step) for step in steps]


def _branch_child_step_ids_select(process_id: UUID | InstrumentedAttribute[UUID]) -> Select[tuple[UUID]]:
    """Select the ids of the steps of this process that are branch children of a parallel fork step.

    The join goes through the parent step purely for its ``process_id``, so the subquery is scoped to one process.
    It also keeps the subquery index-only: the only index on ``process_step_relations`` starts with
    ``parent_step_id``, and ``process_steps.stepid`` is the primary key.
    """
    return (
        select(ProcessStepRelationTable.child_step_id)
        .join(ProcessStepTable, ProcessStepRelationTable.parent_step_id == ProcessStepTable.step_id)
        .where(ProcessStepTable.process_id == process_id)
        .correlate(ProcessTable)
    )


def _branch_child_step_ids(process_id: UUID) -> set[UUID]:
    """Return the ids of the steps of this process that are branch children of a parallel fork step.

    Queries the relation table directly, so it works for any ``ProcessTable`` regardless of which relationships
    were loaded.
    """
    return set(db.session.scalars(_branch_child_step_ids_select(process_id)))


def _main_log_steps(
    steps: Iterable[ProcessStepTable], branch_child_ids: Collection[UUID]
) -> Iterator[ProcessStepTable]:
    """Yield the steps that are part of the main workflow log.

    Excludes only branch child steps (rows linked to a fork via
    ``ProcessStepRelationTable``). A fork row IS the main-log entry for its
    parallel step: it carries the parallel group's resolved status and is what
    ``_recoverwf`` reads to advance past a completed parallel block.
    """
    return (step for step in steps if step.step_id not in branch_child_ids)


def load_process(process: ProcessTable) -> ProcessStat:
    workflow = get_workflow(str(process.workflow.name))

    if not workflow:
        workflow = removed_workflow

    log = _restore_log(_main_log_steps(process.steps, _branch_child_step_ids(process.process_id)))
    pstate, remaining = _recoverwf(workflow, log)

    return ProcessStat(
        process_id=process.process_id,
        workflow=workflow,
        state=pstate,
        log=remaining,
        current_user=SYSTEM_USER,
    )


def latest_step_is_waiting_fork() -> ColumnElement[bool]:
    """Return the condition on ``ProcessTable`` that the latest step of its main log is a fork row that still waits."""
    latest_step = aliased(ProcessStepTable)
    latest_step_id = (
        _latest_main_log_step_select(ProcessTable.process_id)
        .with_only_columns(ProcessStepTable.step_id)
        .correlate(ProcessTable)
        .scalar_subquery()
    )
    return exists().where(
        latest_step.step_id == latest_step_id,
        latest_step.branch_kind.isnot(None),
        latest_step.status == StepStatus.WAITING,
    )


def _get_running_processes() -> list[ProcessTable]:
    """Return the `running` processes that an unpause resumes: not those whose parent is still dispatching branches.

    A process that is `running` with a waiting fork as its latest step has not saved the parallel step yet, or crashed
    before that save. Resuming it would run the parallel group a second time next to the parent that is still
    dispatching.
    """
    stmt = select(ProcessTable).where(ProcessTable.last_status == "running", ~latest_step_is_waiting_fork())
    return list(db.session.scalars(stmt))


def set_process_status(process: ProcessTable, status: ProcessStatus) -> None:
    process.last_status = status
    db.session.add(process)


def marshall_processes(engine_settings: EngineSettingsTable, new_global_lock: bool) -> EngineSettingsTable | None:
    """Manage processes depending on the engine status.

    This function only has to act when in the transitioning phases, i.e Pausing and Starting

    Args:
        engine_settings: Engine status containing the lock and status fields
        new_global_lock: The state to which needs to be transitioned

    Returns:
        Engine status or none

    """
    try:
        # This is the first process/container that will pick up the "running" queue
        if engine_settings.global_lock and not new_global_lock:
            # Update the global lock to unlocked, to make sure no one else picks up the queue
            engine_settings.global_lock = new_global_lock
            db.session.commit()

            # Resume all the running processes
            for process in _get_running_processes():
                set_process_status(process, ProcessStatus.RESUMED)
                resume_process(process, user=SYSTEM_USER)

            # Send the parallel branches that stopped at a step because of the pause
            from orchestrator.core.beta.parallel.pause import resume_paused_branches

            resume_paused_branches()

        elif not engine_settings.global_lock and new_global_lock:
            # Lock the engine
            logger.info("Locking the orchestrator engine, Processes will run until the next step")
            engine_settings.global_lock = new_global_lock
            db.session.commit()
        else:
            logger.info(
                "Engine is already locked or unlocked, global lock is unchanged",
                global_lock=engine_settings.global_lock,
                new_status=new_global_lock,
            )

        return engine_settings

    except SQLAlchemyError:
        logger.exception("Encountered a database error, aborting and stopping. Health check will crash the app")
        return None
    except ValueError:
        logger.exception("Encountered an anomaly, locking the engine; manual intervention necessary to fix")
        engine_settings.global_lock = True
        db.session.commit()
        return None


class ThreadPoolWorkerStatus(WorkerStatus):
    def __init__(self) -> None:
        super().__init__(executor_type="threadpool")
        thread_pool = get_thread_pool()
        self.number_of_workers_online = getattr(thread_pool, "_max_workers", -1)
        self.number_of_queued_jobs = thread_pool._work_queue.qsize() if hasattr(thread_pool, "_work_queue") else 0
        self.number_of_running_jobs = get_active_threadpool_jobs_count()
