# Copyright 2019-2026 SURF, GÉANT.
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

from copy import deepcopy
from functools import reduce
from typing import Any, NoReturn
from unittest import mock
from uuid import UUID, uuid4

import pytest

from nwastdlib import const
from orchestrator.core.api.api_v1.endpoints.processes import get_steps_to_evaluate_for_rbac
from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import db
from orchestrator.core.services.processes import SYSTEM_USER
from orchestrator.core.targets import Target
from orchestrator.core.testing import (
    WorkflowInstanceForTests,
    assert_aborted,
    assert_complete,
    assert_failed,
    assert_state,
    assert_success,
    assert_suspended,
    assert_waiting,
    extract_error,
    resume_workflow,
    run_workflow,
)
from orchestrator.core.utils.errors import error_state_to_dict
from orchestrator.core.workflow import (
    Abort,
    Complete,
    Failed,
    Process,
    ProcessStat,
    Skipped,
    Step,
    StepImportance,
    StepLogFunc,
    StepStatus,
    Success,
    Suspend,
    Waiting,
    abort,
    abort_wf,
    begin,
    conditional,
    done,
    focussteps,
    init,
    inputstep,
    retrystep,
    runwf,
    step,
    step_group,
    steplens,
    workflow,
)
from orchestrator.core.workflow import _purestep as purestep
from pydantic_forms.core import FormPage
from pydantic_forms.types import FormGenerator, State, UUIDstr


@step("Step 1")
def step1():
    return {"steps": [1]}


@step("Step 2")
def step2(steps):
    return {"steps": [*steps, 2]}


@step("Step 3")
def step3(steps):
    return {"steps": [*steps, 3]}


@inputstep("Input Name", assignee=Assignee.SYSTEM)
def user_action() -> type[FormPage]:
    class Form(FormPage):
        name: str

    return Form


@retrystep("Waiting step")
def soft_fail():
    raise ValueError("Failure Message")


@step("Fail")
def fail():
    raise ValueError("Failure Message")


@workflow()
def sample_workflow():
    return begin >> step1 >> step2 >> step3


def test_process_state_assertions():
    process_success = Success({"done": True})
    assert_success(process_success)
    with pytest.raises(AssertionError):
        assert_failed(process_success)

    process_failed_with_message = Failed("Failure message")

    assert_failed(process_failed_with_message)

    with pytest.raises(AssertionError):
        assert_success(process_failed_with_message)

    process_failed_with_exception = Failed(ValueError("A is not B"))

    assert_failed(process_failed_with_exception)

    with pytest.raises(ValueError):
        # When a Failed or Waiting state is encountered with an exception it will be reraised
        assert_success(process_failed_with_exception)


def create_new_process_stat(workflow, initial_state):
    return ProcessStat(
        process_id=str(uuid4()),
        workflow=workflow,
        state=Success(initial_state),
        log=workflow.steps,
        current_user=SYSTEM_USER,
    )


def test_exec_through_all_steps():
    log = []

    pstat = create_new_process_stat(sample_workflow, {})
    result = runwf(pstat, store(log))
    assert_success(result)
    assert_state(result, {"steps": [1, 2, 3]})


def test_store_all_steps():
    log = []

    pstat = create_new_process_stat(sample_workflow, {})
    runwf(pstat, store(log))

    assert [
        ("Step 1", Success({"steps": [1], "__last_step_started_at": mock.ANY})),
        ("Step 2", Success({"steps": [1, 2], "__last_step_started_at": mock.ANY})),
        ("Step 3", Success({"steps": [1, 2, 3], "__last_step_started_at": mock.ANY})),
    ] == log


def test_recover():
    log = []

    p = ProcessStat(
        process_id=1,
        workflow=sample_workflow,
        state=Success({"steps": [4]}),
        log=sample_workflow.steps[1:],
        current_user="john.doe",
    )
    result = runwf(p, store(log))
    assert_success(result)
    assert_state(result, {"steps": [4, 2, 3]})


def test_waiting():
    wf = workflow()(lambda: begin >> step1 >> soft_fail >> step2)

    log = []

    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))

    assert_waiting(result)
    assert extract_error(result) == "Failure Message"

    assert [
        ("Step 1", Success({"steps": [1], "__last_step_started_at": mock.ANY})),
        (
            "Waiting step",
            Waiting(
                {
                    "class": "ValueError",
                    "error": "Failure Message",
                    "traceback": mock.ANY,
                    "__last_step_started_at": mock.ANY,
                }
            ),
        ),
    ] == log


def test_resume_waiting_workflow():
    hack = {"error": True}

    @retrystep("Waiting step")
    def soft_fail():
        if hack["error"]:
            raise ValueError("error")
        return {"some_key": True}

    wf = workflow()(lambda: begin >> step1 >> soft_fail >> step2)

    log = []

    state = Waiting({"steps": [1]})

    hack["error"] = False
    p = ProcessStat(process_id=1, workflow=wf, state=state, log=wf.steps[1:], current_user="john.doe")
    result = runwf(p, logstep=store(log))

    assert_success(result)
    assert [
        ("Waiting step", Success({"steps": [1], "some_key": True, "__last_step_started_at": mock.ANY})),
        ("Step 2", Success({"steps": [1, 2], "some_key": True, "__last_step_started_at": mock.ANY})),
    ] == log


def test_suspend():
    wf = workflow()(lambda: begin >> step1 >> user_action >> step2)

    log = []

    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))

    assert_suspended(result)
    assert [
        ("Step 1", Success({"steps": [1], "__last_step_started_at": mock.ANY})),
        ("Input Name", Suspend({"steps": [1], "__last_step_started_at": mock.ANY})),
    ] == log


def test_resume_suspended_workflow():
    wf = workflow()(lambda: begin >> step1 >> user_action >> step2)

    log = []

    p = ProcessStat(
        process_id=1,
        workflow=wf,
        state=Suspend({"steps": [1], "name": "Jane Doe"}),
        log=wf.steps[1:],
        current_user="john.doe",
    )
    result = runwf(p, logstep=store(log))

    assert_success(result)
    assert result == Success({"steps": [1, 2], "name": "Jane Doe", "__last_step_started_at": mock.ANY})
    assert [
        ("Input Name", Success({"steps": [1], "name": "Jane Doe"})),
        ("Step 2", Success({"steps": [1, 2], "name": "Jane Doe", "__last_step_started_at": mock.ANY})),
    ] == log


def test_abort():
    wf = workflow()(lambda: init >> abort)

    log = []

    pstat = create_new_process_stat(wf, {"name": "aborting"})
    result = runwf(pstat, store(log))
    assert_aborted(result)
    assert_state(result, {"name": "aborting"})


def test_failed_step():
    wf = workflow()(lambda: init >> fail)

    log = []

    pstat = create_new_process_stat(wf, {"name": "init-state"})
    result = runwf(pstat, store(log))
    assert_failed(result)
    assert extract_error(result) == "Failure Message"
    assert [
        ("Start", Success({"name": "init-state", "__last_step_started_at": mock.ANY})),
        (
            "Fail",
            Failed(
                {
                    "class": "ValueError",
                    "error": "Failure Message",
                    "traceback": mock.ANY,
                    "__last_step_started_at": mock.ANY,
                }
            ),
        ),
    ] == log


def test_failed_log_step():
    wf = workflow()(lambda: init >> done)

    def failing_store(stat, step, state):
        return Failed(error_state_to_dict(Exception("Failure Message")))

    pstat = create_new_process_stat(wf, {"name": "init-state"})
    result = runwf(pstat, failing_store)
    assert_failed(result)
    assert extract_error(result) == "Failure Message"


def test_exception_log_step():
    wf = workflow()(lambda: init >> done)

    def failing_store(stat, step, state):
        raise Exception("Failing store error")

    with pytest.raises(Exception) as exc_info:
        pstat = create_new_process_stat(wf, {"name": "init-state"})
        runwf(pstat, failing_store)
    assert "Failing store error" in str(exc_info.value)


def test_complete():
    wf = workflow()(lambda: init >> done)

    log = []
    pstat = create_new_process_stat(wf, {"name": "completion"})
    result = runwf(pstat, store(log))
    assert_complete(result)
    assert_state(result, {"name": "completion"})


def test_workflows_processes():
    wf = workflow()(lambda: init >> done)

    log = []
    pstat = create_new_process_stat(wf, {"name": "completion"})
    result = runwf(pstat, store(log))
    assert_complete(result)
    assert_state(result, {"name": "completion"})


def test_abort_workflow():
    wf = workflow()(lambda: begin >> step1 >> user_action)

    log = []
    state = {"steps": [1]}
    pstat = ProcessStat(process_id=1, workflow=wf, state=Success(state), log=wf.steps[1:], current_user="john.doe")

    result = abort_wf(pstat, store(log))

    assert Abort({"steps": [1]}) == result
    assert log == [("User Aborted", Abort(state))]


def test_focus_state():
    @step("Step that works on substate")
    def substep():
        return {"result": "substep"}

    subwf = focussteps("sub")
    wf = workflow()(lambda: subwf(substep) >> done)

    log = []
    pstat = create_new_process_stat(wf, {"sub": {}})
    result = runwf(pstat, store(log))
    assert_complete(result)
    assert_state(result, {"sub": {"result": "substep"}})

    # Test on empty key
    subwf = focussteps("sub")
    wf = workflow()(lambda: subwf(substep) >> done)

    log = []
    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))
    assert_complete(result)
    assert_state(result, {"sub": {"result": "substep"}})


def test_error_in_focus_state():
    @step("Step that works on substate")
    def substep():
        raise ValueError("Error")

    subwf = focussteps("sub")
    wf = workflow()(lambda: subwf(substep) >> done)

    log = []
    pstat = create_new_process_stat(wf, {"sub": {}})
    result = runwf(pstat, store(log))
    assert_failed(result)
    assert extract_error(result) == "Error"


def test_input_in_substate() -> None:
    @inputstep("Input Name", assignee=Assignee.SYSTEM)
    def input_action(state: State) -> FormGenerator:
        class SubForm(FormPage):
            a: int

        class TestForm(FormPage):
            sub: SubForm

        user_input = yield TestForm

        return user_input.model_dump()

    wf = workflow()(lambda: begin >> input_action >> purestep("process inputs")(Success))

    log: list[tuple[str, Process]] = []
    process_id = uuid4()
    p = ProcessStat(
        process_id=process_id,
        workflow=wf,
        state=Suspend({"sub": {"a": 1, "b": 2}}),
        log=wf.steps[1:],
        current_user="john.doe",
    )
    result = runwf(p, logstep=store(log))

    assert_success(result)
    assert_state(result, {"sub": {"a": 1, "b": 2}})


def test_skip_step():
    wf = workflow()(lambda: init >> purestep("Skipped")(Skipped) >> done)

    log = []
    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))
    assert_complete(result)

    skipped = [x[1] for x in log if x[0] == "Skipped"]
    assert skipped[0].isskipped()


def test_conditionally_skip_a_step():
    @step("Inc N")
    def inc_n(n=0):
        return {"n": n + 1}

    limit_to_10 = conditional(lambda s: s.get("n", 0) < 10)

    incs = [limit_to_10(inc_n) for _ in range(0, 25)]
    wf = workflow()(lambda: init >> reduce(lambda acc, e: acc >> e, incs) >> done)

    log = []

    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))
    assert_complete(result)
    # from ipdb import set_trace; set_trace()
    assert_state(result, {"n": 10})
    assert len([x for x in log if x[1].isskipped()]) == 15, "15 steps should be skipped"


def test_conditional_group_predicate_true_for_all_steps():
    """Predicate is evaluated per step at execution time.

    A step outside the group that mutates state before the group runs
    means both steps inside the group see the updated state when their
    individual predicates are evaluated.
    """

    @step("Enable flag")
    def enable_flag():
        return {"enable": True}

    @step("Step A")
    def step_a(counter=0):
        return {"counter": counter + 1}

    @step("Step B")
    def step_b(counter=0):
        return {"counter": counter + 1}

    if_flag = conditional(lambda s: s.get("enable", False))

    wf = workflow()(lambda: init >> enable_flag >> if_flag(begin >> step_a >> step_b) >> done)

    log = []
    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))
    assert_complete(result)
    assert_state(result, {"enable": True, "counter": 2})
    assert len([x for x in log if x[1].isskipped()]) == 0, "no steps should be skipped"


def test_conditional_group_predicate_reevaluated_between_steps():
    """Predicate is evaluated independently for each step in the group.

    A step *inside* the group that mutates state can change the predicate
    result for subsequent steps in the same group.
    """

    @step("Step A")
    def step_a(counter=0):
        return {"counter": counter + 1}

    @step("Disable flag")
    def disable_flag():
        return {"enable": False}

    @step("Step B")
    def step_b(counter):
        return {"counter": counter + 1}

    # predicate starts True (flag absent defaults to True), disable_flag sets it False
    if_flag = conditional(lambda s: s.get("enable", True))

    wf = workflow()(lambda: init >> if_flag(begin >> step_a >> disable_flag >> step_b) >> done)

    log = []
    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, store(log))
    assert_complete(result)
    # step_a ran (counter=1), disable_flag ran (enable=False), step_b was skipped
    # counter remains 1, not 2, because step_b never executed
    assert_state(result, {"enable": False, "counter": 1})
    assert len([x for x in log if x[1].isskipped()]) == 1, "only step_b should be skipped"


def store(log) -> StepLogFunc:
    def _store(_: ProcessStat, step_: Step, process: Process):
        state = process.unwrap()
        step_name = state.pop("__step_name_override", step_.name)
        state.pop("__step_importance_override", None)
        keys_to_remove = state.get("__remove_keys", []) + ["__remove_keys"]
        for k in keys_to_remove:
            state.pop(k, None)
        if state.pop("__replace_last_state", None):
            log[-1] = (step_name, process)
        else:
            log.append((step_name, process))
        return process

    return _store


def test_failing_inputstep_with_form_state_params() -> None:
    @inputstep("Modify", assignee=Assignee.SYSTEM)
    def modify(subscription_id: UUIDstr) -> NoReturn:
        raise Exception("Something went wrong")

    class Form(FormPage):
        subscription_id: UUID

    @workflow(initial_input_form=const(Form))
    def inject_args_test_workflow():
        return init >> modify >> done

    with WorkflowInstanceForTests(inject_args_test_workflow, "inject_args_test_workflow"):
        init_state = {"subscription_id": uuid4()}

        result, process, step_log = run_workflow("inject_args_test_workflow", init_state)
        assert_suspended(result)
        step_log_copy = deepcopy(step_log)

        with pytest.raises(Exception) as e:
            resume_workflow(process, step_log, {})

        assert "Something went wrong" in str(e.value)
        assert step_log_copy == step_log  # No steps have been logged because of the error


def test_update_wrapper():
    @step("Whatever")
    def whatever():
        """Do whatever."""
        pass

    assert whatever.__doc__ == "Do whatever."


def test_step_group_basic():
    @step("Sub step 1")
    def sub_step1(n):
        return {"x": n + 1}

    @step("Sub step 2")
    def sub_step2(n, x):
        return {"x": x * n}

    @step("Sub step 3")
    def sub_step3(n, x):
        return {"x": x + n}

    group = step_group("Multiple steps", begin >> sub_step1 >> sub_step2 >> sub_step3)

    wf = workflow()(lambda: init >> step1 >> step2 >> group >> step3 >> done)

    log = []

    pstat = create_new_process_stat(wf, {"n": 3})
    result = runwf(pstat, store(log))
    assert_complete(result)

    assert log == [
        ("Start", Success({"n": 3, "__last_step_started_at": mock.ANY})),
        ("Step 1", Success({"n": 3, "steps": [1], "__last_step_started_at": mock.ANY})),
        ("Step 2", Success({"n": 3, "steps": [1, 2], "__last_step_started_at": mock.ANY})),
        ("Multiple steps", Success({"n": 3, "steps": [1, 2], "x": 15, "__last_step_started_at": mock.ANY})),
        ("Step 3", Success({"n": 3, "steps": [1, 2, 3], "x": 15, "__last_step_started_at": mock.ANY})),
        ("Done", Complete({"n": 3, "steps": [1, 2, 3], "x": 15, "__last_step_started_at": mock.ANY})),
    ]


def test_step_group_with_inputform_suspend():
    @step("Validate name")
    def validate_name(name):
        return {"name_validate": name}

    group = step_group("Multistep", begin >> step2 >> user_action >> validate_name)

    wf = workflow()(lambda: init >> step1 >> group >> step3 >> done)

    log = []

    pstat = create_new_process_stat(wf, {})
    result = runwf(pstat, logstep=store(log))

    assert_suspended(result)

    assert log == [
        ("Start", Success({"__last_step_started_at": mock.ANY})),
        ("Step 1", Success({"steps": [1], "__last_step_started_at": mock.ANY})),
        (
            "Multistep",
            Suspend(
                {
                    "steps": [1, 2],
                    "__sub_step": "Input Name",
                    "__step_group": "Multistep",
                    "__last_step_started_at": mock.ANY,
                }
            ),
        ),
    ]


def test_step_group_with_inputform_resume():
    """Step group with suspended sub step should resume from the sub step."""

    @step("Validate name")
    def validate_name():
        return {"name_validated": True}

    group = step_group("Multistep", begin >> step2 >> user_action >> validate_name)

    class Form(FormPage):
        id: UUID

    @workflow(target=Target.CREATE, initial_input_form=const(Form))
    def test_wf():
        return init >> step1 >> group >> step3 >> done

    with WorkflowInstanceForTests(test_wf, "step_group_test_workflow"):
        init_state = {"id": uuid4()}

        result, process, step_log = run_workflow("step_group_test_workflow", init_state)

        assert_suspended(result)
        assert result.unwrap()["__sub_step"] == "Input Name"

        resume_result, step_log = resume_workflow(process, step_log, {"name": "Some name"})

        assert_complete(resume_result)

        assert [(t[0].name, t[1].status) for t in step_log] == [
            ("Start", StepStatus.SUCCESS),
            ("Step 1", StepStatus.SUCCESS),
            ("Multistep", StepStatus.SUSPEND),
            ("Multistep", StepStatus.SUCCESS),
            ("Step 3", StepStatus.SUCCESS),
            ("Done", StepStatus.COMPLETE),
        ]
        assert_state(resume_result, {"steps": [1, 2, 3], "name": "Some name", "name_validated": True})


def test_step_group_with_failure():
    side_effect_counter = []

    @step("Effectful step")
    def effect_step():
        side_effect_counter.append(1)
        return {}

    group = step_group("Multistep", begin >> effect_step >> step2 >> fail)

    @workflow(target=Target.CREATE, initial_input_form=const(FormPage))
    def test_wf():
        return init >> step1 >> group >> step3 >> done

    # A failed step will cause an unwanted rollback for testing purposes. Disable the rollback within the following scope
    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(test_wf, "step_group_test_workflow"):
            init_state = {}

            result, process, step_log = run_workflow("step_group_test_workflow", init_state)
            assert_failed(result)
            assert extract_error(result) == "Failure Message"
            assert 1 == len(side_effect_counter), "Side effect should be called once"

            step_log = [t for t in step_log if t[0] not in [effect_step, step2, fail]]

            # # Retry workflow
            resume_result, step_log = resume_workflow(process, step_log, {})
            assert_failed(resume_result)
            assert 2 == len(side_effect_counter), "Side effect in sub step has been called again"


def test_list_any_arg_type_error() -> None:

    @step("Add list data to state")
    def add_state():
        return {"list_any": ["string", 42]}

    @step("Improper list arg type")
    def test_list_any_arg_step(list_any: list[Any]):
        return {}

    @workflow(target=Target.CREATE, initial_input_form=const(FormPage))
    def test_wf():
        return init >> add_state >> test_list_any_arg_step >> done

    with mock.patch.object(db.session, "rollback"):
        with WorkflowInstanceForTests(test_wf, "test_list_any_arg_step"):
            init_state: dict = {}

            result, _, _ = run_workflow("test_list_any_arg_step", init_state)
            assert_failed(result)
            assert (
                extract_error(result)
                == "Step function argument 'list_any' cannot be serialized from database with type 'Any'"
            )


@pytest.mark.parametrize(
    ["given_steps", "num_remaining_steps", "expected_steps_to_evaluate"],
    [
        (begin >> step1 >> step2 >> step3, 0, [step1]),
        (begin >> step1 >> step2 >> step3, 1, [step1, step2]),
        (begin >> step1 >> step2 >> step3, 2, [step1, step2, step3]),
        (begin >> step1 >> step2 >> step3, 3, [step1, step2, step3]),
    ],
)
def test_get_steps_to_evaluate_for_rbac(given_steps, num_remaining_steps, expected_steps_to_evaluate):
    wf = workflow()(lambda: given_steps)

    log = wf.steps[num_remaining_steps:]
    pstat = ProcessStat(process_id=1, workflow=wf, state=Success({}), log=log, current_user="john.doe")

    actual_steps = get_steps_to_evaluate_for_rbac(pstat)
    assert actual_steps == expected_steps_to_evaluate


IMPORTANCE_STEP_FACTORIES = [
    pytest.param(lambda **kw: step("Imp step", **kw)(lambda: {}), id="step"),
    pytest.param(lambda **kw: retrystep("Imp retrystep", **kw)(lambda: {}), id="retrystep"),
    pytest.param(
        lambda **kw: inputstep("Imp inputstep", assignee=Assignee.SYSTEM, **kw)(lambda: FormPage), id="inputstep"
    ),
    pytest.param(lambda **kw: purestep("Imp purestep", **kw)(Success)[0], id="purestep"),
    pytest.param(lambda **kw: step_group("Imp group", begin >> step1, **kw), id="step_group"),
]


@pytest.mark.parametrize("importance", list(StepImportance))
@pytest.mark.parametrize("factory", IMPORTANCE_STEP_FACTORIES)
def test_step_importance_is_set_explicitly(factory, importance):
    assert factory(importance=importance).importance == importance


@pytest.mark.parametrize("importance", list(StepImportance))
@pytest.mark.parametrize(
    "wrap",
    [
        pytest.param(
            conditional(lambda _: True),
            id="conditional",
        ),
        pytest.param(
            steplens(lambda s: s, lambda _: lambda result: result),
            id="steplens",
        ),
    ],
)
def test_step_wrappers_preserve_importance(wrap, importance):
    original = step("Wrapped", importance=importance)(lambda: {})
    wrapped = wrap(original)

    if isinstance(wrapped, (list, tuple)):
        wrapped = wrapped[0]

    assert wrapped.importance == importance


@pytest.mark.parametrize("importance", [StepImportance.LOW, StepImportance.HIGH])
def test_step_group_marks_every_sub_step_with_group_importance(importance):
    @step("Sub step A")
    def sub_a():
        return {}

    @step("Sub step B")
    def sub_b():
        return {}

    group = step_group("Group", begin >> sub_a >> sub_b, importance=importance)
    wf = workflow()(lambda: init >> group >> done)

    logged = []

    def store(_, __, process):
        state = process.unwrap()
        if "__sub_step" in state:
            logged.append((state["__sub_step"], state.get("__step_importance_override")))
        return process

    result = runwf(create_new_process_stat(wf, {}), store)

    assert_complete(result)

    recorded_steps = {name for name, _ in logged}
    assert {"Sub step A", "Sub step B"} <= recorded_steps
    assert all(override == importance for _, override in logged)
