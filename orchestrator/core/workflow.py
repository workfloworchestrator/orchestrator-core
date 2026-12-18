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


from __future__ import annotations

import contextvars
import functools
import inspect
import secrets
import warnings
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from itertools import dropwhile
from typing import (
    Any,
    Generic,
    NoReturn,
    Protocol,
    TypeVar,
    cast,
    overload,
    runtime_checkable,
)
from uuid import UUID

import strawberry
import structlog
from deprecated import deprecated
from more_itertools import duplicates_everseen, unique_everseen
from structlog.contextvars import bound_contextvars
from structlog.stdlib import BoundLogger

from nwastdlib import const, identity
from oauth2_lib.fastapi import OIDCUserModel
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import db, transactional
from orchestrator.core.services.settings import get_engine_settings_table
from orchestrator.core.settings import app_settings
from orchestrator.core.targets import Target
from orchestrator.core.types import ErrorDict, StepFunc
from orchestrator.core.utils.auth import Authorizer
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.utils.docs import make_workflow_doc
from orchestrator.core.utils.errors import error_state_to_dict
from orchestrator.core.utils.state import form_inject_args, inject_args
from pydantic_forms.core import FormPage
from pydantic_forms.types import (
    FormGenerator,
    InputFormGenerator,
    InputStepFunc,
    State,
    StateInputFormGenerator,
    StateInputStepFunc,
    StateSimpleInputFormGenerator,
    strEnum,
)

logger = structlog.get_logger(__name__)

StepLogFunc = Callable[["ProcessStat", "Step", "Process"], "Process"]
StepLogFuncInternal = Callable[["Step", "Process"], "Process"]
StepToProcessFunc = Callable[[State], "Process"]

step_log_fn_var: contextvars.ContextVar[StepLogFuncInternal] = contextvars.ContextVar("log_step_fn")
process_stat_var: contextvars.ContextVar["ProcessStat"] = contextvars.ContextVar("process_stat")

DEFAULT_CALLBACK_ROUTE_KEY = "callback_route"
CALLBACK_TOKEN_KEY = "__callback_token"  # noqa: S105
DEFAULT_CALLBACK_PROGRESS_KEY = "callback_progress"  # noqa: S105
CALLBACK_TIMEOUT_KEY = "__callback_timeout"
# In-memory marker on a Process: the step it was offered to did not run because the workflow engine is paused.
# Only `_exec_step` sets it, on the process it returns for a step that it did not execute because the engine's global
# lock was set. A step group whose sub-steps stopped on a pause hands it on in its own result, which `_exec_step`
# returns without logging it, so that the step loop around the group stops too (see `is_paused`), and a lens moves it
# around its setter. It is never written to a step row, and `runwf` strips it: a paused process is returned, and
# stored, as it was before the step that found the engine paused.
ENGINE_PAUSED_KEY = "__engine_paused"

#: The start time of a step, as a timestamp. `_exec_step` adds it to the state of a step, and a step logger removes
#: it from the state and stores it as the start time of the row of the step.
STEP_STARTED_AT_KEY = "__last_step_started_at"


class StepImportance(strEnum):
    DEFAULT = "default"
    LOW = "low"
    HIGH = "high"


@runtime_checkable
class Step(Protocol):
    __name__: str
    __qualname__: str
    name: str
    importance: StepImportance = StepImportance.DEFAULT
    form: InputFormGenerator | None
    assignee: Assignee | None
    resume_auth_callback: Authorizer | None = None
    retry_auth_callback: Authorizer | None = None
    branching: BranchSpec | None = None
    sub_steps: StepList | None = None
    is_callback_step: bool = False
    is_retry_step: bool = False

    def __call__(self, state: State) -> Process: ...


@dataclass(frozen=True)
class RunPredicatePass:
    """Return this from a run predicate to allow the workflow to start."""

    def __bool__(self) -> bool:
        return True


@dataclass(frozen=True)
class RunPredicateFail:
    """Return this from a run predicate to block the workflow from starting."""

    message: str

    def __bool__(self) -> bool:
        return False


RunPredicateResult = RunPredicatePass | RunPredicateFail
RunPredicate = Callable[..., RunPredicateResult]


@runtime_checkable
class Workflow(Protocol):
    __name__: str
    __qualname__: str
    name: str
    description: str
    authorize_callback: Authorizer
    retry_auth_callback: Authorizer
    initial_input_form: InputFormGenerator
    target: Target
    steps: StepList
    run_predicate: RunPredicate | None = None

    def __call__(self) -> NoReturn: ...


@dataclass(frozen=True)
class PredicateContext:
    """Context passed as the first argument to a workflow's run predicate."""

    workflow: Workflow
    workflow_key: str


def make_step_function(
    f: Callable,
    name: str,
    form: InputFormGenerator | None = None,
    assignee: Assignee | None = Assignee.SYSTEM,
    resume_auth_callback: Authorizer | None = None,
    retry_auth_callback: Authorizer | None = None,
    importance: StepImportance = StepImportance.DEFAULT,
    *,
    branching: BranchSpec | None = None,
    sub_steps: StepList | None = None,
    is_callback_step: bool = False,
    is_retry_step: bool = False,
) -> Step:
    """Turn ``f`` into a :class:`Step`, setting every :class:`Step` attribute.

    Every attribute is set, including those that default to ``None``: a ``Step`` annotation on the ``Step`` Protocol
    only exists for type checkers, so a step that skips an attribute would break code that reads it.
    """
    step_func = cast(Step, f)

    step_func.name = name
    step_func.form = form
    step_func.assignee = assignee
    step_func.resume_auth_callback = resume_auth_callback
    step_func.retry_auth_callback = retry_auth_callback
    step_func.importance = importance
    step_func.branching = branching
    step_func.sub_steps = sub_steps
    step_func.is_callback_step = is_callback_step
    step_func.is_retry_step = is_retry_step
    return step_func


class StepList(list[Step]):
    """Wraps around a primitive list of `Step` to provide a "list" with associative `append` (or its alias: `>>`).

    >>> one = step("one")(dict)
    >>> two = step("two")(dict)
    >>> three = step("three")(dict)

    >>> empty = StepList([])
    >>> empty >> empty
    StepList []

    >>> empty == empty >> empty
    True

    >>> str(empty >> one)
    'StepList [one]'

    >>> (begin >> one >> two) >> three == begin >> one >> (begin >> two >> three)
    True
    """

    def map(self, f: Callable) -> StepList:
        return StepList(map(f, self))

    @overload  # type: ignore
    def __getitem__(self, i: int) -> Step: ...

    @overload
    def __getitem__(self, i: slice) -> StepList: ...

    def __getitem__(self, i: int | slice) -> Step | StepList:
        retval: Step | list[Step] = super().__getitem__(i)
        if isinstance(retval, list):
            # ensure we return a StepList and not a regular list.
            retval = type(self)(retval)
        return retval

    def __rshift__(self, other: StepList | Step) -> StepList:
        if isinstance(other, Step):
            return StepList([*self, other])
        if isinstance(other, StepList):
            return StepList([*self, *other])
        if hasattr(other, "__name__"):  # type:ignore[unreachable]
            raise ValueError(
                f"Expected @step decorated function or type Step or StepList, got {type(other)} with name {other.__name__} instead."
            )
        raise ValueError(f"Expected @step decorated function or type Step or StepList, got {type(other)} instead.")

    def __str__(self) -> str:
        return f"StepList [{', '.join(x.name for x in self)}]"

    def __repr__(self) -> str:
        return f"StepList [{', '.join(repr(x) for x in self)}]"


def _handle_simple_input_form_generator(f: StateInputStepFunc) -> StateInputFormGenerator:
    """Processes f into a form generator and injects a pre-hook for user authorization."""
    if inspect.isgeneratorfunction(f):
        return cast(StateInputFormGenerator, f)
    if inspect.isgenerator(f):
        raise ValueError("Got a generator object instead of function, this is not correct")

    # If f is a SimpleInputFormGenerator convert to new style generator function
    def form_generator(state: State) -> FormGenerator:
        user_input: FormPage = yield cast(StateSimpleInputFormGenerator, f)(state)
        return user_input.model_dump()

    return form_generator


async def allow(_: OIDCUserModel | None) -> bool:
    """Default function to return True in absence of user-defined authorize function."""
    return True


def default_user_inputs() -> list[State]:
    """Provide the default user inputs when executing a workflow when user inputs are not explicitly provided.

    This mirrors the requirement from make_workflow() to always have at least 1 form.
    """
    return [{}]


def _child_step_lists(s: Step) -> Iterator[StepList]:
    """Yield the nested step lists of a step: its branches and its sub steps, if any."""
    if (branching := s.branching) is not None:
        yield from branching.branches
    if (sub_steps := s.sub_steps) is not None:
        yield sub_steps


def _iter_steps(steps: StepList) -> Iterator[Step]:
    """Yield every step in ``steps``, depth-first, including steps nested in branches and step groups."""
    for s in steps:
        yield s
        for child in _child_step_lists(s):
            yield from _iter_steps(child)


def _iter_parallel_group_names(steps: StepList) -> Iterator[str]:
    """Yield the group name of every branching step in ``steps``, in tree order."""
    for s in _iter_steps(steps):
        if (branching := s.branching) is not None:
            yield branching.name


def _validate_unique_parallel_group_names(steps: StepList) -> None:
    """Raise ``ValueError`` when two branching steps in the tree share a group name.

    Supports the beta parallel steps (``parallel`` and ``map_parallel``). A group name identifies a branching step
    when a worker rebuilds a branch from it (:func:`_find_step_by_group_name`), so a definition that reuses a name
    cannot reliably look up its branch.

    This is a definition-time check only. A group name would not be unique per fork row at runtime if a parallel
    step could be nested in a ``map_parallel`` template, which creates one fork row per item; such nesting is
    rejected by :func:`_validate_no_nested_branching`.
    """
    if duplicates := list(unique_everseen(duplicates_everseen(_iter_parallel_group_names(steps)))):
        raise ValueError(
            f"Duplicate parallel group name(s) {duplicates!r}. Parallel group names must be unique within a "
            "workflow, as they are used to look up the parallel step when a branch is retried or resumed."
        )


def _nested_parallel_step_error(step: Step, outer: str) -> ValueError:
    """Return the error for the parallel step ``step``, which is nested in ``outer``.

    Args:
        step: The nested parallel step.
        outer: The enclosing step, in quotes, or a description of another enclosure such as ``a lens``.
    """
    return ValueError(f"Parallel step '{step.name}' is nested in {outer}; nested parallel steps are not supported")


def _validate_no_nested_branching(steps: StepList) -> None:
    """Raise ``ValueError`` when a parallel step is nested in a branch or a step group.

    A branching step owns its branches and a step group its ``sub_steps``: :func:`_child_step_lists` yields both.
    Walking each of those lists finds a parallel step wherever it is below an enclosing step, for example in a step
    group in a branch, or as the action of a ``callback_step``, which is a step group too. The enclosing step found
    first is the outermost one, and the error names it.

    A parallel step that ``conditional`` wraps is still a step of the list it was placed in, so it is allowed. A lens
    (:func:`steplens`, and so :func:`focussteps`) rejects a parallel step itself, when it wraps it.
    """
    for outer in _iter_steps(steps):
        for child_list in _child_step_lists(outer):
            nested = next((s for s in _iter_steps(child_list) if s.branching is not None), None)
            if nested is not None:
                raise _nested_parallel_step_error(nested, f"'{outer.name}'")


def _find_step_by_group_name(steps: StepList, group_name: str) -> Step | None:
    """Return the first step in ``steps`` whose ``branching`` has group name ``group_name``, or None.

    Walks the step tree depth-first over each step's ``branching`` and ``sub_steps``. Group names are unique within a
    workflow, validated when the workflow is built by :func:`_validate_unique_parallel_group_names`, so there is
    exactly one match. Without that check this first-match lookup could find a different branching step with the same
    name.
    """
    return next(
        (s for s in _iter_steps(steps) if s.branching is not None and s.branching.name == group_name),
        None,
    )


def _assert_parallel_step_is_visible(steps: StepList, branching: BranchSpec) -> None:
    """Check that the step tree walk can see the branching step that is about to run.

    The uniqueness check in :func:`_validate_unique_parallel_group_names` only covers steps the walk reaches. A
    branching step that a wrapper hides (inside a user wrapper that does not copy the step's attributes, or hiding
    its sub steps) is not checked, and a worker cannot look it up by name. Failing here turns that into an error on
    the step's first run, instead of a worker rebuilding the wrong branch or failing obscurely.

    The comparison is on ``branching``, by identity, not on the step: ``conditional`` and ``steplens`` return a
    wrapper around the step, so the step object that runs is not the one in the workflow's step list. Value equality
    would also pass for two different ``parallel()`` calls with the same branches.

    Args:
        steps: The workflow's step list, as passed to :func:`make_workflow`.
        branching: The :class:`BranchSpec` of the branching step that is running.

    Raises:
        ValueError: If no step in ``steps`` carries ``branching.name``, or if the one that does has another
            :class:`BranchSpec`.
    """
    found = _find_step_by_group_name(steps, branching.name)
    if found is None:
        raise ValueError(
            f"Parallel group '{branching.name}' is not visible in the workflow's step tree, so a worker cannot look "
            "it up and duplicate group names inside it go undetected. A parallel step inside a custom step wrapper "
            "that doesn't copy the step's attributes is not supported."
        )

    if found.branching is not branching:
        raise ValueError(
            f"Parallel group name '{branching.name}' is reused by a parallel step with different branches. Group "
            "names must be unique within a workflow."
        )


def make_workflow(
    f: Callable,
    description: str,
    initial_input_form: InputStepFunc | None,
    target: Target,
    steps: StepList,
    authorize_callback: Authorizer | None = None,
    retry_auth_callback: Authorizer | None = None,
    run_predicate: RunPredicate | None = None,
) -> Workflow:
    @functools.wraps(f)
    def wrapping_function() -> NoReturn:
        raise Exception("This function should not be executed")

    wf: Workflow = cast(Workflow, wrapping_function)

    wf.name = f.__name__  # default, will be changed by LazyWorkflowInstance
    wf.description = description
    wf.authorize_callback = allow if authorize_callback is None else authorize_callback
    # If no retry auth policy is given, defer to policy for process creation.
    wf.retry_auth_callback = wf.authorize_callback if retry_auth_callback is None else retry_auth_callback

    if initial_input_form is None:
        # We always need a form to prevent starting a workflow when no input is needed.
        # This would happen on first post that is used to retrieve the first form page
        initial_input_form = cast(InputStepFunc, const(FormPage))

    wf.initial_input_form = _handle_simple_input_form_generator(initial_input_form)
    wf.target = target
    # Supports the beta parallel steps (parallel, map_parallel), so it runs for every workflow make_workflow builds.
    _validate_unique_parallel_group_names(steps)
    _validate_no_nested_branching(steps)
    wf.steps = steps
    wf.run_predicate = run_predicate

    wf.__doc__ = make_workflow_doc(wf)

    return wf


def step(
    name: str, retry_auth_callback: Authorizer | None = None, importance: StepImportance = StepImportance.DEFAULT
) -> Callable[[StepFunc], Step]:
    """Mark a function as a workflow step.

    Args:
        name: Step name shown in the process detail.
        retry_auth_callback: Authorizer deciding who may retry this step after a failure.
        importance: Stored with the process step and exposed through the API. Does not affect execution.
    """

    def decorator(func: StepFunc) -> Step:
        @functools.wraps(func)
        def wrapper(state: State) -> Process:
            with bound_contextvars(
                func=func.__qualname__,
                workflow_name=state.get("workflow_name"),
                process_id=state.get("process_id"),
            ):
                step_in_inject_args = inject_args(func)
                try:
                    with transactional(db, logger):
                        result = step_in_inject_args(state)
                        return Success(result)
                except Exception as ex:
                    logger.warning("Step failed", exc_info=ex)
                    return Failed(ex)

        return make_step_function(
            wrapper,
            name,
            importance=importance,
            retry_auth_callback=retry_auth_callback,
        )

    return decorator


def retrystep(
    name: str, retry_auth_callback: Authorizer | None = None, importance: StepImportance = StepImportance.DEFAULT
) -> Callable[[StepFunc], Step]:
    """Mark a function as a retryable workflow step.

    If this step fails it goes to `Waiting` were it will be retried periodically. If it `Success` it acts as a normal
    step.
    """

    def decorator(func: StepFunc) -> Step:
        @functools.wraps(func)
        def wrapper(state: State) -> Process:
            with bound_contextvars(
                func=func.__qualname__,
                workflow_name=state.get("workflow_name"),
                process_id=state.get("process_id"),
            ):
                step_in_inject_args = inject_args(func)
                try:
                    with transactional(db, logger):
                        result = step_in_inject_args(state)
                        return Success(result)
                except Exception as ex:
                    return Waiting(ex)

        return make_step_function(
            wrapper,
            name,
            importance=importance,
            retry_auth_callback=retry_auth_callback,
            is_retry_step=True,
        )

    return decorator


def inputstep(
    name: str,
    assignee: Assignee,
    resume_auth_callback: Authorizer | None = None,
    retry_auth_callback: Authorizer | None = None,
    importance: StepImportance = StepImportance.DEFAULT,
) -> Callable[[InputStepFunc], Step]:
    """Add user input step to workflow.

    Any authorization callbacks will be attached to the resulting Step.

    IMPORTANT: In contrast to other workflow steps, the `@inputstep` wrapped function will not run in the
    workflow engine! This means that it must be free of side effects!

    Example::

        @inputstep("User step", assignee=Assignee.NOC)
        def user_step(state: State) -> FormGenerator:
            class Form(FormPage):
                name: str
            user_input = yield Form
            return {**user_input.model_dump(), "some extra key": True}

    """

    def decorator(func: InputStepFunc) -> Step:
        def wrapper(state: State) -> FormGenerator:
            form_generator_in_form_inject_args = form_inject_args(func)

            form_generator = _handle_simple_input_form_generator(form_generator_in_form_inject_args)

            return form_generator(state)

        @functools.wraps(func)
        def suspend(state: State) -> Process:
            return Suspend(state)

        return make_step_function(
            suspend,
            name,
            wrapper,
            assignee,
            importance=importance,
            resume_auth_callback=resume_auth_callback,
            retry_auth_callback=retry_auth_callback,
        )

    return decorator


def _extend_step_group_steps(name: str, steps: StepList) -> StepList:
    def add_sub_group_info_to_state() -> State:
        return {"__step_name_override": name, "__step_group": name}

    def remove_sub_group_info_from_state(state: State) -> Process:
        return Success({key: value for key, value in state.items() if key not in ("__step_group", "__sub_step")})

    enter_step = begin >> step(f"{name} - Enter")(add_sub_group_info_to_state)
    exit_step = _purestep(f"{name} - Exit")(remove_sub_group_info_from_state)

    return enter_step >> steps >> exit_step


def step_group(
    name: str,
    steps: StepList,
    extract_form: bool = True,
    retry_auth_callback: Authorizer | None = None,
    importance: StepImportance = StepImportance.DEFAULT,
) -> Step:
    """Add a group of steps to the workflow as a single step.

    A step group is a sequence of steps that act as a single step.
    Each step in the step group is a normal step on its own. So they are callables (State) -> Process.
    The state of the group will be the last state of the sub-steps. So if one of the steps goes to FAILED,
    the group goes to failed. If a step goes to SUSPEND, the group is in SUSPEND. If a step goes to SUCCESS however,
    the group is still RUNNING. It will be in SUCCESS only of all the sub-steps are in SUCCESS.
    When the workflow engine is paused, the group stops at its next sub-step and continues there once it is unpaused.

    Args:
        name: The name of the step
        steps: The sub steps in the step group
        extract_form: Whether to attach the first form of the sub steps to the step group
        retry_auth_callback: Callback to determine if user is authorized to retry this group on failure
        importance: Importance of the group. The sub steps all log into the group's single process step row, so
            this, not the sub steps' own importance, is what clients see.
    """
    return _step_group(name, steps, extract_form, retry_auth_callback, importance)


def _step_group_logger(
    name: str,
    importance: StepImportance,
    step_list: StepList,
    continues_group: bool,
    step_log_fn: StepLogFuncInternal,
) -> StepLogFuncInternal:
    """Return the logger of the sub steps of step group ``name``, which writes them all to the row of the group."""

    def dblogstep(step_: Step, p: Process) -> Process:
        # The last sub step is not written: the write of the group's own result completes the row. An error of that
        # write, a lost acknowledgement included, is then handled as for any step, instead of failing the group. It
        # is recognised by its name, which a wrapper of the sub step keeps.
        if step_.name == f"{name} - Exit":
            return p
        p = p.map(
            lambda s: (
                s | {"__sub_step": step_.name, "__step_name_override": name, "__step_importance_override": importance}
            )
        )
        # If this is not the first step to be executed, replace previous state
        if step_list[0] != step_ or continues_group:
            p = p.map(lambda s: s | {"__replace_last_state": True})
        return step_log_fn(step_, p)

    return dblogstep


def _step_group(
    name: str,
    steps: StepList,
    extract_form: bool = True,
    retry_auth_callback: Authorizer | None = None,
    importance: StepImportance = StepImportance.DEFAULT,
    *,
    is_callback_step: bool = False,
) -> Step:
    """Build a step group, optionally marked as the step that :func:`callback_step` returns.

    :func:`step_group` is the public entry point; it keeps its signature free of internal flags.
    """
    steps = _extend_step_group_steps(name, steps)

    def func(initial_state: State) -> Process:
        # If the state names this group and its last sub step, resume from the next sub step. A later step can carry the
        # marker of an earlier group forward in its state: that is not a checkpoint of this group.
        continues_group = _marks_step_group_in_progress(initial_state, name)
        if continues_group:
            step_list = StepList(dropwhile(lambda s: s.name != initial_state.get("__sub_step"), steps))[1:]
        else:
            step_list = steps

        dblogstep = _step_group_logger(name, importance, step_list, continues_group, step_log_fn_var.get())
        step_group_start_time = nowtz().timestamp()
        process: Process = Success(initial_state)
        process = _exec_steps(step_list, process, dblogstep)
        # The row of the group stays as its last sub-step logged it, with that sub-step as its `__sub_step`, so that a
        # resumed run continues in the group. The group's own result is not logged, see `_exec_step`.
        if is_paused(process):
            return process
        # Add instruction to replace state of last sub step before returning process _exec_steps higher in the call tree
        return process.map(lambda s: s | {"__replace_last_state": True, STEP_STARTED_AT_KEY: step_group_start_time})

    # Make sure we return a form is a sub step has a form
    form = next((sub_step.form for sub_step in steps if sub_step.form), None) if extract_form else None
    return make_step_function(
        func,
        name,
        form,
        retry_auth_callback=retry_auth_callback,
        importance=importance,
        sub_steps=steps,
        is_callback_step=is_callback_step,
    )


def _rewrap_step(step: Step, f: Callable[[Step], Callable[[State], Process]]) -> Step:
    """Wrap ``step`` in a new step function returned by ``f``, copying every :class:`Step` attribute.

    ``make_step_function`` sets the attributes it is given and resets the rest, so passing only a subset would drop
    them. ``branching`` and ``sub_steps`` in particular have to survive: they are how the tree walk and a worker find
    this step and its child steps.

    Args:
        step: The step to wrap.
        f: Given ``step``, returns the function that becomes the wrapper's ``__call__``.
    """
    return make_step_function(
        f(step),
        step.name,
        step.form,
        step.assignee,
        resume_auth_callback=step.resume_auth_callback,
        retry_auth_callback=step.retry_auth_callback,
        importance=step.importance,
        branching=step.branching,
        sub_steps=step.sub_steps,
        is_callback_step=step.is_callback_step,
        is_retry_step=step.is_retry_step,
    )


def _create_endpoint_step(key: str = DEFAULT_CALLBACK_ROUTE_KEY) -> StepFunc:
    def stepfunc(process_id: UUID) -> State:
        token = secrets.token_urlsafe()
        route = f"/api/processes/{process_id}/callback/{token}"
        # Also add the token under __callback_token for internal use
        return {key: route, CALLBACK_TOKEN_KEY: token}

    return stepfunc


def _awaitstep(
    name: str,
    result_key: str | None = None,
    timeout: int | None = None,
) -> Step:
    extra_state: State = {}
    if result_key:
        extra_state["__callback_result_key"] = result_key
    if timeout is not None:
        extra_state[CALLBACK_TIMEOUT_KEY] = timeout

    def await_(state: State) -> Process:
        return AwaitingCallback(state | extra_state)

    return make_step_function(await_, name)


def callback_step(
    name: str,
    action_step: Step,
    validate_step: Step,
    result_key: str | None = None,
    callback_route_key: str = DEFAULT_CALLBACK_ROUTE_KEY,
    timeout: int | None = None,
    importance: StepImportance = StepImportance.DEFAULT,
) -> Step:
    """Creates an asynchronous callback step.

    Internally creates a step group with the following sub steps:

    - Action - This performs the required side effect to an external system. After this, an endpoint is generated and
    stored with the process and the process goes into AWAITING_CALLBACK state.
    - Validate - Uses the provided validate_fn to validate the data coming from the external system.

    The data returned in the callback will be merged in the state. An optional result_key parameter can be supplied
    to specify under which key the data will be merged.

    By default the process waits indefinitely for the callback. When ``timeout`` (in seconds) is supplied, a process
    still in AWAITING_CALLBACK after that many seconds (measured from when the await started) is transitioned to FAILED
    by the ``task_validate_awaiting_callbacks`` scheduled task, so it can be retried or aborted through the normal
    flows. The timeout is a minimum: enforcement resolution equals that task's run interval (30 seconds by default).


    ``importance`` is applied to the returned step group, and so to its process step row, both while pending and
    while awaiting the callback.
    """
    create_endpoint_step = step(f"{name} - Create endpoint")(_create_endpoint_step(key=callback_route_key))
    await_step = _awaitstep(f"{name} - Await callback", result_key=result_key, timeout=timeout)
    cleanup_step = step(f"{name} - Cleanup callback step")(lambda: {"__remove_keys": [CALLBACK_TOKEN_KEY]})
    return _step_group(
        name=name,
        steps=begin >> create_endpoint_step >> action_step >> await_step >> validate_step >> cleanup_step,
        importance=importance,
        is_callback_step=True,
    )


def _purestep(
    name: str, importance: StepImportance = StepImportance.DEFAULT
) -> Callable[[StepToProcessFunc], StepList]:
    """Part of workflow "DSL" to map a `state -> Process state` function into a workflow step."""

    def _purestep(f: StepToProcessFunc) -> StepList:
        return StepList([make_step_function(f, name, importance=importance)])

    return _purestep


def conditional(p: Callable[[State], bool]) -> Callable[..., StepList]:
    """Use a predicate to conditionally skip workflow steps at runtime.

    When the predicate `p` returns `True` for the current workflow state,
    the wrapped step(s) execute normally. When it returns `False`, each
    wrapped step returns `Skipped` — the step is recorded but does not
    modify the state or halt the workflow.

    Can wrap a single step or multiple steps (via a `StepList`). When
    wrapping multiple steps the predicate is evaluated independently for
    each step.
    """

    def _conditional(steps_or_func: StepList | Step) -> StepList:
        if isinstance(steps_or_func, Step):
            steps = StepList([steps_or_func])
        else:
            steps = steps_or_func

        def wrapped(step: Step) -> Callable[[State], Process]:
            @functools.wraps(step)
            def wrapper(state: State) -> Process:
                # A step group that a pause stopped in between continues, it is not entered again.
                continues_group = step.sub_steps is not None and _marks_step_group_in_progress(state, step.name)
                return step(state) if continues_group or p(state) else Skipped(state)

            return wrapper

        return steps.map(lambda step: _rewrap_step(step, wrapped))

    return _conditional


def steplens(get: Callable[[State], State], set: Callable[[State], Callable[[State], State]]) -> Callable[[Step], Step]:
    """Update a step list to zoom its input state using get and update its output state using set.

    Raises:
        ValueError: If the step is a parallel step (``parallel`` or ``map_parallel``). A lens around one is not
            supported; :func:`focussteps` goes through here as well.
    """

    def wrapped(step: Step) -> Callable[[State], Process]:
        @functools.wraps(step)
        def wrapper(state: State) -> Process:
            sub_state = get(state)

            result: Process = step(sub_state)

            # The setter must not nest the pause marker of a step group under the lens' key (see `ENGINE_PAUSED_KEY`),
            # where no step loop would find it: take it off, apply the setter, put it back.
            paused = is_paused(result)
            result = _without_engine_paused(result) if paused else result
            if result.isfailed() or result.iswaiting():
                return result
            result = result.map(set(state))
            return _with_engine_paused(result) if paused else result

        return wrapper

    def zoom(step: Step) -> Step:
        if step.branching is not None:
            raise _nested_parallel_step_error(step, "a lens")
        return _rewrap_step(step, wrapped)

    return zoom


def focussteps(key: str) -> Callable[[Step | StepList], StepList]:
    """Return a function that maps `steplens` over `steps`, getting and setting a single key."""

    def zoom(steps_or_func: Step | StepList) -> StepList:
        if isinstance(steps_or_func, Step):
            steps = StepList([steps_or_func])
        else:
            steps = steps_or_func

        def get(state: State) -> State:
            return state.get(key, {})

        def set(state: State) -> Callable[[State], State]:
            return lambda substate: {**state, key: substate}

        return steps.map(steplens(get, set))

    return zoom


def _warn_description_deprecated() -> None:
    """Emit a deprecation warning when a workflow decorator `description` parameter is used."""
    warnings.warn(
        "The 'description' parameter in workflow decorators is deprecated. "
        "Workflow descriptions should be managed in the database via the UI or API endpoint. "
        "Please remove the 'description' parameter from your decorator.",
        DeprecationWarning,
        stacklevel=3,
    )
    logger.warning(
        "Workflow decorator description is deprecated",
        hint="Remove the description parameter and manage it via database/UI instead",
    )


def workflow(
    description: str = "",
    initial_input_form: InputStepFunc | None = None,
    target: Target = Target.SYSTEM,
    authorize_callback: Authorizer | None = None,
    retry_auth_callback: Authorizer | None = None,
    run_predicate: RunPredicate | None = None,
) -> Callable[[Callable[[], StepList]], Workflow]:
    """Transform an initial_input_form and a step list into a workflow.

    Use this for other workflows. For create workflows use :func:`create_workflow`

    .. deprecated::
        The `description` parameter is deprecated and will be removed in a future version.
        Workflow descriptions should now be managed in the database via the UI or API endpoint.
        You can safely remove this parameter from the decorator.
        Removal is tracked in issue #1463.

    Example::

        @workflow()
        def create_service_port():
            init
            << do_something
            << done
    """
    if description:
        _warn_description_deprecated()
    if initial_input_form is None:
        initial_input_form_in_form_inject_args = None
    else:
        initial_input_form_in_form_inject_args = form_inject_args(initial_input_form)

    def _workflow(f: Callable[[], StepList]) -> Workflow:
        return make_workflow(
            f,
            description,
            initial_input_form_in_form_inject_args,
            target,
            f(),
            authorize_callback=authorize_callback,
            retry_auth_callback=retry_auth_callback,
            run_predicate=run_predicate,
        )

    return _workflow


@dataclass
class ProcessStat:
    process_id: UUID
    workflow: Workflow
    state: Process
    log: StepList  # Remaining steps to execute
    current_user: str
    user_model: OIDCUserModel | None = None

    @deprecated(
        reason=(
            "Assign the field(s) directly instead, e.g. `pstat.current_user = user`. This method will be removed "
            "in a future version. See https://github.com/workfloworchestrator/orchestrator-core/issues/1921"
        )
    )
    def update(self, **vs: Any) -> ProcessStat:
        """Update ProcessStat.

        >>> pstat = ProcessStat('', None, {}, [], "")
        >>> pstat.update(state={"a": "b"})
        ProcessStat(process_id='', workflow=None, state={'a': 'b'}, log=[], current_user='', user_model=None)
        """
        return ProcessStat(**{**asdict(self), **vs})


S = TypeVar("S")
F = TypeVar("F")


@strawberry.enum
class ProcessStatus(strEnum):
    CREATED = "created"
    RUNNING = "running"
    SUSPENDED = "suspended"
    WAITING = "waiting"
    AWAITING_CALLBACK = "awaiting_callback"
    # The branches of a parallel step are running. No resume path picks up a process in this status: it continues
    # when they have finished, unless it is aborted.
    AWAITING_BRANCHES = "awaiting_branches"
    ABORTED = "aborted"
    FAILED = "failed"
    API_UNAVAILABLE = "api_unavailable"
    INCONSISTENT_DATA = "inconsistent_data"
    COMPLETED = "completed"
    RESUMED = "resumed"


#: The statuses of a process that is finished: nothing resumes or continues it any more.
TERMINAL_PROCESS_STATUSES = frozenset(
    {
        ProcessStatus.COMPLETED,
        ProcessStatus.FAILED,
        ProcessStatus.INCONSISTENT_DATA,
        ProcessStatus.API_UNAVAILABLE,
        ProcessStatus.ABORTED,
    }
)

#: The statuses of a process that was stopped by a user or ran to its end: it was aborted, or it completed.
STOPPED_PROCESS_STATUSES = frozenset({ProcessStatus.ABORTED, ProcessStatus.COMPLETED})


@strawberry.enum(name="BranchKind", graphql_name_from="value")
class BranchKind(strEnum):
    """Kind of step that fans out into child steps; stored in ``ProcessStepTable.branch_kind``."""

    PARALLEL = "parallel"
    MAP_PARALLEL = "map_parallel"


@dataclass(frozen=True)
class BranchSpec:
    """The structure of a step that fans out into child steps, exposed as :attr:`Step.branching`.

    It holds only the structure, not how the branches run: execution options such as the ``map_parallel`` items key
    live in the step function that the DSL builds.

    Args:
        name: Group name of the branching step, used to look the step up when a branch is retried or resumed.
        kind: The kind of fan-out.
        branches: The step lists that run per branch. Template kinds (``MAP_PARALLEL``, and later ``LOOP``) hold the
            single template they run for every item.
    """

    name: str
    kind: BranchKind
    branches: tuple[StepList, ...]

    def reconstruct_branch(self, branch_index: int) -> StepList:
        """Return the step list to run for ``branch_index``.

        Raises:
            IndexError: If ``branch_index`` is out of range, which only a non-template kind can be.
        """
        if self.kind == BranchKind.MAP_PARALLEL:
            return self.branches[0]
        return self.branches[branch_index]


class StepStatus(strEnum):
    SUCCESS = "success"
    SKIPPED = "skipped"
    SUSPEND = "suspend"
    WAITING = "waiting"
    AWAITING_CALLBACK = "awaiting_callback"
    FAILED = "failed"
    ABORT = "abort"
    COMPLETE = "complete"


class Process(Generic[S]):
    """ADT base class.

    This class defines an Algebraic Data Type - specifically a "sum type" - that defines the possible
    variants of a Process. It encapsulates the state and allows to fold _instances_ of a process into
    a single value. These instances correspond to subsequent steps of the process.
    """

    def __init__(self, s: S):
        self.s = s

    def map(self, f: Callable[[S], S]) -> Process[S]:
        """Apply a function to the process.

        >>> inc = lambda n: n + 1

        >>> Success(1).map(inc)
        Success 2

        >>> Skipped(1).map(inc)
        Skipped 2

        >>> Suspend(1).map(inc)
        Suspend 2

        >>> Waiting(1).map(inc)
        Waiting 2

        >>> AwaitingCallback(1).map(inc)
        AwaitingCallback 2

        >>> Abort(1).map(inc)
        Abort 2

        >>> Failed(1).map(inc)
        Failed 2

        >>> Complete(1).map(inc)
        Complete 2
        """

        def g(x: S) -> Process[S]:
            self_ = self.__class__
            return self_(f(x))

        return self._fold(g, g, g, g, g, g, g, g)

    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        """Unwrap the state from the Process category.

        >>> Success('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Success 'a'

        >>> Skipped('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Skipped 'a'

        >>> Suspend('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Suspend 'a'

        >>> Waiting('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Waiting 'a'

        >>> AwaitingCallback('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        AwaitingCallback 'a'

        >>> Abort('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Abort 'a'

        >>> Failed('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Failed 'a'

        >>> Complete('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Complete 'a'

        >>> Process('a')._fold(Success, Skipped, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)
        Traceback (most recent call last):
            ...
        NotImplementedError: Abstract function `_fold` must be implemented by the type constructor
        """
        raise NotImplementedError("Abstract function `_fold` must be implemented by the type constructor")

    def unwrap(self) -> S:
        """Get unwrapped state.

        >>> Success('a').unwrap()
        'a'

        >>> Skipped('a').unwrap()
        'a'

        >>> Suspend('a').unwrap()
        'a'

        >>> Waiting('a').unwrap()
        'a'

        >>> AwaitingCallback('a').unwrap()
        'a'

        >>> Abort('a').unwrap()
        'a'

        >>> Failed('a').unwrap()
        'a'

        >>> Complete('a').unwrap()
        'a'
        """
        return self._fold(identity, identity, identity, identity, identity, identity, identity, identity)

    def issuccess(self) -> bool:
        """Test if this instance is Success.

        >>> Success('a').issuccess()
        True

        >>> Skipped('a').issuccess()
        False

        >>> Suspend('a').issuccess()
        False

        >>> Waiting('a').issuccess()
        False

        >>> AwaitingCallback('a').issuccess()
        False

        >>> Abort('a').issuccess()
        False

        >>> Failed('a').issuccess()
        False

        >>> Complete('a').issuccess()
        False
        """
        return self._fold(
            const(True),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
        )

    def isskipped(self) -> bool:
        """Test if this instance is Skipped.

        >>> Success('a').isskipped()
        False

        >>> Skipped('a').isskipped()
        True

        >>> Suspend('a').isskipped()
        False

        >>> Waiting('a').isskipped()
        False

        >>> AwaitingCallback('a').isskipped()
        False

        >>> Abort('a').isskipped()
        False

        >>> Failed('a').isskipped()
        False

        >>> Complete('a').isskipped()
        False
        """
        return self._fold(
            const(False),
            const(True),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
        )

    def issuspend(self) -> bool:
        """Test if this instance is Suspend.

        >>> Success('a').issuspend()
        False

        >>> Skipped('a').issuspend()
        False

        >>> Suspend('a').issuspend()
        True

        >>> Waiting('a').issuspend()
        False

        >>> AwaitingCallback('a').issuspend()
        False

        >>> Abort('a').issuspend()
        False

        >>> Failed('a').issuspend()
        False

        >>> Complete('a').issuspend()
        False
        """
        return self._fold(
            const(False),
            const(False),
            const(True),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
        )

    def iswaiting(self) -> bool:
        """Test if this instance is Waiting.

        >>> Success('a').iswaiting()
        False

        >>> Skipped('a').iswaiting()
        False

        >>> Suspend('a').iswaiting()
        False

        >>> Waiting('a').iswaiting()
        True

        >>> AwaitingCallback('a').iswaiting()
        False

        >>> Abort('a').iswaiting()
        False

        >>> Failed('a').iswaiting()
        False

        >>> Complete('a').iswaiting()
        False
        """
        return self._fold(
            const(False),
            const(False),
            const(False),
            const(True),
            const(False),
            const(False),
            const(False),
            const(False),
        )

    def isawaitingcallback(self) -> bool:
        """Test if this instance is AwaitingCallback.

        >>> Success('a').isawaitingcallback()
        False

        >>> Skipped('a').isawaitingcallback()
        False

        >>> Suspend('a').isawaitingcallback()
        False

        >>> Waiting('a').isawaitingcallback()
        False

        >>> AwaitingCallback('a').isawaitingcallback()
        True

        >>> Abort('a').isawaitingcallback()
        False

        >>> Failed('a').isawaitingcallback()
        False

        >>> Complete('a').isawaitingcallback()
        False
        """
        return self._fold(
            const(False),
            const(False),
            const(False),
            const(False),
            const(True),
            const(False),
            const(False),
            const(False),
        )

    def isabort(self) -> bool:
        """Test if this instance is Abort.

        >>> Success('a').isabort()
        False

        >>> Skipped('a').isabort()
        False

        >>> Suspend('a').isabort()
        False

        >>> Waiting('a').isabort()
        False

        >>> AwaitingCallback('a').isabort()
        False

        >>> Abort('a').isabort()
        True

        >>> Failed('a').isabort()
        False

        >>> Complete('a').isabort()
        False
        """
        return self._fold(
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(True),
            const(False),
            const(False),
        )

    def isfailed(self) -> bool:
        """Test if this instance is Waiting.

        >>> Success('a').isfailed()
        False

        >>> Skipped('a').isfailed()
        False

        >>> Suspend('a').isfailed()
        False

        >>> Waiting('a').isfailed()
        False

        >>> AwaitingCallback('a').isfailed()
        False

        >>> Abort('a').isfailed()
        False

        >>> Failed('a').isfailed()
        True

        >>> Complete('a').isfailed()
        False
        """
        return self._fold(
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(True),
            const(False),
        )

    def iscomplete(self) -> bool:
        """Test if this instance is Complete.

        >>> Success('a').iscomplete()
        False

        >>> Skipped('a').iscomplete()
        False

        >>> Suspend('a').iscomplete()
        False

        >>> Waiting('a').iscomplete()
        False

        >>> AwaitingCallback('a').iscomplete()
        False

        >>> Abort('a').iscomplete()
        False

        >>> Failed('a').iscomplete()
        False

        >>> Complete('a').iscomplete()
        True
        """
        return self._fold(
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(False),
            const(True),
        )

    def __eq__(self, other: object) -> bool:
        """Test two instances for equality.

        >>> Success('a') == Success('a')
        True

        >>> Success('a') != Success('b')
        True

        >>> Success('a') != Suspend('a')
        True

        >>> Success('a') != Waiting('a')
        True

        >>> Success('a') != AwaitingCallback('a')
        True

        >>> Suspend('a') != Abort('a')
        True

        >>> Success('a') != 'a'
        True
        """
        return self.__class__ == other.__class__ and self.s == cast(Process, other).s

    @property
    def status(self) -> StepStatus:
        """Show status.

        >>> Success({}).status
        <StepStatus.SUCCESS: 'success'>

        >>> Skipped({}).status
        <StepStatus.SKIPPED: 'skipped'>

        >>> Suspend({}).status
        <StepStatus.SUSPEND: 'suspend'>

        >>> Waiting({}).status
        <StepStatus.WAITING: 'waiting'>

        >>> AwaitingCallback({}).status
        <StepStatus.AWAITING_CALLBACK: 'awaiting_callback'>

        >>> Abort({}).status
        <StepStatus.ABORT: 'abort'>

        >>> Failed({}).status
        <StepStatus.FAILED: 'failed'>

        >>> Complete({}).status
        <StepStatus.COMPLETE: 'complete'>
        """
        ss = getattr(self, "__name__", self.__class__.__name__).upper()
        return StepStatus[ss]

    @staticmethod
    def from_status(status: StepStatus, state: S) -> Process | None:
        """Make Process based on status and state.

        >>> Process.from_status('success', {})
        Success {}

        >>> Process.from_status('skipped', {})
        Skipped {}

        >>> Process.from_status('suspend', {})
        Suspend {}

        >>> Process.from_status('waiting', {})
        Waiting {}

        >>> Process.from_status('awaiting_callback', {})
        AwaitingCallback {}

        >>> Process.from_status('abort', {})
        Abort {}

        >>> Process.from_status('failed', {})
        Failed {}

        >>> Process.from_status('complete', {})
        Complete {}

        >>> Process.from_status('unknown', {})

        """
        status_class = _STATUSES.get(status)
        return status_class(state) if status_class else None

    @property
    def overall_status(self) -> ProcessStatus:
        """Show overall status of process or task.

        >>> Success({}).overall_status
        <ProcessStatus.RUNNING: 'running'>

        >>> Skipped({}).overall_status
        <ProcessStatus.RUNNING: 'running'>

        >>> Suspend({}).overall_status
        <ProcessStatus.SUSPENDED: 'suspended'>

        >>> Waiting({}).overall_status
        <ProcessStatus.WAITING: 'waiting'>

        >>> AwaitingCallback({}).overall_status
        <ProcessStatus.AWAITING_CALLBACK: 'awaiting_callback'>

        >>> Abort({}).overall_status
        <ProcessStatus.ABORTED: 'aborted'>

        >>> Failed({}).overall_status
        <ProcessStatus.FAILED: 'failed'>

        >>> Complete({}).overall_status
        <ProcessStatus.COMPLETED: 'completed'>
        """
        return self._fold(
            const(ProcessStatus.RUNNING),
            const(ProcessStatus.RUNNING),
            const(ProcessStatus.SUSPENDED),
            const(ProcessStatus.WAITING),
            const(ProcessStatus.AWAITING_CALLBACK),
            const(ProcessStatus.ABORTED),
            const(ProcessStatus.FAILED),
            const(ProcessStatus.COMPLETED),
        )

    def __repr__(self) -> str:
        """Show self.

        >>> repr(Success({}))
        'Success {}'

        >>> repr(Skipped({}))
        'Skipped {}'

        >>> repr(Suspend({}))
        'Suspend {}'

        >>> repr(Waiting({}))
        'Waiting {}'

        >>> repr(AwaitingCallback({}))
        'AwaitingCallback {}'

        >>> repr(Abort({}))
        'Abort {}'

        >>> repr(Failed({}))
        'Failed {}'

        >>> repr(Complete({}))
        'Complete {}'
        """
        name = self.__class__.__name__
        return f"{name} {self.s!r}"

    def on_success(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Success.

        >>> def assign_b(d):
        ...     d["b"] = 2
        ...     return d
        >>> Success({"a":1}).on_success(assign_b)
        Success {'a': 1, 'b': 2}

        >>> Failed({"a": 1}).on_success(assign_b)
        Failed {'a': 1}
        """
        return self.map(f) if self.issuccess() else self

    def on_skipped(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Skipped."""
        return self.map(f) if self.isskipped() else self

    def on_suspend(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Suspend."""
        return self.map(f) if self.issuspend() else self

    def on_waiting(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Waiting."""
        return self.map(f) if self.iswaiting() else self

    def on_awaiting_callback(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when AwaitingCallback."""
        return self.map(f) if self.isawaitingcallback() else self

    def on_abort(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Abort."""
        return self.map(f) if self.isabort() else self

    def on_failed(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Failed."""
        return self.map(f) if self.isfailed() else self

    def on_complete(self, f: Callable[[S], S]) -> Process[S]:
        """Apply function on Process state only when Complete."""
        return self.map(f) if self.iscomplete() else self

    def execute_step(self, step: Callable[[S], Process[S]]) -> Process[S]:
        """Execute a step transition based on a step function.

        A step can only be executed if the current state is success or skipped.

        >>> Success({"a":1}).execute_step(lambda s: Success(s))
        Success {'a': 1}
        >>> Success({"a":1}).execute_step(lambda s: Failed(s))
        Failed {'a': 1}

        >>> Waiting({"a":1}).execute_step(lambda s: Failed(s))
        Waiting {'a': 1}

        """

        return self._fold(step, step, Suspend, Waiting, AwaitingCallback, Abort, Failed, Complete)

    def abort(self) -> Process[S]:
        """Abort process.

        Always works except for completed processes
        """
        return self._fold(Abort, Abort, Abort, Abort, Abort, Abort, Abort, Complete)

    def resume(self, resume_suspend: Callable[[Process[S]], Process[S]]) -> Process[S]:
        """Resume process.

        Cannot resume Abort or Complete states

        Args:
            resume_suspend: function to call on resuming a suspended state. Might fail and determine the next state


        >>> Suspend({"a":1}).resume(lambda s: s)
        Success {'a': 1}

        >>> Success({"a":1}).resume(lambda s: Failed({"error": "Exception!!"}))
        Success {'a': 1}

        >>> Failed({"a":1}).resume(lambda s: Failed({"error": "Exception!!"}))
        Success {'a': 1}

        >>> Suspend({"a":1}).resume(lambda s: Failed({"error": "Exception!!"}))
        Failed {'error': 'Exception!!'}
        """

        next_state = self._fold(Success, Success, Success, Success, Success, Abort, Success, Complete)
        if self.issuspend() or self.isawaitingcallback():
            return resume_suspend(next_state)  # type: ignore

        return next_state  # type: ignore


class Success(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return success(self.s)


class Skipped(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return skipped(self.s)


class Suspend(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return suspend(self.s)


class Waiting(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return waiting(self.s)


class AwaitingCallback(Process[S]):
    __name__ = "Awaiting_Callback"

    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return awaiting_callback(self.s)


class Abort(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return abort(self.s)


class Failed(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return failed(self.s)


class Complete(Process[S]):
    def _fold(
        self,
        success: Callable[[S], F],
        skipped: Callable[[S], F],
        suspend: Callable[[S], F],
        waiting: Callable[[S], F],
        awaiting_callback: Callable[[S], F],
        abort: Callable[[S], F],
        failed: Callable[[S], F],
        complete: Callable[[S], F],
    ) -> F:
        return complete(self.s)


_STATUSES = {
    StepStatus.SUCCESS: Success,
    StepStatus.SKIPPED: Skipped,
    StepStatus.SUSPEND: Suspend,
    StepStatus.WAITING: Waiting,
    StepStatus.AWAITING_CALLBACK: AwaitingCallback,
    StepStatus.ABORT: Abort,
    StepStatus.FAILED: Failed,
    StepStatus.COMPLETE: Complete,
}

_NUM_STATUSES = len(_STATUSES)


def cond_bind(log: BoundLogger, state: dict[str, Any], key: str, as_key: str | None = None) -> BoundLogger:
    """Conditionally (on presence of key) build Structlog context."""
    if as_key is None:
        as_key = key
    if key in state:
        return log.bind(**{as_key: state[key]})
    return log


def log_mutations(old_process_state: State) -> Callable[[State], None]:
    def _log_mutations(new_process_state: State) -> None:
        mutations = {
            k: v for k, v in new_process_state.items() if k not in old_process_state or old_process_state[k] != v
        }
        logger.debug("Step returned a result state.", mutations=mutations)

    return _log_mutations


def log_workflow_failure(error: ErrorDict) -> None:
    """Log the error state from a failed workflow."""
    logger.info("Workflow returned an error.", **error)


def invalidate_status_counts() -> None:
    """Broadcast invalidate status counts to the websocket."""
    from orchestrator.core.websocket import broadcast_invalidate_status_counts

    broadcast_invalidate_status_counts()


def capture_workflow_failure(err: Any) -> None:
    """Capture the exception from a failed workflow.

    This may provide useful insights into application or infra errors.
    However, this may also cause sentry issues for exceptions that are "business as usual".
    In that case, you can pass a function `app.add_sentry(before_send=before_send)` in which you can evaluate
    exceptions and prevent sending them to sentry.
    https://docs.sentry.io/platforms/python/configuration/filtering/
    """
    match err:
        case Exception() if app_settings.TRACING_ENABLED:
            import sentry_sdk

            sentry_sdk.capture_exception(err)
        case _:
            pass


def is_paused(process: Process) -> bool:
    """Test whether a step loop stopped because the workflow engine is paused: the process carries `ENGINE_PAUSED_KEY`.

    >>> is_paused(Success({}))
    False

    >>> is_paused(Success({ENGINE_PAUSED_KEY: True}))
    True

    >>> is_paused(Failed(ValueError("not a dict state")))
    False
    """
    state = process.unwrap()
    return isinstance(state, dict) and bool(state.get(ENGINE_PAUSED_KEY))


def _marks_step_group_in_progress(state: State, group_name: str) -> bool:
    """Test whether ``state`` is that of the step group ``group_name`` between its first and its last sub-step.

    The first sub-step of a group adds ``__step_group`` to the state, and each one sets ``__sub_step``. The last
    sub-step removes both. The key must name ``group_name``: a later step can carry the marker of another group on.

    >>> _marks_step_group_in_progress({"__step_group": "Group", "__sub_step": "Group - Enter"}, "Group")
    True

    >>> _marks_step_group_in_progress({"__step_group": "Other group", "__sub_step": "Other group - Enter"}, "Group")
    False

    >>> _marks_step_group_in_progress({"__sub_step": "Group - Enter"}, "Group")
    False
    """
    return state.get("__step_group") == group_name and "__sub_step" in state


def is_step_group_in_progress(process: Process, step_: Step) -> bool:
    """Test whether ``process``, the row of ``step_``, is that of a step group whose last sub-step did not run yet.

    A group that a pause stopped in between continues after its ``__sub_step`` when it runs again. A group that
    failed, suspended or awaits a callback is not in progress: a retry or a resume handles those. ``step_`` must be a
    step group and the marker in the row must name it, so a row of a plain step, or of another group, that carries the
    marker is not taken for the group.

    >>> group = step_group("Group", begin >> step("Group - sub step")(dict))
    >>> in_progress = {"__step_group": "Group", "__sub_step": "Group - Enter"}

    >>> is_step_group_in_progress(Success(in_progress), group)
    True

    >>> is_step_group_in_progress(Skipped(in_progress), group)
    True

    >>> is_step_group_in_progress(Success({"a": 1}), group)
    False

    >>> is_step_group_in_progress(Suspend(in_progress), group)
    False

    >>> is_step_group_in_progress(Success(in_progress), step("Group")(dict))
    False
    """
    return (
        (process.issuccess() or process.isskipped())
        and step_.sub_steps is not None
        and _marks_step_group_in_progress(process.unwrap(), step_.name)
    )


def _can_run_next_step(process: Process) -> bool:
    """Test whether a step loop runs the step after ``process``: it succeeded or was skipped, and is not paused.

    >>> _can_run_next_step(Skipped({}))
    True

    >>> _can_run_next_step(Success({ENGINE_PAUSED_KEY: True}))
    False

    >>> _can_run_next_step(Complete({}))
    False
    """
    return not is_paused(process) and (process.issuccess() or process.isskipped())


def _with_engine_paused(process: Process) -> Process:
    """Return ``process`` with the pause marker that :func:`is_paused` tests for."""
    return process.map(lambda s: s | {ENGINE_PAUSED_KEY: True})


def _without_engine_paused(process: Process) -> Process:
    """Return ``process`` without the pause marker that :func:`is_paused` tests for."""
    return process.map(lambda s: {key: value for key, value in s.items() if key != ENGINE_PAUSED_KEY})


def _exec_step(
    process: Process,
    step_: Step,
    dblogstep: StepLogFuncInternal,
    consolelogger: BoundLogger,
) -> Process:
    """Execute a single workflow step, returning the resulting Process."""
    consolelogger = consolelogger.bind(step_name=step_.name)
    mutationlogger = log_mutations(process.unwrap())
    step_start_time: float | None = None

    try:
        with transactional(db, logger):
            engine_status = get_engine_settings_table()
            if engine_status.global_lock:
                consolelogger.info(
                    "Not executing Step as the workflow engine is Paused. Process will remain in state 'running'"
                )
                return _with_engine_paused(process)

        step_start_time = nowtz().timestamp()
        process = process.map(lambda s: s | {STEP_STARTED_AT_KEY: step_start_time})
        step_result_process = process.execute_step(step_)
    except Exception as e:
        consolelogger.error("An exception occurred while executing the workflow step.", exc_info=e)
        step_result_process = Failed(e)

    # A step group whose sub-steps stopped on a pause returns the pause marker (see `ENGINE_PAUSED_KEY`). Its sub-steps
    # logged their rows, so logging the group would complete its row, and so the group: return it as it is.
    if is_paused(step_result_process):
        return step_result_process

    # Convert ErrorState to ErrorDict when Failed or Waiting before writing to the database
    # as bare exceptions are not JSON serializable
    # A failed or waiting step has no start key in its state, so add it. The step logger stores the real start time.
    start_key = {} if step_start_time is None else {STEP_STARTED_AT_KEY: step_start_time}

    def error_to_dict(error_state: Any) -> State:
        return start_key | error_state_to_dict(error_state)

    result_to_log = step_result_process.on_failed(error_to_dict).on_waiting(error_to_dict)
    result_to_log.on_success(mutationlogger).on_failed(log_workflow_failure).on_waiting(log_workflow_failure)

    # Capture the original exception that caused the workflow to fail
    step_result_process.on_failed(capture_workflow_failure)

    with transactional(db, logger):
        process = dblogstep(step_, result_to_log)
    consolelogger.debug("Workflow step executed.", process_status=process.status)
    return process


def _exec_steps(steps: StepList, starting_process: Process, dblogstep: StepLogFuncInternal) -> Process:
    """Execute the workflow steps one by one until a Process state other than Success or Skipped is reached.

    The loop also stops on the first step that was not executed because the workflow engine is paused, see
    :func:`is_paused`. No later step is offered to the engine, even when the engine's lock is released meanwhile.
    """
    consolelogger = cond_bind(logger, starting_process.unwrap(), "reporter", "created_by")
    process = starting_process
    for step_ in steps:
        if not _can_run_next_step(process):
            break
        process = _exec_step(process, step_, dblogstep, consolelogger)
    return process


def runwf(pstat: ProcessStat, logstep: StepLogFunc) -> Process:
    """Run workflow optionally adding extra state.

    The extra state is used on resume and to set initial state
    """
    steps = pstat.log

    def _logstep(*x: Any) -> Process:
        return logstep(pstat, *x)

    logger.bind(workflow=pstat.workflow.name)

    def resume_suspend(process: Process) -> Process:
        state = process.unwrap()
        if "__step_group" in state:
            step = steps[0]
        else:
            step = steps.pop(0)
        return _logstep(step, process)

    next_state = pstat.state.resume(resume_suspend)
    # Set the step_log_fn in the contextvar.
    # This enables recursive step execution of sub steps with the same StepLogFunc.
    # Should probably be refactored at some point as contextvars is a kind of global state.
    step_log_fn_var.set(_logstep)
    process_stat_var.set(pstat)
    executed_steps = _exec_steps(steps, next_state, _logstep)
    # Strip the pause marker, see `ENGINE_PAUSED_KEY`
    if is_paused(executed_steps):
        executed_steps = _without_engine_paused(executed_steps)
    if executed_steps.overall_status == ProcessStatus.FAILED:
        invalidate_status_counts()
    return executed_steps


def abort_wf(pstat: ProcessStat, logstep: StepLogFunc) -> Process:
    """Abort a suspended workflow."""

    if not pstat.state.iscomplete():
        abort_func = make_step_function(Abort, "User Aborted")

        state = pstat.state.abort()

        with transactional(db, logger):
            return logstep(pstat, abort_func, state)
    return pstat.state


def fail_awaiting_wf(pstat: ProcessStat, logstep: StepLogFunc, reason: str = "Callback timed out") -> Process:
    """Fail a workflow that is stuck awaiting a callback.

    Overwrites the existing AWAITING_CALLBACK step in place (via ``__replace_last_state``) and turns it into FAILED, so
    the process can be retried or aborted through the normal flows. The ``isawaitingcallback`` guard makes this a no-op
    when the callback has arrived in the meantime, which also protects against the callback-arrives-during-sweep race.
    """
    if not pstat.state.isawaitingcallback():
        return pstat.state

    fail_func = make_step_function(Failed, reason)
    state = Failed({**pstat.state.unwrap(), "error": reason, "__replace_last_state": True})

    with transactional(db, logger):
        return logstep(pstat, fail_func, state)


@_purestep("Start")
def init(state: State) -> Process:
    """Start of workflow."""
    return Success(state)


@_purestep("Done")
def done(state: State) -> Process:
    """End of workflow."""
    return Complete(state)


@_purestep("Abort")
def abort(state: State) -> Process:
    """End of aborted workflow."""
    return Abort(state)


# A `StepList` constructor to be used in reusable step sequences.
begin = StepList()
