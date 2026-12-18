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

"""The public DSL for parallel steps: :func:`parallel` and :func:`map_parallel`.

The step function that each one builds keeps its execution options (the ``map_parallel`` items key) and delegates the
fan-out itself to :mod:`orchestrator.core.beta.parallel.engine`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import structlog

from orchestrator.core.beta.parallel.engine import check_parallel_step_can_run, exec_parallel_branches
from orchestrator.core.db import db
from orchestrator.core.db.database import transactional
from orchestrator.core.utils.auth import Authorizer
from orchestrator.core.workflow import (
    BranchKind,
    BranchSpec,
    Process,
    Step,
    StepList,
    Success,
    _iter_steps,
    begin,
    make_step_function,
)
from pydantic_forms.types import State

logger = structlog.get_logger(__name__)


def _form_is_inherited(s: Step) -> bool:
    """Return whether the form of ``s`` is the form of one of its sub steps, as it is for a step group.

    The walk reports that sub step by its own name. A form that no sub step accounts for is the step's own, and a
    step that asks for input is not allowed in a branch, whatever sub steps it has.
    """
    return any(sub_step.form is s.form for sub_step in s.sub_steps or [])


#: The kinds of step that a branch must not contain, as (test, kind, plural for the error message).
_UNSUPPORTED_STEP_KINDS: tuple[tuple[Callable[[Step], bool], str, str], ...] = (
    (lambda s: s.form is not None and not _form_is_inherited(s), "inputstep", "inputsteps"),
    (lambda s: s.is_retry_step, "retrystep", "retrysteps"),
    (lambda s: s.is_callback_step, "callback_step", "callback steps"),
)


def _validate_branch_steps(name: str, branches: Sequence[StepList], labels: Sequence[str]) -> None:
    """Raise ``ValueError`` if a branch contains a step type that branches do not support.

    Walks every step of every branch, including the sub steps of step groups in it.

    Args:
        name: Group name of the parallel step, for the error message.
        branches: The branches to check.
        labels: What the error calls each of ``branches``, in order, for example ``branch 0`` or ``the template``.

    Raises:
        ValueError: If a branch contains an inputstep, a retrystep or a callback step.
    """
    for where, branch in zip(labels, branches, strict=True):
        for s in _iter_steps(branch):
            if found := next(((kind, plural) for is_kind, kind, plural in _UNSUPPORTED_STEP_KINDS if is_kind(s)), None):
                kind, plural = found
                raise ValueError(
                    f"Parallel branches must not contain {plural}. "
                    f"Found {kind} '{s.name}' in {where} of parallel group '{name}'."
                )


def make_parallel_step(
    name: str,
    branches: list[StepList],
    retry_auth_callback: Authorizer | None = None,
) -> Step:
    """Create a parallel step from a list of branches (internal implementation)."""
    if len(branches) < 2:
        raise ValueError("parallel() requires at least 2 branches")

    _validate_branch_steps(name, branches, [f"branch {idx}" for idx in range(len(branches))])

    branching = BranchSpec(name, BranchKind.PARALLEL, tuple(branches))

    def func(initial_state: State) -> Process:
        with transactional(db, logger):
            return exec_parallel_branches(branching, initial_state)

    return make_step_function(func, name, retry_auth_callback=retry_auth_callback, branching=branching)


def parallel(
    name: str,
    *branches: StepList | Step,
    retry_auth_callback: Authorizer | None = None,
) -> Step:
    """Execute multiple step sequences in parallel.

    Each branch receives the current state, which a branch task reads as JSON from the ``seed_state`` of the relation
    row of its Start row. Branch results are persisted individually in the DB (via ``ProcessStepRelationTable``) and
    are **not** merged back into the main workflow state. The step after the parallel block receives the
    pre-parallel state. Branch data can be accessed from the DB through the relation rows of the fork step
    (``ProcessStepTable.child_step_relations``).

    Args:
        name: Name of the parallel step. It is the step's only identifier within the workflow at runtime: it names
            the fork step row, a worker uses it to look up the step and rebuild a branch, and a retry uses it to find
            the earlier failed fork to inherit successful branches from. It must therefore be unique within the
            workflow; ``make_workflow`` raises ``ValueError`` on a duplicate name.
        *branches: multiple Step or StepList to execute concurrently
        retry_auth_callback: Authorization callback for retrying on failure

    Returns:
        A Step that can be composed with >> operator

    Raises:
        ValueError: If fewer than 2 branches provided
        ValueError: If any branch, or a step group in it, contains an inputstep, a retrystep or a callback step
        ValueError: When the workflow is built, if a parallel step is nested in a branch or in a step group
        ValueError: When a lens (``steplens`` or ``focussteps``) wraps this step
    """
    branch_steplists = [begin >> branch for branch in branches]
    return make_parallel_step(name, list(branch_steplists), retry_auth_callback=retry_auth_callback)


def map_parallel(
    name: str,
    items_key: str,
    branch: StepList | Step,
) -> Step:
    """Map the Step or StepList to all items in ``state[items_key]``.

    At runtime the step reads ``state[items_key]`` and schedules one branch per item.
    Each branch runs *branch* with the item merged into its input state, which a branch task reads as JSON from the
    ``seed_state`` of its Start row:

    - **Dict items** are merged directly: ``initial_state | item``.
      The item's keys become available as ordinary step arguments in that branch.
    - **Non-dict items** are injected under ``{"item": <value>, "item_index": <int>}``.

    Branch results are persisted individually in the DB (via ``ProcessStepRelationTable``)
    and are **not** merged back into the main workflow state. The step after the foreach
    block receives the pre-parallel state. Branch data can be accessed from the DB through the
    relation rows of the fork step (``ProcessStepTable.child_step_relations``).

    Example::

        @step("Fetch ports")
        def fetch_ports():
            return {"ports": [{"port_id": "p1", "vlan": 100},
                               {"port_id": "p2", "vlan": 200}]}

        @step("Provision port")
        def provision_port(port_id, vlan):
            result = call_provisioning_api(port_id, vlan)
            return {f"port_{port_id}_result": result}

        @workflow("Provision dual port", target=Target.CREATE)
        def provision_dual():
            return (
                init
                >> fetch_ports
                >> map_parallel("Provision ports", "ports", provision_port)
                >> link_ports
                >> done
            )

    Example of a multi-step ``StepList``::

        @step("Reserve port")
        def reserve_port(port_id, vlan):
            return call_reservation_api(port_id, vlan)

        map_parallel(
            "Provision ports",
            "ports",
            begin >> reserve_port >> provision_port,
        )

    Args:
        name: Name of the parallel step. It is the step's only identifier within the workflow at runtime: it names
            the fork step row, a worker uses it to look up the step and rebuild a branch, and a retry uses it to find
            the earlier failed fork to inherit successful branches from. It must therefore be unique within the
            workflow; ``make_workflow`` raises ``ValueError`` on a duplicate.
        items_key: Key in the workflow state whose value is the list to iterate over.
        branch: Step or StepList executed once per item, with the item merged into state.

    Returns:
        A Step that can be composed with the ``>>`` operator.

    Raises:
        ValueError: If the branch, or a step group in it, contains an inputstep, a retrystep or a callback step
        ValueError: When the workflow is built, if a parallel step is nested in the template
        ValueError: When the workflow is built, if this step is nested in a branch or in a step group
        ValueError: When a lens (``steplens`` or ``focussteps``) wraps this step
        ValueError: If ``state[items_key]`` is not iterable at runtime.
    """
    branch_steplist = begin >> branch
    _validate_branch_steps(name, [branch_steplist], ["the template"])
    branching = BranchSpec(name, BranchKind.MAP_PARALLEL, (branch_steplist,))

    def func(initial_state: State) -> Process:
        with transactional(db, logger):
            raw = initial_state.get(items_key)
            if raw is None:
                raise ValueError(f"map_parallel: key '{items_key}' not found in state")
            items = list(raw)

            if not items:
                # An empty list never reaches the executor. Check the setup here, so a wrong setup shows on every run.
                check_parallel_step_can_run(branching)
                return Success(initial_state)

            # Build the seed of each item: a dict item is used as it is, any other item gets a wrapper.
            item_seeds: list[State] = [
                item if isinstance(item, dict) else {"item": item, "item_index": idx} for idx, item in enumerate(items)
            ]

            return exec_parallel_branches(branching, initial_state, item_seeds=item_seeds)

    return make_step_function(func, name, branching=branching)
