---
# tutorial | how-to | reference | explanation | mixed
diataxis: mixed
reviewed: false
---

# Process status machine
<!-- diataxis: mixed -->

## Why a state machine
<!-- diataxis: explanation -->

The status of a process (`ProcessStatus`, stored in `processes.last_status`) used to change in several places: the
fold in `Process.overall_status`, the resume and abort guards in the API, and the executors. The transitions between
statuses are now defined once, in `ProcessStatusMachine` (`orchestrator/core/workflows/status_machine.py`), built on
[python-statemachine](https://python-statemachine.readthedocs.io/).

The machine is a lookup table, not a store of state. It is created from the stored `last_status` each time and the
database column stays the single source of truth. `StepStatus` and `ProcessStatus` are unchanged, and so are their
values, so the REST and GraphQL schemas and the database are unaffected.

Step results are accepted from every status, exactly like `Process.overall_status`, which never looked at the previous
status. Only the user and engine actions are restricted. Tightening the step results is possible later; it would be a
behaviour change.

The failure statuses are grouped in the compound state `failure`, because `API_UNAVAILABLE` and `INCONSISTENT_DATA` are
subtypes of `FAILED`: every event that applies to `FAILED` applies to them too.

## Events
<!-- diataxis: reference -->

| Event | Result | Allowed from |
|---|---|---|
| `step_success`, `step_skipped` | `RUNNING` | every status |
| `step_suspend` | `SUSPENDED` | every status |
| `step_waiting` | `WAITING` | every status |
| `step_awaiting_callback` | `AWAITING_CALLBACK` | every status |
| `await_branches` | `AWAITING_BRANCHES` | every status |
| `step_abort` | `ABORTED` | every status |
| `step_complete` | `COMPLETED` | every status |
| `step_failed` | `INCONSISTENT_DATA`, `API_UNAVAILABLE` or `FAILED` | every status |
| `resume_workflow` | `RESUMED` | `SUSPENDED`, `RESUMED` |
| `retry_workflow` | `RESUMED` | `WAITING`, the failure statuses, `RESUMED` |
| `resume` | `RESUMED` | `SUSPENDED`, `WAITING`, `AWAITING_CALLBACK`, the failure statuses, `RESUMED` |
| `bulk_resume` | `RESUMED` | `WAITING`, the failure statuses |
| `restart` | `RESUMED` | `RUNNING` |
| `cancel` | `ABORTED` | every status except `COMPLETED` and `ABORTED` |

The result of `step_failed` depends on the `error_class` of the failed step, which is passed to the guards:

| `error_class` | Result |
|---|---|
| `InconsistentDataError` | `INCONSISTENT_DATA` |
| `MaxRetryError`, `ApiException` | `API_UNAVAILABLE` |
| anything else, or none | `FAILED` |

`_default_process_func` only refines the status of a failed *task*; a failed workflow is always `FAILED`.

`resume_workflow` and `retry_workflow` name the authorization callback that guards the action, see `resume_denial`.
`bulk_resume` is `retry_workflow` without `RESUMED`: resuming many processes at once skips a process that is already
resumed. `resume` is the broader set that the executors accept, it includes `AWAITING_CALLBACK`, which the API refuses.

## Diagram
<!-- diataxis: reference -->

Step results are left out; they lead to the matching status from every status.

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> RUNNING
    RUNNING --> SUSPENDED: step_suspend
    RUNNING --> WAITING: step_waiting
    RUNNING --> AWAITING_CALLBACK: step_awaiting_callback
    RUNNING --> AWAITING_BRANCHES: await_branches
    RUNNING --> failure: step_failed
    RUNNING --> COMPLETED: step_complete
    RUNNING --> ABORTED: step_abort
    RUNNING --> RESUMED: restart
    SUSPENDED --> RESUMED: resume_workflow
    WAITING --> RESUMED: retry_workflow
    failure --> RESUMED: retry_workflow
    AWAITING_CALLBACK --> RESUMED: resume
    RESUMED --> RUNNING
    state failure {
        [*] --> FAILED
        FAILED
        API_UNAVAILABLE
        INCONSISTENT_DATA
    }
    note right of ABORTED: cancel leads here from every status except COMPLETED
```

The complete diagram, with every transition, is generated from the code:

```python
from statemachine.contrib.diagram import MermaidGraphMachine

from orchestrator.core.workflows.status_machine import ProcessStatusMachine

print(MermaidGraphMachine(ProcessStatusMachine)())
```
