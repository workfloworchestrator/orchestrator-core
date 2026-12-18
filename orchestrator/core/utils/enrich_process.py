# Copyright 2019-2026 SURF, ESnet, GÉANT.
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
from datetime import datetime
from functools import partial
from uuid import UUID

from more_itertools import first
from sqlalchemy import func, select

from orchestrator.core.db import ProcessStepTable, ProcessTable, SubscriptionTable, db
from orchestrator.core.db.models import ProcessStepRelationTable
from orchestrator.core.utils.callback_secrets import collect_callback_tokens, redact_callback_secrets
from orchestrator.core.utils.get_updated_properties import get_dict_updates
from orchestrator.core.workflow import ProcessStat, Step, StepStatus
from pydantic_forms.core import generate_form


def format_subscription(subscription: SubscriptionTable) -> dict:
    prod = subscription.product

    return {
        "subscription_id": subscription.subscription_id,
        "customer_id": subscription.customer_id,
        "product_id": prod.product_id,
        "description": subscription.description,
        "insync": subscription.insync,
        "status": subscription.status,
        "note": subscription.note,
        "start_date": subscription.start_date if subscription.start_date else None,
        "end_date": subscription.end_date if subscription.end_date else None,
        "version": subscription.version,
        "product": {
            "product_id": prod.product_id,
            "description": prod.description,
            "name": prod.name,
            "tag": prod.tag,
            "status": prod.status,
            "product_type": prod.product_type,
        },
    }


step_finish_statuses = [StepStatus.SUCCESS, StepStatus.SKIPPED, StepStatus.COMPLETE]


def find_previous_step(steps: list[ProcessStepTable], index: int) -> ProcessStepTable | None:
    return first([step for step in reversed(steps[:index]) if step.status in step_finish_statuses], None)


def enrich_step_details(
    step: ProcessStepTable,
    previous_step: ProcessStepTable | None,
    callback_tokens: frozenset[str] = frozenset(),
    include_child_steps: bool = True,
    latest_child_completed_at: datetime | None = None,
) -> dict:
    """Serialize a process step, with callback secrets redacted from its state and state delta.

    The delta is computed from the redacted states, so the token can never surface through it.

    A fork row keeps its creation time as its completion time, because the order of the main log depends on it. A fork
    step therefore reports the latest completion time of its branch steps, see :func:`latest_child_completion_times`.

    Args:
        step: The process step, with its branch steps loaded when they are included.
        previous_step: The last finished step before it; the delta is the full state when it is not given.
        callback_tokens: The callback tokens of the whole process, which are also redacted from the branch steps.
        include_child_steps: Whether to include the branch steps of a fork step.
        latest_child_completed_at: The latest completion time of the branch steps of a fork step, if it has any.
    """
    state = redact_callback_secrets(step.state, callback_tokens)
    state_delta = (
        get_dict_updates(redact_callback_secrets(previous_step.state, callback_tokens), state)
        if previous_step
        else state
    )

    result = {
        "name": step.name,
        "executed": step.completed_at.timestamp(),
        "started": step.started_at.timestamp(),
        "completed": step.completed_at.timestamp(),
        "importance": step.importance,
        "status": step.status,
        "state": state,
        "created_by": step.created_by,
        "step_id": step.step_id,
        "stepid": step.step_id,
        "state_delta": state_delta,
        "branch_count": step.branch_count,
        "branch_kind": step.branch_kind,
        "branches_completed": step.branches_completed,
    }
    if latest_child_completed_at is not None:
        result["completed"] = result["executed"] = max(result["completed"], latest_child_completed_at.timestamp())
    if include_child_steps and step.branch_kind is not None:
        result["child_steps"] = [
            enrich_step_details(child, None, callback_tokens, include_child_steps) for child in step.child_steps
        ]
    return result


def latest_child_completion_times(fork_ids: list[UUID]) -> dict[UUID, datetime]:
    """Return the latest completion time of the branch steps of each fork step, in one query.

    Args:
        fork_ids: The step ids of the fork steps. No query runs when there are none.
    """
    if not fork_ids:
        return {}
    rows = db.session.execute(
        select(ProcessStepRelationTable.parent_step_id, func.max(ProcessStepTable.completed_at))
        .join(ProcessStepTable, ProcessStepTable.step_id == ProcessStepRelationTable.child_step_id)
        .where(ProcessStepRelationTable.parent_step_id.in_(fork_ids))
        .group_by(ProcessStepRelationTable.parent_step_id)
    )
    return dict(rows.tuples().all())


def enrich_process_details(process: ProcessTable, p_stat: ProcessStat, include_child_steps: bool = True) -> dict:
    raw_current_state = p_stat.state.unwrap() if p_stat.state else None
    steps: list[ProcessStepTable] = process.steps
    # The persisted state keeps the callback token (the callback endpoints check it); only the returned copy is redacted.
    callback_tokens = collect_callback_tokens([raw_current_state, *(step.state for step in steps)])
    current_state = (
        redact_callback_secrets(raw_current_state, callback_tokens) if raw_current_state is not None else None
    )
    enrich = partial(enrich_step_details, callback_tokens=callback_tokens, include_child_steps=include_child_steps)
    # The child steps are not always loaded, and they cannot be loaded lazily, so a query gives their completion times.
    child_completions = latest_child_completion_times([step.step_id for step in steps if step.branch_kind is not None])
    dict_steps = [
        enrich(step, find_previous_step(steps, index), latest_child_completed_at=child_completions.get(step.step_id))
        for index, step in enumerate(steps)
    ]

    def step_fn(step: Step) -> dict:
        return {"name": step.name, "status": "pending", "importance": step.importance}

    dict_steps += list(map(step_fn, p_stat.log)) if p_stat.log else []
    form = p_stat.log[0].form if p_stat.log else None
    generated_form = generate_form(form, current_state, []) if form and current_state else None

    return {
        "steps": dict_steps,
        "form": generated_form,
        "current_state": current_state,
    }


def enrich_process(process: ProcessTable, p_stat: ProcessStat | None = None, include_child_steps: bool = True) -> dict:
    """Enrich a process with its subscriptions and, when `p_stat` is given, its steps, form and state.

    Args:
        process: The process to enrich.
        p_stat: The process state; steps, form and current state are only included when given.
        include_child_steps: Whether to include the branch steps of parallel fork steps, which require explicit loading.
    """
    # process.subscriptions is a non JSON serializable AssociationProxy
    # So we need to build a list of Subscriptions here.
    subscriptions = [format_subscription(sub) for sub in process.subscriptions]

    details = enrich_process_details(process, p_stat, include_child_steps=include_child_steps) if p_stat else {}

    return {
        "process_id": process.process_id,
        "product_id": subscriptions[0]["product"]["product_id"] if subscriptions else None,
        "customer_id": subscriptions[0]["customer_id"] if subscriptions else None,
        "assignee": process.assignee,
        "last_status": process.last_status,
        "last_step": process.last_step,
        "is_task": process.is_task,
        "workflow_id": process.workflow_id,
        "workflow_name": process.workflow.name,
        "workflow_target": process.workflow.target,
        "failed_reason": process.failed_reason,
        "created_by": process.created_by,
        "started_at": process.started_at,
        "traceback": process.traceback,
        "last_modified_at": process.last_modified_at,
        "note": process.note,
        "product": subscriptions[0]["product"] if subscriptions else None,
        "subscriptions": subscriptions,
        "steps": None,
        "form": None,
        "current_state": None,
    } | details
