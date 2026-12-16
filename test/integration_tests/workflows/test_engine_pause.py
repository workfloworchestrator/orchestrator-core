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

"""Pausing the workflow engine while a workflow runs, with the steps logged to the database as in production."""

from functools import partial
from unittest import mock

import pytest
from sqlalchemy import select

from orchestrator.core.config.assignee import Assignee
from orchestrator.core.db import ProcessStepTable, ProcessTable, db
from orchestrator.core.services.executors.types import ExecutorFunction
from orchestrator.core.services.processes import (
    SYSTEM_USER,
    create_process,
    load_process,
    marshall_processes,
    safe_logstep,
)
from orchestrator.core.services.settings import get_engine_settings_table
from orchestrator.core.testing import WorkflowInstanceForTests
from orchestrator.core.workflow import (
    ENGINE_PAUSED_KEY,
    ProcessStatus,
    StepList,
    begin,
    conditional,
    done,
    focussteps,
    init,
    inputstep,
    is_paused,
    runwf,
    step,
    step_group,
    workflow,
)
from pydantic_forms.core import FormPage
from test.helpers import contains_key, get_main_log


@step("Step A")
def step_a() -> dict:
    return {"a": True}


@step("Step B")
def step_b() -> dict:
    return {"b": True}


@step("Pause engine")
def pause_engine() -> dict:
    """Set the engine's global lock, as an operator would, while the workflow is running."""
    get_engine_settings_table().global_lock = True
    return {}


@workflow()
def paused_between_steps() -> StepList:
    return init >> step_a >> pause_engine >> step_b >> done


@workflow()
def paused_inside_a_step_group() -> StepList:
    return init >> step_group("Group", begin >> step_a >> pause_engine >> step_b) >> done


@workflow()
def paused_inside_a_focused_step_group() -> StepList:
    # A lens zooms in on one key, so a leaked marker would be nested in the row's state, under that key.
    focused_group = focussteps("sub")(step_group("Group", begin >> step_a >> pause_engine >> step_b))
    return init >> focused_group[0] >> done


@pytest.mark.parametrize(
    "wf, expected_rows, expected_last_step",
    [
        pytest.param(paused_between_steps, ["Start", "Step A", "Pause engine"], "Pause engine", id="between-steps"),
        # The sub-steps of a group log into the group's single row, which is where a leaked pause marker would end up.
        # The process names the sub-step that ran last, as it does while the group runs.
        pytest.param(paused_inside_a_step_group, ["Start", "Group"], "Pause engine", id="inside-a-step-group"),
        pytest.param(
            paused_inside_a_focused_step_group, ["Start", "Group"], "Pause engine", id="inside-a-focused-step-group"
        ),
    ],
)
def test_paused_workflow_stops_at_the_pause_and_leaves_no_marker_in_the_step_rows(
    wf, expected_rows, expected_last_step
):
    """A step behind the lock does not run, the process stays running, and no step row holds the pause marker."""
    with WorkflowInstanceForTests(wf, wf.name):
        pstat = create_process(wf.name, [{}])

        result = runwf(pstat, partial(safe_logstep))

        assert result.issuccess()
        assert not is_paused(result), "runwf handed the pause marker on to its caller"
        assert not contains_key(result.unwrap(), "b"), "Step B ran although the engine was paused"

        db.session.expire_all()
        rows = db.session.scalars(
            select(ProcessStepTable)
            .where(ProcessStepTable.process_id == pstat.process_id)
            .order_by(ProcessStepTable.started_at)
        ).all()
        assert [row.name for row in rows] == expected_rows
        assert not any(contains_key(row.state, ENGINE_PAUSED_KEY) for row in rows), [row.state for row in rows]

        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.RUNNING
        assert process.last_step == expected_last_step


def _group_workflow(lock_in: str, executed: list[str]):
    """Return a workflow with a step group ``g1 >> g2 >> g3`` in which the step ``lock_in`` pauses the engine."""

    def sub_step(name: str):
        @step(name)
        def run() -> dict:
            executed.append(name)
            if name == lock_in:
                get_engine_settings_table().global_lock = True
            return {name: True}

        return run

    @workflow()
    def pausing_group_workflow() -> StepList:
        group = step_group("Group", begin >> sub_step("g1") >> sub_step("g2") >> sub_step("g3"))
        return init >> group >> done

    return pausing_group_workflow


@pytest.mark.parametrize(
    ("lock_in", "executed_when_paused", "executed_after_unpause"),
    [
        pytest.param("g1", ["g1"], ["g1", "g2", "g3"], id="paused-after-the-first-sub-step"),
        pytest.param("g3", ["g1", "g2", "g3"], ["g1", "g2", "g3"], id="paused-after-the-last-sub-step"),
    ],
)
def test_step_group_stops_at_its_next_sub_step_and_continues_there_after_the_unpause(
    lock_in, executed_when_paused, executed_after_unpause
):
    """A pause stops the group at its next sub-step, leaves the process running, and an unpause runs the rest once."""
    executed: list[str] = []
    wf = _group_workflow(lock_in, executed)
    with WorkflowInstanceForTests(wf, wf.name):
        pstat = create_process(wf.name, [{}])

        # when the engine is paused during the group
        paused = runwf(pstat, partial(safe_logstep))

        # then the group stopped, and its row tells where it continues
        assert paused.issuccess()
        assert executed == executed_when_paused
        db.session.expire_all()
        rows = get_main_log(pstat.process_id)
        assert [row.name for row in rows] == ["Start", "Group"]
        assert rows[-1].state["__step_group"] == "Group"
        assert rows[-1].state["__sub_step"] == lock_in
        process = db.session.get_one(ProcessTable, pstat.process_id)
        assert process.last_status == ProcessStatus.RUNNING

        # and the paused group is not a cleared step: the process is recovered at the group, with the state of its row
        recovered = load_process(process)
        assert [step_.name for step_ in recovered.log] == ["Group", "Done"]
        assert recovered.state.unwrap()["__sub_step"] == lock_in
        assert recovered.current_user == SYSTEM_USER

        # when the engine is unpaused: the resume of a running process, without user input
        resume = mock.Mock()
        with mock.patch(
            "orchestrator.core.services.processes.get_execution_context", return_value={ExecutorFunction.RESUME: resume}
        ):
            marshall_processes(get_engine_settings_table(), new_global_lock=False)
        resume.assert_called_once()
        resumed = runwf(load_process(db.session.get_one(ProcessTable, pstat.process_id)), partial(safe_logstep))

        # then every sub-step ran exactly once and the workflow completed
        assert resumed.iscomplete()
        assert executed == executed_after_unpause
        db.session.expire_all()
        rows = get_main_log(pstat.process_id)
        assert [(row.name, row.status) for row in rows] == [
            ("Start", "success"),
            ("Group", "success"),
            ("Done", "complete"),
        ]
        assert not {"__step_group", "__sub_step"} & rows[1].state.keys()
        assert all(rows[1].state[name] for name in ("g1", "g2", "g3"))
        assert db.session.get_one(ProcessTable, pstat.process_id).last_status == ProcessStatus.COMPLETED


def _conditional_group_workflow(executed: list[str], skipped_at_entry: bool):
    """Return a workflow whose step group runs only while ``g1`` has not run, and whose ``g1`` pauses the engine."""

    def sub_step(name: str):
        @step(name)
        def run() -> dict:
            executed.append(name)
            if name == "g1":
                get_engine_settings_table().global_lock = True
            return {name: True}

        return run

    @workflow()
    def conditional_group_workflow() -> StepList:
        group = step_group("Group", begin >> sub_step("g1") >> sub_step("g2"))
        return init >> conditional(lambda s: not s.get("g1") and not skipped_at_entry)(group) >> done

    return conditional_group_workflow


@pytest.mark.parametrize(
    "skipped_at_entry",
    [
        pytest.param(False, id="entered-continues-after-the-pause"),
        pytest.param(True, id="false-at-first-entry-is-skipped"),
    ],
)
def test_conditional_step_group_continues_after_a_pause_that_flipped_its_predicate(skipped_at_entry):
    """The predicate decides the entry of a group once: a group that a pause stopped still runs its other sub-steps."""
    executed: list[str] = []
    wf = _conditional_group_workflow(executed, skipped_at_entry)
    with WorkflowInstanceForTests(wf, wf.name):
        pstat = create_process(wf.name, [{}])

        first_run = runwf(pstat, partial(safe_logstep))
        # a group that is skipped at its first entry completes the workflow, one that entered is stopped by its pause
        assert first_run.iscomplete() == skipped_at_entry

        if first_run.iscomplete():
            assert executed == []
            return
        assert executed == ["g1"]
        with mock.patch(
            "orchestrator.core.services.processes.get_execution_context",
            return_value={ExecutorFunction.RESUME: mock.Mock()},
        ):
            marshall_processes(get_engine_settings_table(), new_global_lock=False)
        db.session.expire_all()
        resumed = runwf(load_process(db.session.get_one(ProcessTable, pstat.process_id)), partial(safe_logstep))

        assert resumed.iscomplete()
        assert executed == ["g1", "g2"]


@inputstep("Required input", assignee=Assignee.SYSTEM)
def required_input() -> type[FormPage]:
    class Form(FormPage):
        name: str

    return Form


def test_unpause_of_a_step_group_does_not_ask_for_the_form_of_a_later_sub_step() -> None:
    """The group exposes the form of its input step, but a pause during the sub-step before it has no form to answer.

    The unpause resumes the group without user input. The workflow runs to the input step and suspends there, as it
    would without the pause.
    """
    executed: list[str] = []

    @step("Pauses")
    def pauses() -> dict:
        executed.append("Pauses")
        get_engine_settings_table().global_lock = True
        return {}

    @step("After the input")
    def after_the_input() -> dict:
        executed.append("After the input")
        return {}

    @workflow()
    def group_with_input_workflow() -> StepList:
        return init >> step_group("Group", begin >> pauses >> required_input >> after_the_input) >> done

    with WorkflowInstanceForTests(group_with_input_workflow, group_with_input_workflow.name):
        pstat = create_process(group_with_input_workflow.name, [{}])
        runwf(pstat, partial(safe_logstep))
        assert pstat.workflow.steps[1].form is not None, "the group exposes the form of its input step"

        # when the engine is unpaused
        resume = mock.Mock()
        with mock.patch(
            "orchestrator.core.services.processes.get_execution_context", return_value={ExecutorFunction.RESUME: resume}
        ):
            marshall_processes(get_engine_settings_table(), new_global_lock=False)

        # then the resume was handed to the executor, and the process runs on to the input step
        resume.assert_called_once()
        assert not get_engine_settings_table().global_lock
        resumed = runwf(load_process(db.session.get_one(ProcessTable, pstat.process_id)), partial(safe_logstep))
        assert resumed.issuspend()
        assert executed == ["Pauses"]
        db.session.expire_all()
        rows = get_main_log(pstat.process_id)
        assert [(row.name, row.status) for row in rows] == [("Start", "success"), ("Group", "suspend")]


def test_step_group_ignores_the_marker_of_an_earlier_group_that_a_cleared_step_carried_forward() -> None:
    """A step keeps the marker of an old group in the state, then a later group runs all its sub-steps."""
    executed: list[str] = []

    @step("Carries the marker")
    def carries_the_marker() -> dict:
        return {"__step_group": "Old group", "__sub_step": "Old group - g1"}

    def sub_step(name: str):
        @step(name)
        def run() -> dict:
            executed.append(name)
            return {name: True}

        return run

    @workflow()
    def stale_marker_workflow() -> StepList:
        old_group = step_group("Old group", begin >> sub_step("Old group - g1"))
        later_group = step_group("Later group", begin >> sub_step("l1") >> sub_step("l2"))
        return init >> old_group >> carries_the_marker >> later_group >> done

    with WorkflowInstanceForTests(stale_marker_workflow, stale_marker_workflow.name):
        pstat = create_process(stale_marker_workflow.name, [{}])

        result = runwf(pstat, partial(safe_logstep))

        assert result.iscomplete()
        assert executed == ["Old group - g1", "l1", "l2"]
        db.session.expire_all()
        assert [(row.name, row.status) for row in get_main_log(pstat.process_id)] == [
            ("Start", "success"),
            ("Old group", "success"),
            ("Carries the marker", "success"),
            ("Later group", "success"),
            ("Done", "complete"),
        ]
