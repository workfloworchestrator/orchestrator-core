---
# tutorial | how-to | reference | explanation | mixed
diataxis: mixed
reviewed: false
---

# What is a workflow and how does it work?
<!-- diataxis: mixed -->

The workflow engine is the core of the software, it has been created to execute a number of functions.

- Safely and reliable manipulate customer `Subscriptions` from one state to the next and maintain auditability.
- Create an API through which programmatically `Subscriptions` can be manipulated.
- Execute step functions in order and allow the retry of previously failed process-steps in an idempotent way.
- Atomically execute workflow functions.

## Best Practices
<!-- diataxis: -->

The orchestrator will always attempt to be as robust as possible when executing workflow steps.
However, it is always up to the developer to implement the best practices as well as they can.

### Safeguards in the orchestrator;
<!-- diataxis: reference -->

- **Atomic Step Execution**: Each step is treated as an atomic unit.
  If a step fails, no partial changes are committed to the database.
  Because of this, calling .commit() on the ORM within a step function is not allowed.
- **`insync` Subscription Requirement**: By default, workflows can only run on subscriptions that are marked as `insync`, unless explicitly configured otherwise.
  This prevents multiple workflows from manipulating the same subscription concurrently.
  One of the first actions a workflow should perform is to mark the subscription as `out of sync` to avoid conflicts.
- **Step Retry Behaviour**: Failed steps can be retried indefinitely. Each retry starts from the state of the **last successfully completed** step.
  When no step has completed yet, for example because the first step failed, the retry starts from the initial state of the process.


### Coding gotchas
<!-- diataxis: -->

- The orchestrator is best suited to be used as a data manipulator, not as a data transporter.
  - Use the State log as a log of work, not a log of data.
  - If the data you enter in the state is corrupt or wrong, you might need a difficult database query to update the state to resolve the conflict.
- Always retrieve external data at the moment it's needed during a step, not earlier.
  This increases the robustness of the step.
- Each step function should perform a single, clearly defined unit of work.
  Theoretically you can execute the whole workflow in a single step, However this does not help with traceability and reliability.


## Workflows
<!-- diataxis: -->

> [explanation to create a workflow in code](../../getting-started/workflows.md)

Workflows are composed of one or more **steps**, each representing a discrete unit of work in the subscription management process.
Steps are executed sequentially by the workflow engine and are the fundamental building blocks of workflows.

There are two high-level kinds of workflows:

- workflows
    - Defined for specific products.
    - Perform operations like creating, modifying, or terminating subscriptions.
- tasks
    - Not tied to a specific product and may not involve a subscription at all.
    - Can be scheduled to run periodically or triggered manually.
    - Useful for actions like cleanup jobs or triggering validations across multiple subscriptions.
    - Examples can be found in `orchestrator.core.workflows.tasks`.

Workflows and tasks need to be registered in the database and initialized as a `LazyWorkflowInstance` to work, see [registering workflows] for more info.

### Subscription Workflow Types
<!-- diataxis: -->

Workflows are categorized based on the operations they perform on a subscription:

- Create ([create_workflow])
    - The "base" workflow that initializes a new subscription for the product.
    - Only one create workflow should exist per product.
- Modify ([modify_workflow])
    - Modify an existing subscription (e.g., updating parameters, migrating to another product).
    - Multiple modify workflows can exist, each handling a specific type of modification.
- Terminate ([terminate_workflow])
    - Terminates the subscription and removes its data and references from external systems.
    - External references should only be retained if they also hold historical records.
    - Only one terminate workflow should exist per product.
- Validate ([validate_workflow])
    - Verifies that external systems are consistent with the Orchestrator's subscription state.
    - Only one validate workflow should exist per product.
- Reconcile ([reconcile_workflow])
    - Ensures that the Orchestrator's subscription state is in sync with external systems.
    - Only one reconcile workflow should exist per product.



### Default Workflows
<!-- diataxis: -->

Registering a default workflow attaches a given workflow to all Products.
To ensure this, modify the `DEFAULT_PRODUCT_WORKFLOWS` environment variable and add the workflow the database with a migration.

By default, `DEFAULT_PRODUCT_WORKFLOWS` is set to `['modify_note']`.

More about registering workflows can be found [here][registering-workflows].

### Tasks
<!-- diataxis: -->

Tasks are workflows that aren't associated with any subscriptions, and can be run by the Orchestrator's scheduler.
Learn about tasks and scheduling [here][tasks-and-scheduling].

## Workflow Steps
<!-- diataxis: mixed -->

Workflows are composed of one or more **steps**, where each step is executed sequentially by the workflow engine and are the fundamental building blocks of workflows.

### Step Characteristics
<!-- diataxis: -->

- **Atomicity**: Each step is atomic, either it fully completes or has no effect. This ensures data consistency and reliable state transitions.
- **Idempotency**: Steps should be designed to be safely repeatable without causing unintended side effects.
- **Traceability**: By breaking workflows into fine-grained steps, the orchestrator maintains clear audit trails and simplifies error handling and retries.

### Types of Steps
<!-- diataxis: -->

The orchestrator supports several kinds of steps to cover different use cases:

- **`step`** [functional docs for step]
  Executes specific business logic or external API calls as part of the subscription process.

- **`retrystep`** [functional docs for retrystep]
  Similar to `step`, but designed for operations that may fail intermittently. These steps will automatically be retried periodically on failure.

- **`inputstep`** [functional docs for inputstep]
  Pauses the workflow to request and receive user input during execution.

- **`conditional`** [functional docs for conditional]
  Conditionally executes the step based on workflow state.
  If the condition evaluates to false, the step is skipped entirely.

- **`callback_step`** [functional docs for callback_step]
  Pauses workflow execution while waiting for a external event to complete.

For a practical example of how to define reusable workflow steps—and how to leverage single dispatch for type-specific logic—see:
👉 [Reusable step functions and single dispatch usage]


### Parallel Steps {: .beta }
<!-- diataxis: reference -->

The workflow engine supports two kinds of parallel execution, both implemented as a fork/join pattern: the engine forks the state into isolated copies for each branch, executes them concurrently, and joins the results back into a single state.

> **Beta.** Parallel steps are a beta feature: import them from `orchestrator.core.beta.parallel`. The API may change
> incompatibly in a minor release; each such change is listed in the changelog and the upgrade guide.

Parallel steps only run with the Celery executor (`EXECUTOR=celery`); see *Execution* below.

#### Static parallel — fixed branches {: .beta }
<!-- diataxis: reference -->

Use when the set of branches is known at definition time (e.g., always provision port A and port B together).

```python
from orchestrator.core.beta.parallel import parallel

@create_workflow(...)
def create_dual_port():
    par = parallel("Provision ports",
                   begin >> provision_port_a,
                   begin >> provision_port_b,
                   retry_auth_callback=my_callback)
    return init >> par >> link_ports >> done
```

Every parallel step has an explicit name, the first argument of `parallel()` and
`map_parallel()`.

#### Dynamic parallel — one branch per item {: .beta }
<!-- diataxis: reference -->

Use when the number of branches depends on a runtime list in the workflow state (e.g., provision one port per item in `state["ports"]`).

```python
from orchestrator.core.beta.parallel import map_parallel


@step("Fetch ports")
def fetch_ports():
  return {"ports": [{"port_id": "p1", "vlan": 100},
                    {"port_id": "p2", "vlan": 200}]}


@step("Provision port")
def provision_port(port_id, vlan):  # injected from each item
  result = call_provisioning_api(port_id, vlan)
  return {f"port_{port_id}_result": result}  # distinct key per item


@create_workflow(...)
def provision_n_ports():
  return (
          init
          >> fetch_ports
          >> map_parallel("Provision ports", "ports", provision_port)
          >> link_ports
          >> done
  )
```

Each item in the list becomes the seed state for one branch:

- **Dict items** are merged directly into the branch's initial state: `initial_state | {"port_id": "p1", "vlan": 100}`.
- **Scalar items** are injected as `{"item": <value>, "item_index": <int>}`.

Seed keys are injected into the branch's initial state as input-only context for that branch's steps.

#### Behavior (both kinds) {: .beta }
<!-- diataxis: reference -->

- **State isolation**: Each branch receives a deep copy of the input state. Mutations in one branch do not affect other branches.
- **Execution**: Parallel steps need the Celery executor (`EXECUTOR=celery`). Each branch is a separate Celery task; the parent workflow waits until every branch has finished, and the last branch to finish resumes the parent. All branches can finish before the parent has saved the parallel step. The parent then finds the group resolved when it saves, and continues with the next step in the same run, without a resume. How many branches run at the same time is set by the concurrency of the Celery workers. On any other executor a parallel step fails when it runs, with `ParallelStepsUnsupportedError`.
- **One worker per branch**: A worker takes a PostgreSQL session-level advisory lock on its branch before it runs a step, and holds it until the branch has ended or paused. A branch task that is delivered while another worker holds that lock runs nothing. The lock is released when its connection ends, so a redelivery continues the branch of a worker that died. A worker whose lock connection ended stops before its next step, or before the next sub-step of a step group, and sends the branch task again so that the branch continues under a new lock. A step that was running at that moment can run a second time in a worker that took over, so a step that must never run twice still has to be safe to repeat. A branch that an unpause sent while the worker that paused it still held the lock is sent again by that worker. The lock is held on a database connection of its own, see [Connection pool](../../reference-docs/database.md#connection-pool).
- **Process status**: A process whose parallel branches are still running has the status `AWAITING_BRANCHES` (`awaiting_branches` in the REST API). The parent sets it when it has saved the parallel step, and the process is `running` until then. Nothing resumes a process in either status: the resume endpoint, bulk resume, resume-all and the scheduled `task_resume_workflows` leave it alone, and unpausing the engine skips a `running` process whose parallel step is still waiting for its branches. It continues when its branches have finished. To stop it, abort the process; an abort that comes before the parent has saved the parallel step stays in force.
- **Per-branch DB logging**: Each branch writes its own `ProcessStepTable` rows, linked to the parent fork step via `ProcessStepRelationTable`. This gives fine-grained visibility into branch execution and enables the UI to render parallel branches as a tree.
- **No state merging**: Branch results are **not** merged back into the main workflow state. Each branch's final state is persisted in its own `ProcessStepTable` row, linked to the fork step via `ProcessStepRelationTable`. The main workflow continues with its pre-fork state. Branch results are accessible via the DB (and visible in the UI) but do not pollute the parent state.
- **Error propagation**: If any branch fails, the entire parallel group fails. All branches run to completion before the group is resolved. A branch ends in one of two ways. It is done when its latest row is its Done row, which it writes after its last step; a skipped step (for example by `conditional`) lets the branch continue, so a skipped last step still ends the branch as done. A step that returns `Complete` ends the branch as done too, without running the steps after it. It is failed when its latest row is a step row with any other status: a step that returns `Failed`, `Waiting`, `Suspend`, `AwaitingCallback` or `Abort` ends the branch as failed. A step row that cannot be written is written once more as a failed row. If that fails as well, the branch stays unfinished at its last written row and does not join: the group does not resolve until a redelivery of the branch task continues the branch. A failed group fails the process; the process is then not resumed. After a failed group, a retry starts at the parallel step and runs only the branches that are not done.
- **Known limitations** (tracked in [#1780](https://github.com/workfloworchestrator/orchestrator-core/issues/1780)): do not put a parallel step inside another parallel step or inside a `step_group`. The workflow then does not continue correctly after the group: the next step can be skipped, branch state can end up in the main state, or the process can complete although a branch failed.
- **No user interaction in branches**: Parallel branches must not contain `inputstep` or `callback_step` steps. This is validated at workflow definition time.
- **Logging**: The parallel group creates a fork step in the process log, named after the parallel step's name. That name is required and must be unique within the workflow; it is the step's only identifier at runtime. Branch sub-steps appear as child rows linked via `ProcessStepRelationTable`.
- **Three or more branches**: Pass more branches to `parallel(name, a, b, c)`, or add more entries to the dict's list.
- **Empty list** (`map_parallel`): An empty `items_key` list returns `Success` with the unchanged state — no branch tasks are dispatched.

#### Database schema
<!-- diataxis: reference -->

Parallel execution introduces:

- **`ProcessStepRelationTable`**: A join table linking parent (fork) steps to child (branch) steps with `parent_step_id`, `child_step_id`, `order_id`, and `branch_index` columns. The unique constraint `uq_process_step_relations_branch_position` on `(parent_step_id, branch_index, order_id)` allows one row per position of a branch.
- **Fork step columns on `ProcessStepTable`**: `branch_count` (total branch count), `branch_kind` (`parallel` for `parallel()`, `map_parallel` for `map_parallel()`, NULL for ordinary steps) and `branches_completed` (branches finished so far, used for atomic last-finisher detection with Celery). A check constraint requires `branch_kind` and `branch_count` to be set together. In the API, `branch_kind` is the `BranchKind` enum, which serializes to those same strings.

#### Celery configuration
<!-- diataxis: -->

When using Celery execution, parallel branches are routed to configurable queues:

- `PARALLEL_BRANCH_QUEUE`: Queue for parallel branch tasks (default: same as regular task queue).
- `PARALLEL_BRANCH_WORKFLOW_QUEUE`: Queue for parallel branch workflow tasks (default: same as regular workflow queue).


### Execution parameters
<!-- diataxis: -->

You can fine-tune workflow execution behaviour using a set of configuration parameters.
The recommended location to define or override these is in `workflows/__init__.py`.
Below are examples of key configuration options:

1. `WF_USABLE_MAP`: Define usable subscription lifecycles for workflows.

By default, the associated workflow can only be run on a subscription with a lifecycle state set to `ACTIVE`.
This behaviour can be changed in the `WF_USABLE_MAP` data structure:

> note: Terminate workflows are by default, allowed to run on subscriptions in any lifecycle state unless explicitly restricted in this map.

=== "`orchestrator-core` ≥ 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_USABLE_MAP

    WF_USABLE_MAP.update(
        {
            "validate_node_enrollment": ["active", "provisioning"],
            "provision_node_enrollment": ["active", "provisioning"],
            "modify_node_enrollment": ["provisioning"],
        }
    )
    ```

=== "`orchestrator-core` < 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_USABLE_MAP

    WF_USABLE_MAP.update(
        {
            "validate_node_enrollment": ["active", "provisioning"],
            "provision_node_enrollment": ["active", "provisioning"],
            "modify_node_enrollment": ["provisioning"],
        }
    )
    ```

Now validate and provision can be run on subscriptions in either `ACTIVE` or `PROVISIONING` states and modify can *only* be run on subscriptions in the `PROVISIONING` state.

2. `WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS`: Block modify workflows on subscriptions with non-terminated `in_use_by` subscriptions

By default, only terminate workflows are prohibited from running on subscriptions with non-terminated `in_use_by` subscriptions.
This behaviour can be changed in the `WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS` data structure:

=== "`orchestrator-core` ≥ 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS

    WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS.update(
        {
            "modify_node_enrollment": True
        }
    )
    ```

=== "`orchestrator-core` < 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS

    WF_BLOCKED_BY_IN_USE_BY_SUBSCRIPTIONS.update(
        {
            "modify_node_enrollment": True
        }
    )
    ```

With this configuration, both terminate and modify will not run on subscriptions with non-terminated `in_use_by` subscriptions.

3. `WF_USABLE_WHILE_OUT_OF_SYNC`: Allow specific workflows on out of sync subscriptions

By default, only system workflows (tasks) and reconcile workflows (TARGET RECONCILE) are allowed to run on subscriptions that are not in sync.
This behaviour can be changed with the `WF_USABLE_WHILE_OUT_OF_SYNC` data structure:

=== "`orchestrator-core` ≥ 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_USABLE_WHILE_OUT_OF_SYNC

    WF_USABLE_WHILE_OUT_OF_SYNC.extend(
        [
            "modify_description"
        ]
    )
    ```

=== "`orchestrator-core` < 5.0"

    ```python
    from orchestrator.core.services.subscriptions import WF_USABLE_WHILE_OUT_OF_SYNC

    WF_USABLE_WHILE_OUT_OF_SYNC.extend(
        [
            "modify_description"
        ]
    )
    ```

Now this particular modify workflow can be run on subscriptions that are not in sync.

!!! danger
    It is potentially dangerous to run workflows on subscriptions that are not in sync. Only use this for small and
    specific use cases, such as editing a description that is only used within orchestrator.

[registering workflows]: ../../getting-started/workflows.md#register-workflows
[create_workflow]: ../../reference-docs/workflows/workflows.md#orchestrator.core.workflows.utils.create_workflow
[modify_workflow]: ../../reference-docs/workflows/workflows.md#orchestrator.core.workflows.utils.modify_workflow
[terminate_workflow]: ../../reference-docs/workflows/workflows.md#orchestrator.core.workflows.utils.terminate_workflow
[validate_workflow]: ../../reference-docs/workflows/workflows.md#orchestrator.core.workflows.utils.validate_workflow
[reconcile_workflow]: ../../reference-docs/workflows/workflows.md#orchestrator.core.workflows.utils.reconcile_workflow
[functional docs for step]: ../../reference-docs/workflows/workflow-steps.md#orchestrator.core.workflow.step
[functional docs for retrystep]: ../../reference-docs/workflows/workflow-steps.md#orchestrator.core.workflow.retrystep
[functional docs for inputstep]: ../../reference-docs/workflows/workflow-steps.md#orchestrator.core.workflow.inputstep
[functional docs for conditional]: ../../reference-docs/workflows/conditional-steps.md
[functional docs for callback_step]: ../../reference-docs/workflows/callbacks.md
[Reusable step functions and single dispatch usage]: ../../reference-docs/workflows/workflow-steps.md#reusable-workflow-steps
[registering-workflows]: ../../getting-started/workflows.md#register-workflows
[tasks-and-scheduling]: ../../guides/tasks.md
