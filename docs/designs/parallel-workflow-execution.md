# Design: Parallel Step Execution in the Workflow Engine

## 1. Problem Statement

All workflow steps currently execute sequentially via `_exec_steps()` which iterates a flat `StepList`. There is no way to express that certain steps are independent and could execute concurrently. This limits throughput for workflows that perform multiple independent external calls (e.g., provisioning two ports simultaneously).

Two patterns are needed:

1. **Static parallel** — a fixed set of independent steplists known at definition time (e.g., always provision port A and port B together, or always trigger subworkflows X and Y).
2. **Dynamic parallel** — a variable number of steplists driven by a runtime iterable (e.g., trigger a subworkflow once per item in `state["ports"]`).

## 2. Goals

- Enable parallel execution of independent steplists within a workflow
- Extend the workflow DSL with fork/join semantics for both static and dynamic branching
- Store branch steps individually in the database with parent-child relationships via an association proxy
- Run every branch as a Celery task on the worker executor
- Handle errors, retries, and suspension in parallel branches
- Ensure the engine waits for all branches to complete before continuing sequentially
- **Do not merge branch state into the main workflow state** — branch results are persisted in the DB and accessible via `ProcessStepRelationTable` / `child_steps`

## 3. Design Overview

### 3.1 New DSL Syntax

Two complementary primitives cover both patterns.

#### 3.1.1 Static parallel: `parallel()`

Static parallel is expressed with the `parallel()` function. It is implemented as a special `step_group` variant —
from the outside it looks like a single step.

```python
from orchestrator.core.workflow import step, begin, init, done, workflow

@step("Provision Port A")
def provision_port_a(subscription_id):
    return {"port_a": call_external_system_a(subscription_id)}

@step("Provision Port B")
def provision_port_b(subscription_id):
    return {"port_b": call_external_system_b(subscription_id)}

@step("Link Ports")
def link_ports(subscription_id):
    # Access branch results from DB, not from state
    return {"link_id": create_link(subscription_id)}

@workflow("Create Dual Port", target=Target.CREATE)
def create_dual_port():
    return (
        init
        >> provision_initial_data
        >> parallel(
            "Provision both ports",
            begin >> provision_port_a,
            begin >> provision_port_b,
            retry_auth_callback=my_auth_callback,
        )
        >> link_ports
        >> done
    )
```

**Key properties (static parallel):**
- Every parallel step has an explicit name: the first argument of `parallel()`
- Branches share the **same input state** (the state at the fork point, deep-copied per branch)
- Branch results are **NOT merged** back into the main workflow state — they are persisted in the DB
- The step after the parallel block receives the **pre-parallel (initial) state**
- Existing workflows that don't use `parallel()` are completely unaffected

#### 3.1.2 Dynamic parallel: `map_parallel()`

`map_parallel` runs the **same branch template** once per item in a runtime list, with each item's data injected as the
branch's seed state. The number of branches is not known until the workflow executes.

```python
from orchestrator.core.beta.parallel import map_parallel

@step("Fetch ports")
def fetch_ports():
    return {"ports": [
        {"port_id": "p1", "vlan": 100},
        {"port_id": "p2", "vlan": 200},
    ]}

@step("Provision port")
def provision_port(port_id, vlan):          # injected from each item
    result = call_provisioning_api(port_id, vlan)
    return {f"port_{port_id}_result": result}

@step("Link ports")
def link_ports(ports):
    # Access branch results from DB via fork_step.child_steps
    return {"link_id": create_link(ports)}

@workflow("Provision N ports", target=Target.CREATE)
def provision_n_ports():
    return (
        init
        >> fetch_ports
        >> map_parallel("Provision ports", "ports", begin >> provision_port)
        >> link_ports
        >> done
    )
```

**Key properties (dynamic parallel):**
- The branch template (`StepList`) is defined at workflow definition time
- The number of branches and their seed states come from `state[items_key]` at runtime
- **Dict items**: each item dict is merged into the branch's initial state (`initial_state | item`)
- **Scalar items**: injected as `{"item": <value>, "item_index": <int>}`
- Branch results are **NOT merged** — they stay in the DB as child steps of the fork step
- An empty list returns `Success` with unchanged state (no branch tasks are dispatched)

### 3.2 Visual Representation

**Static parallel** (`parallel()`) — fixed branches, defined at definition time:

```
    ┌──────────────────────┐
    │   sequential steps   │
    └──────────┬───────────┘
               │
         ┌─────┴─────┐          FORK (static — 2 branches)
         │           │
    ┌────▼────┐ ┌────▼────┐
    │branch 0 │ │branch 1 │     PARALLEL (each gets deep copy of state)
    │ step_a  │ │ step_c  │
    │ step_b  │ │ step_d  │
    └────┬────┘ └────┬────┘
         │           │          Results persisted in DB (not merged)
         └─────┬─────┘          JOIN (barrier — worst status wins)
               │
    ┌──────────▼───────────┐
    │   sequential steps   │    Receives pre-parallel state
    └──────────────────────┘
```

**Dynamic parallel** (`map_parallel()`) — N branches from a runtime list:

```
    ┌──────────────────────┐
    │   sequential steps   │
    │  (produces items=[…])│
    └──────────┬───────────┘
               │  items = [item_0, item_1, …, item_N-1]
      ┌────────┼────────┐       FORK (dynamic — N branches)
      │        │        │
 ┌────▼──┐ ┌───▼──┐ ┌───▼──┐
 │item_0 │ │item_1│ │item_N│   PARALLEL (same branch template)
 │ seed  │ │ seed │ │ seed │   each seeded with its item
 └────┬──┘ └───┬──┘ └───┬──┘
      │        │        │       Results persisted in DB (not merged)
      └────────┼────────┘       JOIN (barrier — worst status wins)
               │
    ┌──────────▼───────────┐
    │   sequential steps   │    Receives pre-parallel state
    └──────────────────────┘
```

## 4. Detailed Design

### 4.1 New Process States

No new `ProcessStatus` or `StepStatus` values are needed. The parallel group uses existing states:

| Scenario | Branch states | Parallel group state |
|----------|--------------|---------------------|
| All succeed | All `Success` | `Success` (pre-parallel state) |
| One fails | Any `Failed` | `Failed` (first failure by priority) |
| One waits (retry) | Any `Waiting` | `Waiting` |
| One suspends | Any `Suspend` | `Suspend` |
| Mix of success+waiting | Some done, some waiting | `Waiting` |

The parallel group creates a **fork step** in `ProcessStepTable` that acts as the parent. Each branch writes its own
`ProcessStepTable` rows, linked to the fork step via `ProcessStepRelationTable` (see section 4.7). Each branch task gets
its own database session.

### 4.2 State Management

#### Fork (input to branches)
Each branch receives a **deep copy** of the state at the fork point. This prevents race conditions between branches modifying shared state.

For `map_parallel`, the deep copy is further enriched with the item's seed data before the branch runs:

```python
branch_state = deepcopy(initial_state)
branch_state.update(seed)   # seed = item dict, or {"item": value, "item_index": idx}
```

#### Join (no merge — worst status wins)

Branch results are **NOT merged** back into the main workflow state. Instead:

1. `worst_status` scans all branch results for the worst non-success status
2. If any branch failed/waiting/suspended, the parallel group returns that status
3. If all branches succeeded, the group returns `Success(initial_state)` — the **pre-parallel state**

Branch result data is accessible from the DB via `fork_step.child_steps` (an `association_proxy` through `ProcessStepRelationTable`).

```python
_STATUS_PRIORITY = ["isfailed", "iswaiting", "issuspend", "isawaitingcallback"]

def worst_status(branch_results: list[Process]) -> Process | None:
    """Return the branch with the worst non-success status, or None if all succeeded."""
    return next(
        (result for check in _STATUS_PRIORITY for result in branch_results if getattr(result, check)()),
        None,
    )
```

All parallel tracking — branch results, completion counts, branch-to-fork relationships — is stored in the database (see section 4.7), not in workflow state.

### 4.3 Execution Strategy

Parallel steps run only on the worker executor, the Celery executor (`EXECUTOR=celery`). There is no separate setting
for parallel steps: the engine checks the executor, checks that a process is running, checks that the step is visible in
the workflow's step tree, creates the fork step and dispatches the branches as Celery tasks.

On any other executor, running a parallel step raises `ParallelStepsUnsupportedError`; with the worker executor but no
running process, it raises `RuntimeError`. Both checks run before the fork row is created, so a rejected step leaves no
trace in the database. A step that the workflow's step tree cannot see is rejected with `ValueError`, also before the
fork row.

```python
def exec_parallel_branches(branching, initial_state, seeds=None):
    if app_settings.EXECUTOR != ExecutorType.WORKER:
        raise ParallelStepsUnsupportedError(...)

    pstat = process_stat_var.get(None)
    if pstat is None:
        raise RuntimeError(...)

    process_id = pstat.process_id
    current_user = pstat.current_user
    n_branches = len(seeds) if seeds else len(branching.branches)

    _assert_parallel_step_is_visible(pstat.workflow.steps, branching)

    fork_step_id = create_fork_step(process_id, branching.name, initial_state, n_branches, current_user, branching.kind)

    wf_table = get_workflow_by_name(pstat.workflow.name)
    is_task = wf_table.is_task if wf_table else False
    return executor.dispatch_branches(
        initial_state, process_id, current_user, fork_step_id, is_task, n_branches, seeds=seeds
    )
```

The setup:

1. Create a **fork step** in `ProcessStepTable` (with `branch_count` and `branch_kind` set) via `database_scope()`
2. Each branch writes its own `ProcessStepTable` rows via `make_branch_dblogstep`
3. Branch steps are linked to the fork step via `ProcessStepRelationTable`
4. After all branches complete, `worst_status` determines the group outcome

#### 4.3.1 `transactional` Wrapping

Both `make_parallel_step` and the function of `map_parallel` wrap their execution in `transactional(db, logger)`. This
ensures:
- `disable_commit` is active on the main session during parallel execution
- Fork step creation uses `database_scope()` to bypass `disable_commit` (separate connection)
- On success, `transactional` commits the main session
- On failure, `transactional` rolls back

```python
def make_parallel_step(name, branches, ...):
    def func(initial_state):
        with transactional(db, logger):
            return exec_parallel_branches(branching, initial_state, ...)
    ...
```

#### 4.3.2 Storage of the fork step and the branch steps

The fork step is committed on its own connection, before the branches are dispatched, so a branch task can read it in
another transaction, usually in another process. `create_fork_step` uses a separate `database_scope()` session and
commits there, independently of the caller's transaction (which may have `disable_commit` active from
`transactional`). A retry always inserts a fresh fork row: when a prior *failed* fork exists for the same group, it
copies the relations of the branches that succeeded there, so `fork.child_steps` and the join see the full set of
resolved branches.

```python
def create_fork_step(process_id, name, initial_state, total_branches, current_user, branch_kind) -> UUID:
    with db.database_scope():
        prior_failed = ...  # newest FAILED fork with this (process_id, name, branch_kind), or None
        relations = _select_branch_relations(prior_failed.step_id) if prior_failed else []
        succeeded_branches = {idx for idx, result in _latest_branch_results(relations).items() if result.issuccess()}
        inherited_relations = [rel for rel in relations if rel.branch_index in succeeded_branches]

        now = nowtz()
        fork_step = ProcessStepTable(
            process_id=process_id,
            name=name,
            status=StepStatus.SUCCESS,
            state=initial_state,
            created_by=current_user,
            branch_count=total_branches,
            branch_kind=branch_kind,
            branches_completed=len(succeeded_branches),
            started_at=now,
            completed_at=now,
        )
        db.session.add(fork_step)
        db.session.flush()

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
        db.session.commit()
        return fork_step.step_id
```

Each branch writes real `ProcessStepTable` rows through a dedicated step logger, and links each one to the parent fork
step in `ProcessStepRelationTable`. The `order_id` counter starts above the highest existing `order_id` for this
(fork, branch) pair, so a retry attempt sorts after the earlier attempt. `seed_state` is stored on the first relation
only.

```python
def make_branch_dblogstep(process_id, parent_step_id, branch_index, current_user, seed_state=None):
    existing_max = ...  # highest order_id for this (parent_step_id, branch_index), or None
    order_counter = itertools.count(existing_max + 1 if existing_max is not None else 0)

    def branch_dblogstep(step_, p):
        step_state = p.unwrap()
        step_name = step_state.pop("__step_name_override", step_.name)

        child_step = ProcessStepTable(
            process_id=process_id,
            name=branch_step_name(branch_index, step_name),
            status=p.status,
            state=step_state,
            created_by=current_user,
        )
        db.session.add(child_step)
        db.session.flush()

        order_id = next(order_counter)
        relation = ProcessStepRelationTable(
            parent_step_id=parent_step_id,
            child_step_id=child_step.step_id,
            order_id=order_id,
            branch_index=branch_index,
            seed_state=seed_state if order_id == 0 else None,
        )
        db.session.add(relation)
        db.session.commit()
        return p.__class__(child_step.state)

    return branch_dblogstep
```

#### 4.3.3 Celery Execution (Branch-as-Task)

Parallel branches are submitted as Celery tasks on the worker executor. Each branch steplist runs to completion in its
own task. The parent workflow suspends until all branches finish.

`dispatch_branches` picks the task or the workflow queue from `is_task`, submits only the branches that did not succeed
yet, and returns `Waiting`. `__replace_last_state` makes the step log update the fork row in place instead of writing a
separate `Waiting` main-log row next to it.

```python
# executor.py
def dispatch_branches(initial_state, process_id, current_user, fork_step_id, is_task, n_branches, seeds=None):
    task_name = EXECUTE_PARALLEL_BRANCH_TASK if is_task else EXECUTE_PARALLEL_BRANCH_WORKFLOW
    trigger_task = get_celery_task(task_name)

    for idx in pending_branch_indices(fork_step_id, n_branches):
        branch_initial = (initial_state | seeds[idx]) if seeds else initial_state
        seed = seeds[idx] if seeds else None
        trigger_task.delay(process_id, idx, fork_step_id, branch_initial, current_user, seed)

    return Waiting(
        initial_state
        | {
            "__parallel_waiting": True,
            "__fork_step_id": str(fork_step_id),
            "__replace_last_state": True,
        }
    )
```

#### Step Serialization for Celery

Steps are Python functions and cannot be serialized. The Celery task receives `process_id + fork_step_id + branch_index`
and reconstructs the branch steplist on the worker from the parallel step, which it finds in the workflow by name:

```python
def _resolve_branch_from_db(fork_step_id, process_id, branch_index):
    parallel_group_name = db.session.scalar(
        select(ProcessStepTable.name).where(ProcessStepTable.step_id == fork_step_id)
    )
    if parallel_group_name is None:
        raise ValueError(f"Fork step {fork_step_id} not found")

    workflow_key = db.session.scalar(
        select(WorkflowTable.name).join(ProcessTable.workflow).where(ProcessTable.process_id == process_id)
    )
    if workflow_key is None:
        raise ValueError(f"Process {process_id} not found")

    wf = get_workflow(workflow_key)
    if wf is None:
        raise ValueError(f"Workflow '{workflow_key}' not found")

    parallel_step = _find_step_by_group_name(wf.steps, parallel_group_name)
    if parallel_step is None:
        raise ValueError(f"Parallel group '{parallel_group_name}' not found in workflow '{workflow_key}'")

    return parallel_step, reconstruct_branch(parallel_step, branch_index), wf
```

#### Atomic Join: DB-based `UPDATE...RETURNING`

When a branch Celery task completes, it atomically increments the fork step's completion counter:

```python
def _atomic_increment_completed(fork_step_id):
    stmt = (
        update(ProcessStepTable)
        .where(ProcessStepTable.step_id == fork_step_id)
        .values(branches_completed=ProcessStepTable.branches_completed + 1)
        .returning(ProcessStepTable.branches_completed, ProcessStepTable.branch_count)
    )
    result = db.session.execute(stmt)
    completed, total = result.one()
    return completed, total
```

#### Last-Finisher Continuation

The last branch to finish commits the increment and the update of the fork row in one transaction:

```python
with transactional(db, logger):
    completed, total = _atomic_increment_completed(fork_step_id)
    is_last_branch = total is not None and completed >= total
    worst = _resolve_fork_step(fork_step_id=fork_step_id, initial_state=initial_state) if is_last_branch else None
    if worst is not None:
        record_step_outcome(process_id, parallel_step, worst)
```

When every branch succeeded, the last branch resumes the parent after that commit. When the group did not succeed, it
records the outcome on the process in the same transaction, with `record_step_outcome` from
`services/processes.py`: the status of the group, its name as the last step and the error of the worst branch. The
parent is then not resumed, because a resume would dispatch the failed branch again, without end. After a failed
group, a retry starts at the parallel step and runs only the branches that did not succeed. After a group that waits
or suspends, a resume runs every branch again (see "Retryable failure (Waiting)").

`_resolve_fork_step` loads the latest result per branch from `ProcessStepRelationTable`, takes the worst status, and
updates the fork row's status and state. The row lock taken by the increment lasts until the commit, which happens once,
right before the hand-off.

```python
if not is_last_branch:
    return

# The commit above is the hand-off point.
if worst is None:
    _resume(process_id, current_user)
elif worst.isfailed():
    invalidate_status_counts()
```

After a failed group, `invalidate_status_counts` tells the websocket clients to refresh their status counts.

`_resume` resumes the parent workflow via `get_execution_context()[ExecutorFunction.RESUME]`. It does not rely on the
transaction the RESUME executor opens: that transaction rolls back when resuming fails, which would also roll back the
fork update and make a manual resume run every branch again.

### 4.4 Error Handling

#### Failure in one branch
When a branch fails, the parallel group gets the status `Failed`. Since each branch writes its own `ProcessStepTable`
rows, the DB contains a complete record of which branches succeeded and which failed. The join gives the status
failed and the name of the group to the process, through `record_step_outcome`, and does not resume the parent.

A retry then starts at the parallel step. `create_fork_step` copies the branches that succeeded in the failed group to
the new fork row, so only the branches that did not succeed run again.

#### Retryable failure (Waiting)
If a branch returns `Waiting`, the parallel group gets the status waiting. The join does not resume the parent: the
process gets the status waiting and the parallel step as its last step, through `record_step_outcome`.

A later resume runs the parallel step again, and every branch runs again, also the ones that already succeeded:
`create_fork_step` only copies the branches that succeeded from a group that failed. Running only the branches that
did not succeed after a waiting group is not implemented.

#### Status priority
`worst_status` checks branch results in priority order: `Failed > Waiting > Suspend > AwaitingCallback > Success`. The
first non-success result found (in priority order) becomes the group's result.

#### Disallowed step types in parallel branches
Parallel branches **must not contain `inputstep`s or `callback_step`s**. Both are validated at workflow definition time:

- `inputstep`: Detected via `s.form is not None`
- `callback_step`: Detected via the `s.is_callback_step` attribute

A `ValueError` is raised if either is found inside a `parallel()` block.

### 4.6 `map_parallel` — Internal Design

`map_parallel` is built on the same infrastructure as `parallel`, wrapped in `transactional`:

```python
def map_parallel(name, items_key, branch):
    branch_steplist = begin >> branch
    branching = BranchSpec(name, BranchKind.MAP_PARALLEL, (branch_steplist,))

    def func(initial_state):
        with transactional(db, logger):
            raw = initial_state.get(items_key)
            if raw is None:
                raise ValueError(f"map_parallel: key '{items_key}' not found in state")
            items = list(raw)
            if not items:
                return Success(initial_state)

            # Dict items are used as-is; scalars get a wrapper.
            seeds = [
                item if isinstance(item, dict) else {"item": item, "item_index": idx}
                for idx, item in enumerate(items)
            ]

            return exec_parallel_branches(branching, initial_state, seeds=seeds)

    return make_step_function(func, name, branching=branching)
```

`BranchSpec.reconstruct_branch` returns the one branch list of a `MAP_PARALLEL` template for every branch index, so a
worker rebuilds the same template for each item.

#### State seeding rules

| Item type | Keys injected into branch state |
|---|---|
| `dict` | All keys in the dict: `{"port_id": "p1", "vlan": 100}` → branch sees `port_id` and `vlan` |
| Non-dict (scalar, etc.) | `{"item": <value>, "item_index": <int>}` |

#### Empty list behaviour

If `state[items_key]` is an empty list, `map_parallel` immediately returns `Success(initial_state)` — no branch tasks
are dispatched.

### 4.7 Database Impact

#### New table: `process_step_relations`

A join table linking parent (fork) steps to child (branch) steps:

```python
class ProcessStepRelationTable(BaseModel):
    __tablename__ = "process_step_relations"

    parent_step_id = mapped_column(UUIDType, ForeignKey("process_steps.stepid", ondelete="CASCADE"), primary_key=True)
    child_step_id = mapped_column(UUIDType, ForeignKey("process_steps.stepid", ondelete="CASCADE"), primary_key=True)
    order_id = mapped_column(Integer(), primary_key=True)
    branch_index = mapped_column(Integer(), nullable=False)
    seed_state = mapped_column(pg.JSONB(none_as_null=True), nullable=True)

    parent_step = relationship("ProcessStepTable", back_populates="child_step_relations", foreign_keys=[parent_step_id])
    child_step = relationship("ProcessStepTable", back_populates="parent_step_relations", foreign_keys=[child_step_id])
```

#### New columns on `ProcessStepTable`

```python
class ProcessStepTable(BaseModel):
    # ... existing columns ...
    branch_count = mapped_column(Integer(), nullable=True)
    branch_kind = mapped_column(String(50), nullable=True)  # BranchKind value; NULL for ordinary steps
    branches_completed = mapped_column(Integer(), nullable=False, server_default=text("0"))

    # A fork step sets both, an ordinary step neither
    __table_args__ = (
        sqlalchemy.CheckConstraint(
            "(branch_kind IS NULL) = (branch_count IS NULL)", name="ck_process_steps_branch_kind_count_set_together"
        ),
    )

    child_step_relations = relationship("ProcessStepRelationTable", cascade="all, delete-orphan", ...)
    parent_step_relations = relationship("ProcessStepRelationTable", cascade="all, delete-orphan", ...)
    child_steps = association_proxy("child_step_relations", "child_step")
```

#### Visual: DB structure for a parallel workflow

```
ProcessTable (pid=abc)
├── ProcessStepTable (step_id=s1, name="Start", status="success")
├── ProcessStepTable (step_id=s2, name="Provision ports", status="success",    ← fork step
│                      branch_count=2, branch_kind="parallel", branches_completed=2)
│   ├── ProcessStepRelationTable (parent=s2, child=s3, order_id=0, branch_index=0)
│   ├── ProcessStepRelationTable (parent=s2, child=s4, order_id=0, branch_index=1)
│   │
│   ├── ProcessStepTable (step_id=s3, name="[Branch 0] Provision Port A", status="success")
│   └── ProcessStepTable (step_id=s4, name="[Branch 1] Provision Port B", status="success")
│
└── ProcessStepTable (step_id=s5, name="Link Ports", status="success")
```

#### Migration

```python
def upgrade() -> None:
    op.add_column("process_steps", sa.Column("branch_count", sa.Integer(), nullable=True))
    op.add_column("process_steps", sa.Column("branch_kind", sa.String(length=50), nullable=True))
    op.add_column("process_steps", sa.Column("branches_completed", sa.Integer(), nullable=False,
                                              server_default=sa.text("0")))
    op.create_table(
        "process_step_relations",
        sa.Column("parent_step_id", UUIDType(), sa.ForeignKey("process_steps.stepid", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("child_step_id", UUIDType(), sa.ForeignKey("process_steps.stepid", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("order_id", sa.Integer(), primary_key=True),
        sa.Column("branch_index", sa.Integer(), nullable=False),
        sa.Column("seed_state", pg.JSONB(none_as_null=True), nullable=True),
    )

def downgrade() -> None:
    op.drop_table("process_step_relations")
    op.drop_column("process_steps", "branches_completed")
    op.drop_column("process_steps", "branch_count")
    op.drop_column("process_steps", "branch_kind")
```

The same migration adds
`CHECK ((branch_kind IS NULL) = (branch_count IS NULL))`, because a fork step always sets both columns in one insert.

### 4.8 API Impact

**No API endpoint changes required.** The parallel group is transparent to the REST/GraphQL API:

- Process status transitions work identically
- Step logs now include per-branch step rows, giving finer-grained visibility
- The `ProcessStepRelationTable` enables UI to render parallel branches as a tree
- `enrich_step_details` in `orchestrator/core/utils/enrich_process.py` recursively serializes `child_steps` for fork
  steps
- Resume/retry APIs work unchanged
- `branch_kind` is typed as the `BranchKind` enum in `ProcessStepSchema` and the GraphQL schema, and serialises to the
  stored strings (`"parallel"`, `"map_parallel"`)

## 5. Key Implementation Files

| File | Purpose |
|---|---|
| `orchestrator/core/beta/parallel/dsl.py` | `parallel()`, `map_parallel()` and `make_parallel_step` |
| `orchestrator/core/beta/parallel/engine.py` | `exec_parallel_branches`: the executor check, fork step and dispatch |
| `orchestrator/core/beta/parallel/executor.py` | `run_branch`, `dispatch_branches` and the join |
| `orchestrator/core/beta/parallel/branching.py` | the fork step, the branch step log, the branch results |
| `orchestrator/core/db/models.py` | `ProcessStepTable` (the `branch_*` columns), `ProcessStepRelationTable` |
| `orchestrator/core/utils/enrich_process.py` | `enrich_step_details`, with the child steps of a fork step |
| `orchestrator/core/settings.py` | the queues `PARALLEL_BRANCH_QUEUE` and `PARALLEL_BRANCH_WORKFLOW_QUEUE` |
| `test/unit_tests/beta/parallel/` | unit tests of the DSL and of the executor check |
| `test/integration_tests/beta/parallel/` | integration tests, which run branches inline |

## 6. Backwards Compatibility

| Aspect | Impact | Notes |
|--------|--------|-------|
| `ProcessStepTable` schema | Additive | Three new columns; existing rows unaffected |
| `ProcessStepRelationTable` | New | New table; no impact on existing data |
| `parallel()` / `map_parallel()` | New | New functions; no changes to existing workflows |
| REST/GraphQL API | None | No new endpoints; step logs now include branch detail rows |
| Existing workflows | None | No changes needed |

## 7. Future Enhancements

1. **Branch-level timeout**: Per-branch timeout with cancellation
2. **Retry after a waiting group**: Run only the branches that did not succeed, as a retry after a failed group does
3. **inputstep/callback support**: Allow user interaction within parallel branches
4. **UI tree rendering**: Use `ProcessStepRelationTable` to render parallel branches as a tree in the UI
5. **Abort during parallel**: Check abort flag between steps in branches

## 8. Resolved Questions

1. **State merging**: Branch results are NOT merged — they stay in DB. Post-parallel steps receive pre-parallel state.
2. **Max branches**: Each branch is one Celery task; the concurrency of the workers decides how many branches run at
   the same time. Nested forks and multiple processes are not globally bounded.
3. **Thread safety**: Each branch task has its own database session
4. **Fork step visibility**: Created via separate `database_scope()` with real commit, visible to the branch tasks
5. **Celery step serialization**: Reference by `workflow_key + parallel_group_name + branch_index`; rebuild on the
   worker
6. **Join detection**: DB-based atomic counter via `UPDATE...RETURNING` on `ProcessStepTable`
7. **Callback steps in branches**: Disallowed alongside inputsteps; validated at definition time
8. **`transactional` compatibility**: Fork step creation uses `database_scope()` to bypass `disable_commit` on the
   session of the parent; the join commits in the session of the branch task
