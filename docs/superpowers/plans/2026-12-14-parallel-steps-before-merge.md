# Parallel steps before merging: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** make parallel steps on the worker executor safe enough to release as beta in 5.8.0a1. That means no resume
while branches run, an idempotent join, branch input from the database, a pause that works per branch, nested and
unsupported constructs rejected, and the five small items.

**Architecture:**

- A new process status `awaiting_branches` marks a parent that waits on its fork.
- Every branch gets marker rows in `process_steps`, linked to the fork row through `process_step_relations`:
  - `[Branch i] Start` (holds the branch's full input in `seed_state`);
  - `[Branch i] Done`;
  - `[Branch i] Paused` / `[Branch i] Resumed`.
- The join and the parent both decide under a `SELECT … FOR UPDATE` lock on the fork row. Branch tasks carry only
  `(process_id, fork_step_id, branch_index, user)`.

**Tech stack:** Python 3.11–3.15, SQLAlchemy 2.1, Alembic, Celery, Strawberry GraphQL, pytest.

**Spec:** `docs/designs/20261211-parallel-steps-design-choices.md` (section "Decisions" and each topic's
**Decided** line). The findings it refers to are in `docs/designs/20261208-parallel-steps-review.md`.

## Global constraints

- Branch: `parallel-step-design`. Read `CLAUDE.md` first. Line length 120, absolute imports only, mypy strict in
  `orchestrator/`, Google-style docstrings, no `Co-Authored-By` in commits.
- `complexipy-snapshot.json` is protected: never regenerate it. If a command changes it, restore it with
  `git checkout -- complexipy-snapshot.json` and report it.
- The migration `2026-04-01_18a7c2676fd3_add_process_step_relations.py` is unreleased: edit it in place, don't add a
  new migration. There must be exactly one alembic head.
- New status value: `ProcessStatus.AWAITING_BRANCHES = "awaiting_branches"`.
- Marker row names come from `branch_step_name(i, …)` with these step names, exactly: `Start`, `Done`, `Paused`,
  `Resumed`. Statuses: Start `success`, Done `complete`, Paused `suspend`, Resumed `success`. Importance: default
  (no special importance).
- Executor scope: parallel steps only run with `EXECUTOR=celery` (`ExecutorType.WORKER`), as today.
- Docs pages and sections touched follow the Diátaxis labelling rules in `CLAUDE.md`.
- Test commands: `uv run pytest test/unit_tests -q`, `uv run pytest test/integration_tests/beta/parallel -q`, plus the
  test files named per task. `prek run --all-files` before each commit.

## Review focus

The five inputs or conditions most likely to bite a user that no single task covers end to end. Each one gets a test
in the task named.

1. **A branch task delivered twice after its branch finished** must not run any step and must not change
   `branches_completed` (Task 5, `test_redelivered_finished_branch_does_nothing`).
2. **The engine is paused and unpaused twice in quick succession while branches run.** Every paused branch must be
   sent again exactly once (Task 8, `test_double_unpause_resends_each_paused_branch_once`).
3. **The last branch finishes before the parent has saved its `Waiting` result.** The workflow must continue exactly
   once (Task 6, `test_join_before_parent_save_continues_once`).
4. **The process is aborted while branch tasks are still queued.** No branch step may run after the abort (Task 10,
   `test_branch_task_after_abort_runs_nothing`).
5. **Sending the branch tasks fails** (broker down). A retry must run the parallel step again instead of skipping it
   (Task 4, `test_send_failure_then_retry_runs_the_parallel_step`).

---

### Task 1: Engine pause stops `_exec_steps` at the first paused step

Fixes review B1. On `main` the loop returned at the first paused step; the rewrite keeps calling `_exec_step` for every
remaining step.

**Files:**
- Modify: `orchestrator/core/workflow.py` (`_exec_step`, `_exec_steps`)
- Test: `test/unit_tests/test_workflow.py`

**Interfaces:**
- Produces: `_exec_step` returns a `Paused` marker (see Step 3) that `_exec_steps` stops on. Later tasks (7, 8) use
  `is_paused(process: Process) -> bool` from `workflow.py` to detect that a step list stopped because of a pause.

- [ ] **Step 1: Write the failing test**

```python
def test_exec_steps_stops_at_the_first_paused_step(monkeypatch):
    executed = []
    steps = StepList([_recording_step(name, executed) for name in ("s1", "s2", "s3", "s4")])
    answers = iter([True, False, False, False])  # locked for s1, released before s2 would be checked
    monkeypatch.setattr(workflow_module, "get_engine_settings_table", lambda: SimpleNamespace(global_lock=next(answers)))
    monkeypatch.setattr(workflow_module, "transactional", lambda *_a, **_k: contextlib.nullcontext())

    result = workflow_module._exec_steps(steps, Success({}), lambda _s, p: p)

    assert executed == []
    assert is_paused(result)
    assert next(answers) is False  # only one lock check happened
```

`workflow_module = sys.modules["orchestrator.core.workflow"]` (the package re-exports a function named `workflow`).

- [ ] **Step 2: Run it; it fails** (`executed == ["s2", "s3", "s4"]`)

Run: `uv run pytest test/unit_tests/test_workflow.py -k paused -v`

- [ ] **Step 3: Implement**

When the lock is set, `_exec_step` returns the unchanged process with a private marker key in its state:
`process.map(lambda s: s | {"__engine_paused": True})`. Add `is_paused(process: Process) -> bool` (returns
`bool(process.unwrap().get("__engine_paused"))`). `_exec_steps` stops folding when `is_paused` is true, for example by
replacing the `reduce` with a loop or `takewhile`. `runwf` strips the marker before returning, so a paused top-level
process stays `running` and its state is unchanged, as on `main`. The marker is never written to a step row: it only
lives in memory between `_exec_step` and its caller.

- [ ] **Step 4: Run the test and `uv run pytest test/unit_tests/test_workflow.py -q`; they pass**

- [ ] **Step 5: Commit**: "Stop the step loop at the first paused step again"

---

### Task 2: Reject nested parallel steps, and unsupported step types in branches

The design-choices doc ("Decisions → Also decided") lists both rejections. A parallel step inside a branch or a step
group, or wrapped by `steplens`/`focussteps`, raises at definition time; a parallel step wrapped directly by
`conditional` stays allowed. `inputstep`, `retrystep` and `callback_step` raise anywhere inside a branch.

**Files:**
- Modify: `orchestrator/core/workflow.py` (`make_workflow`, `retrystep`, `steplens`, `Step` protocol,
  `make_step_function`, `_rewrap_step`)
- Modify: `orchestrator/core/beta/parallel/dsl.py` (`make_parallel_step`, `map_parallel`)
- Test: `test/unit_tests/test_workflow.py`, `test/unit_tests/beta/parallel/test_branching.py`
- Modify: the nested tests in `test/integration_tests/beta/parallel/test_stress.py`, `test_engine.py`,
  `test_executor.py` and `test_executor_retry.py`: delete the ones that only test nesting, and turn the ones that test
  something else into flat workflows.

**Interfaces:**
- Produces: a new `Step` attribute `is_retry_step: bool = False`, set by `retrystep` through a new keyword-only
  `make_step_function(..., is_retry_step: bool = False)` parameter, and copied by `_rewrap_step`.
- Produces: `_validate_no_nested_branching(steps: StepList) -> None` in `workflow.py`, called by `make_workflow` after
  `_validate_unique_parallel_group_names`.
- Produces: `_validate_branch_steps(name: str, branches: Iterable[StepList]) -> None` in `dsl.py`, used by both
  `make_parallel_step` and `map_parallel`.

- [ ] **Step 1: Write the failing tests** (parametrized)

```python
@pytest.mark.parametrize("build", [
    pytest.param(lambda: parallel("Outer", begin >> parallel("Inner", s_a, s_b), s_c), id="in a branch"),
    pytest.param(lambda: map_parallel("Outer", "items", parallel("Inner", s_a, s_b)), id="in a template"),
    pytest.param(lambda: step_group("G", begin >> parallel("Inner", s_a, s_b)), id="in a step group"),
    pytest.param(lambda: focussteps("x")(parallel("Inner", s_a, s_b)), id="in a lens"),
])
def test_nested_parallel_step_is_rejected(build):
    with pytest.raises(ValueError, match="nested"):
        make_workflow(lambda: None, "wf", None, Target.SYSTEM, init >> build() >> done)


def test_parallel_step_wrapped_by_conditional_is_allowed():
    make_workflow(lambda: None, "wf", None, Target.SYSTEM,
                  init >> conditional(lambda _s: True)(parallel("P", s_a, s_b)) >> done)


@pytest.mark.parametrize("builder", [parallel_builder, map_parallel_builder])
@pytest.mark.parametrize("bad_step", [an_inputstep, a_retrystep, a_callback_step])
@pytest.mark.parametrize("wrap", [identity, in_step_group, in_conditional])
def test_unsupported_step_in_a_branch_is_rejected(builder, bad_step, wrap):
    with pytest.raises(ValueError, match=r"(inputstep|retrystep|callback_step)"):
        builder(wrap(bad_step))
```

`steplens` raises as soon as it wraps a step whose `branching` is set (the `focussteps` case goes through it);
`make_workflow` raises for the other constructs. The tests above don't care which one raises.

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement**

`_validate_no_nested_branching` walks `_iter_steps` starting from each branching step's own branches and from each step
group's `sub_steps`; any step with `branching` found there raises `ValueError("Parallel step '<name>' is nested in
'<outer>'; nested parallel steps are not supported")`. `_validate_branch_steps` walks `_iter_steps(branch)` for every
branch and raises on `s.form is not None`, `s.is_retry_step` or `s.is_callback_step`, naming the step and the branch
index (the template for `map_parallel`).

- [ ] **Step 4: Run** `uv run pytest test/unit_tests -q` **and** `uv run pytest test/integration_tests/beta/parallel -q`;
  **they pass**. No `xfail` about nesting is left (`grep -rn "1780" test/integration_tests/beta/parallel` only shows
  the worker-crash test).

- [ ] **Step 5: Commit**: "Reject nested parallel steps and unsupported step types in branches"

---

### Task 3: `awaiting_branches` process status

**Files:**
- Modify: `orchestrator/core/workflow.py` (`ProcessStatus`)
- Modify: `orchestrator/core/workflows/tasks/resume_workflows.py` (nothing to do if it only queries `WAITING`; verify)
- Modify: `orchestrator/core/websocket/__init__.py` (`is_process_active`)
- Modify: `orchestrator/core/api/api_v1/endpoints/processes.py` (`_abort_error` allows it, `BULK_RESUME_STATUSES`
  doesn't contain it)
- Test: `test/unit_tests/websocket/test_websocket_init.py`, `test/integration_tests/api/test_processes.py`,
  `test/integration_tests/graphql/test_processes.py`

**Interfaces:**
- Produces: `ProcessStatus.AWAITING_BRANCHES`. It is not in `RESUMABLE_STATUSES`, so `can_be_resumed` returns False.

- [ ] **Step 1: Write the failing tests**

```python
def test_awaiting_branches_cannot_be_resumed():
    assert not can_be_resumed(ProcessStatus.AWAITING_BRANCHES)

def test_resume_endpoint_refuses_awaiting_branches(test_client, process_with_status):
    process = process_with_status(ProcessStatus.AWAITING_BRANCHES)
    response = test_client.put(f"/api/processes/{process.process_id}/resume", json=[{}])
    assert response.status_code == HTTPStatus.CONFLICT

def test_awaiting_branches_process_can_be_aborted(test_client, process_with_status): ...  # 204

def test_awaiting_branches_is_active():
    assert is_process_active({"status": ProcessStatus.AWAITING_BRANCHES})

def test_graphql_process_status_awaiting_branches(test_client, process_with_status): ...  # query returns the value
```

`process_with_status` is a small fixture in that test module that inserts a process row with the given `last_status`
(reuse an existing helper if the module has one).

- [ ] **Step 2: Run them; they fail** (the enum value doesn't exist)

- [ ] **Step 3: Implement** the enum value; add it to `is_process_active`. Check every `match`/`if` on
  `ProcessStatus` in `orchestrator/core` (`grep -rn "ProcessStatus\." orchestrator/core`) and add the new value where a
  list of "in progress" statuses is meant. Document the status in `docs/architecture/application/workflow.md` under
  Parallel Steps.

- [ ] **Step 4: Run the tests and `uv run pytest test/unit_tests -q`; they pass**

- [ ] **Step 5: Commit**: "Add the awaiting_branches process status"

---

### Task 4: Fork creation: Start rows with the full seed, `awaiting_branches`, commit before sending, ids-only tasks

Topics 1a, 1b (parent side), 2A (Start rows) and 3.

**Files:**
- Modify: `orchestrator/core/beta/parallel/branching.py` (`create_fork_step`, new `write_branch_start_rows`)
- Modify: `orchestrator/core/beta/parallel/engine.py` (`exec_parallel_branches`)
- Modify: `orchestrator/core/beta/parallel/executor.py` (`dispatch_branches`, `run_branch` signature)
- Modify: `orchestrator/core/services/tasks.py` (both branch tasks)
- Test: `test/integration_tests/beta/parallel/test_executor.py`, `test/unit_tests/beta/parallel/test_executor.py`,
  `test/unit_tests/services/test_tasks.py`, `test/integration_tests/beta/parallel/_worker_helpers.py`

**Interfaces:**
- Consumes: `ProcessStatus.AWAITING_BRANCHES` (Task 3).
- Produces:
  - `create_fork_step(process_id, name, branch_kind, seeds: list[State], current_user) -> UUID`. It inserts the fork
    row with `status = 'waiting'` (in flight), `branch_count = len(seeds)` and `branches_completed` = number of
    inherited finished branches. For every branch that isn't inherited, it inserts a `[Branch i] Start` row plus a
    relation row (`order_id` = next for that branch, `seed_state = seeds[i]`). It sets the process row's
    `last_status = AWAITING_BRANCHES`, all in one transaction that it commits. It returns the fork step id.
  - Seeds: `parallel()` → `[initial_state] * n`; `map_parallel()` → `[initial_state | item_seed(i, item) ...]`, where
    `item_seed` is today's dict-or-wrapper logic.
  - `pending_branch_indices(fork_step_id, n_branches)` keeps its signature; "pending" now means "latest row of the
    branch is Start or Resumed".
  - Branch task arguments: `(process_id: UUID, fork_step_id: UUID, branch_index: int, user: str)`. The task names
    `EXECUTE_PARALLEL_BRANCH_TASK` / `EXECUTE_PARALLEL_BRANCH_WORKFLOW` don't change.
  - `run_branch(*, process_id, fork_step_id, branch_index, current_user) -> None` reads the branch's input from the
    `seed_state` of its latest Start row. Task 5 finishes this function.
  - `dispatch_branches(process_id, fork_step_id, current_user, is_task, branch_indices: list[int]) -> None` only sends.
  - The parallel step returns `Waiting(initial_state | {"__replace_last_state": True})`. Drop `__parallel_waiting` and
    `__fork_step_id` (review S5).

- [ ] **Step 1: Write the failing tests**

```python
def test_fork_creation_writes_start_rows_with_the_full_seed(parallel_wf_on_worker): ...
    # parallel(): every Start row's relation.seed_state == the state the parallel step got
    # map_parallel(): == that state | the item seed

def test_branch_task_message_carries_only_ids(recording_task): ...
    # every recorded delay() call has exactly (process_id, fork_step_id, branch_index, user)

def test_process_is_awaiting_branches_while_branches_run(...): ...

def test_send_failure_then_retry_runs_the_parallel_step():  # Review focus 5
    # .delay raises ConnectionError for the first branch → the step fails, the fork row is not counted as done:
    # load_process(...).log[0] is the parallel step, and a retry sends both branches again.

def test_retry_builds_seeds_from_the_new_attempt(...): ...  # topic 3: changed input on retry → new seed
```

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement**

In `exec_parallel_branches`, build the seeds, call `create_fork_step` (which commits), then call `dispatch_branches`
for `pending_branch_indices(...)`. A failure while sending raises out of the step, so the step fails as it does today;
the fork row stays `waiting`, so `_recoverwf` doesn't count it as done. Inheritance from an earlier failed fork stays as
it is, except that inherited branches already have their Start row in the earlier fork's relations, so no new Start
row is written for them. Update `_worker_helpers.py` (`_RecordingTask`, `_run_branch_inline`) to the new task
arguments.

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel test/unit_tests/beta/parallel test/unit_tests/services/test_tasks.py -q`;
  **they pass**

- [ ] **Step 5: Commit**: "Store the full branch input as seed_state and send only ids to branch tasks"

---

### Task 5: Branch execution: Done rows, the finished check, and the idempotent join

Topic 2A and review P4, P5, P9 (S1, S2).

**Files:**
- Modify: `orchestrator/core/beta/parallel/branching.py` (`make_branch_dblogstep`, `collect_branch_results`,
  new `branch_progress`)
- Modify: `orchestrator/core/beta/parallel/executor.py` (`run_branch`, `_atomic_increment_completed` removed,
  `_resolve_fork_step` → `_join`)
- Test: `test/integration_tests/beta/parallel/test_executor.py`, `test_executor_retry.py`

**Interfaces:**
- Consumes: Start rows and the ids-only `run_branch` (Task 4).
- Produces:
  - `BranchProgress` (a `StrEnum` in `branching.py`): `PENDING` (latest row Start or Resumed), `RUNNING` (latest row a
    real step that succeeded), `PAUSED` (latest row Paused), `DONE` (latest row Done), `FAILED` (latest row failed).
  - `branch_progress(fork_step_id) -> dict[int, tuple[BranchProgress, ProcessStepTable]]`: the latest row per branch.
  - `_join(process_id, fork_step_id, current_user) -> None` in `executor.py`. It locks the fork row
    (`SELECT … FOR UPDATE`), counts DONE and FAILED, writes `branches_completed`, and if every branch is DONE or FAILED
    and the fork row is still `waiting`, resolves it. The resolution sets `status` from the worst result: `success` if
    all DONE, else `failed`, with the failed branch's error state. On success, `state` is the parent state (the seed of
    `parallel()`; for `map_parallel()`, the fork row's own `state` written at creation). The continuation of the
    workflow is Task 6.

- [ ] **Step 1: Write the failing tests**

```python
def test_branch_writes_a_done_row_after_its_last_step(...): ...
def test_redelivered_finished_branch_does_nothing(...):  # Review focus 1
    # run branch 0 twice: second run writes no rows, branches_completed stays 1
def test_redelivery_cannot_complete_the_group_early(...):  # review P4
    # branch 0 twice, branch 1 never: fork stays 'waiting', no continuation
def test_join_writes_the_parent_state_not_a_branch_state(...):  # review P5
    # map_parallel: resolved fork row state has no 'item'/'item_index'
def test_branch_whose_step_row_cannot_be_written_counts_as_failed(...): ...
def test_branch_step_writes_no_commit_warning(...): ...  # review P9, with structlog capture_logs
```

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement**

At the start, `run_branch` reads `branch_progress` for its branch. If it is DONE or FAILED, it returns without doing
anything. Otherwise it continues after the last real step of its latest attempt, from that row's state, or from
`seed_state` if the latest row is Start or Resumed. Each step row is written by `make_branch_dblogstep`, without the
`commit()` (review S1). After the last step it writes the Done row. A failed step is the end. In both cases it calls
`_join`. If writing a step row fails, the branch writes a failed row through a second attempt (mirror `safe_logstep`)
and then joins; if that also fails, the task logs and leaves the branch unfinished (topic 1c: abort only).

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel -q`; **they pass**

- [ ] **Step 5: Commit**: "Count finished branches from their rows and join under the fork row lock"

---

### Task 6: The parent and the join decide under the fork row lock (topic 1b, option ii)

**Files:**
- Modify: `orchestrator/core/services/processes.py` (`_get_current_step_to_update`, `_update_process`)
- Modify: `orchestrator/core/beta/parallel/executor.py` (`_join`: continuation)
- Modify: `orchestrator/core/beta/parallel/dsl.py` (the step function: decides on its own result under the lock)
- Test: `test/integration_tests/beta/parallel/test_executor.py`

**Interfaces:**
- Consumes: `_join` (Task 5), `awaiting_branches` (Task 3).
- Produces: one rule, applied by both sides under the fork row lock:
  - **The join** resolves the fork row. If the parent's `Waiting` result is already saved (the process row is
    `awaiting_branches` *and* the fork row has `parent_saved` set, see below), the join continues the workflow:
    - on success it sets the process row to `resumed` and asks the RESUME executor to run it;
    - on failure it records the outcome with `record_step_outcome`, as today.
    Otherwise it only resolves the fork row and leaves the continuation to the parent.
  - **The parent**, when saving its `Waiting` result for a fork row (in `_get_current_step_to_update`, which already
    finds the fork row through `__replace_last_state`), locks the fork row first.
    - If the fork row is still `waiting`: it saves as today, keeps the process row at `awaiting_branches`, and marks the
      fork row's state as saved by the parent (`__parent_saved: True` in the fork row's `state`).
    - If the fork row is already resolved: it doesn't overwrite it, and the parallel step's result becomes the resolved
      result. On success that is `Success(parent state)`, so `_exec_steps` simply continues with the next step in the
      same run; on failure it is the failure.
  - `_update_process` doesn't change `last_status` away from `awaiting_branches` for a `Waiting` result of a branching
    step.

Choose the exact place of the lock in the parent path so that it's one transaction with the step row update; the
tests below decide whether it's right.

- [ ] **Step 1: Write the failing tests**

```python
def test_join_before_parent_save_continues_once():  # Review focus 3
    # force: all branches run (and join) before the parent's save of Waiting
    # assert: the step after the group runs exactly once, no refused resume, process completes
def test_join_after_parent_save_resumes_once(): ...
def test_failed_group_before_parent_save_records_failure_once(): ...
def test_parent_save_does_not_overwrite_a_resolved_fork_row(): ...
```

Use the repro technique from the review (`test_6_last_finisher_before_parent_logs_waiting`): patch `_db_log_step` to
run the branches before the parent's save.

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement** the rule above.

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel -q` **and**
  `uv run pytest test/integration_tests/api/test_processes.py test/integration_tests/workflows -q`; **they pass**

- [ ] **Step 5: Commit**: "Let the parent and the join decide under the fork row lock"

---

### Task 7: Step groups pause at their next sub-step, also inside branches

Topic 4a sub-choice, and review r4853580761 (step groups inside a branch log into the wrong logger).

**Files:**
- Modify: `orchestrator/core/workflow.py` (`_step_group`)
- Modify: `orchestrator/core/beta/parallel/executor.py` (`run_branch` sets `step_log_fn_var`)
- Test: `test/unit_tests/test_workflow.py`, `test/integration_tests/workflows/` (new file `test_pause.py` if no fitting
  module exists), `test/integration_tests/beta/parallel/test_executor.py`

**Interfaces:**
- Consumes: `is_paused` (Task 1).
- Produces: a step group whose sub-step loop stops on a pause returns its process with `__engine_paused` still set, and
  without the group's final `__replace_last_state` map, so the group's row keeps `__sub_step` of the last sub-step that
  ran. The next run of the group continues after `__sub_step`, as it does after a suspend today.

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_inside_a_step_group_stops_at_the_next_sub_step(...):
    # group g1 >> g2 >> g3; lock set during g1 → after the run: g1 ran, g2/g3 didn't, process 'running',
    # group row not 'success'. Unpause (resume) → g2, g3 run once, workflow completes.
def test_step_group_inside_a_branch_logs_into_the_branch(...):
    # parallel("P", step_group("G", a >> b), c) on the worker: G's rows are branch step rows of branch 0,
    # with a fresh contextvars context (no LookupError), and no rows land in another process
```

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement.** In `_step_group.func`, after `_exec_steps`, return early when `is_paused(process)`.
  `runwf`, and a resumed run, then treat the group as not done. Check how `_recoverwf` sees the group row (status
  `success` with `__sub_step` set) and make the resume continue inside the group, not after it. In `run_branch`, set
  `step_log_fn_var` to the branch's `dblogstep` before executing the branch.

- [ ] **Step 4: Run** `uv run pytest test/unit_tests -q test/integration_tests/workflows test/integration_tests/beta/parallel`;
  **they pass**

- [ ] **Step 5: Commit**: "Pause step groups at their next sub-step and log step groups in branches correctly"

---

### Task 8: Branches pause at their next step; unpause resends each paused branch once

Topic 4a option B, as described in topic 4b of the design-choices doc.

**Files:**
- Modify: `orchestrator/core/beta/parallel/executor.py` (`run_branch`: Paused row)
- Modify: `orchestrator/core/beta/parallel/branching.py` (Paused/Resumed rows, `branch_progress`)
- Create: `orchestrator/core/beta/parallel/pause.py` (`resume_paused_branches`)
- Modify: `orchestrator/core/services/processes.py` (`marshall_processes` calls it: a wiring import from stable
  code into beta code; list it in `beta/parallel/__init__.py`'s docstring)
- Test: `test/integration_tests/beta/parallel/test_pause.py` (new)

**Interfaces:**
- Consumes: `is_paused` (Task 1), `branch_progress`/`BranchProgress.PAUSED` (Task 5), `dispatch_branches` (Task 4),
  `_join` (Task 5).
- Produces: `resume_paused_branches() -> int` in `pause.py`. It finds the processes with
  `last_status = AWAITING_BRANCHES`, and for each one locks the latest fork row. It writes a `[Branch i] Resumed` row
  for every branch whose latest row is Paused, commits, then calls `dispatch_branches` for those indices. It returns the
  number of branches sent. `marshall_processes` calls it on unpause after resuming the `running` processes.

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_during_a_branch_stops_it_at_its_next_step(...):
    # review P6: branch a1 >> a2 >> a3, lock set during a1 → rows: Start, a1, Paused; fork still 'waiting';
    # process 'awaiting_branches'; a2 never ran
def test_unpause_continues_a_paused_branch_where_it_stopped(...):
    # → a2, a3 run once; Done; join; workflow completes
def test_double_unpause_resends_each_paused_branch_once(...):  # Review focus 2
def test_unpause_leaves_a_branch_that_is_mid_step_alone(...):
    # branch in a long step (blocked on an Event) while pause/unpause happen → not resent; finishes once
def test_paused_branch_never_counts_as_finished(...): ...
```

- [ ] **Step 2: Run them; they fail**

- [ ] **Step 3: Implement.** In `run_branch`, when the step loop stopped with `is_paused`, write the Paused row (status
  `suspend`, state = the branch's current state) and call `_join`: the join sees a PAUSED branch, so it doesn't resolve
  the fork. A resent branch starts from its latest Resumed row: it continues after the last real step before the
  Paused row, from the Paused row's state.

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel test/integration_tests/api/test_settings.py test/integration_tests/graphql/test_settings.py -q`;
  **they pass**

- [ ] **Step 5: Commit**: "Pause branches at their next step and resend them once on unpause"

---

### Task 9: Migration and model: constraint `NOT VALID`, drop the duplicate index

Topic 6, two items (review B5, S4).

**Files:**
- Modify: `orchestrator/core/migrations/versions/schema/2026-04-01_18a7c2676fd3_add_process_step_relations.py`
- Modify: `orchestrator/core/db/models.py` (remove `process_step_relation_index`)
- Test: `test/integration_tests/beta/parallel/test_branching_db.py`

**Interfaces:** none.

- [ ] **Step 1: Write the failing test**

```python
def test_process_step_relations_has_no_index_duplicating_the_primary_key():
    names = {i["name"] for i in inspect(db.engine).get_indexes("process_step_relations")}
    assert "process_step_relation_p_c_o_ix" not in names
```

- [ ] **Step 2: Run it; it fails**

- [ ] **Step 3: Implement.** Create the check constraint with `postgresql_not_valid=True` in `upgrade()`, then validate
  it with `ALTER TABLE process_steps VALIDATE CONSTRAINT …` (that takes a weaker lock than validating on creation).
  Remove the `create_index`/`drop_index` of `process_step_relation_p_c_o_ix` and the model's `Index`. The test database
  is built from migrations (`run_migrations`), so the test sees the change.

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel/test_branching_db.py -q` **and**
  `uv run alembic -c orchestrator/core/migrations/alembic.ini heads` (one head); **both pass**

- [ ] **Step 5: Commit**: "Add the fork step check constraint without a full-table lock and drop a duplicate index"

---

### Task 10: Abort stops queued branches

Topic 6.

**Files:**
- Modify: `orchestrator/core/beta/parallel/executor.py` (`run_branch`, `_join`)
- Test: `test/integration_tests/beta/parallel/test_executor.py`

**Interfaces:**
- Consumes: `run_branch` (Tasks 4, 5).

- [ ] **Step 1: Write the failing test**

```python
def test_branch_task_after_abort_runs_nothing():  # Review focus 4
    # dispatch, abort through abort_process, then deliver both tasks → no branch step rows, no continuation
def test_running_branch_stops_at_its_next_step_after_abort(): ...
```

- [ ] **Step 2: Run it; it fails**

- [ ] **Step 3: Implement.** `run_branch` checks the process row (`aborted` or `completed` → return) when it starts,
  and between steps, together with the pause check. `_join` does nothing for an aborted process.

- [ ] **Step 4: Run** `uv run pytest test/integration_tests/beta/parallel -q`; **it passes**

- [ ] **Step 5: Commit**: "Stop branch tasks of an aborted process"

---

### Task 11: Redact callback tokens in `child_steps`

Topic 6 (Greptile, security P2).

**Files:**
- Modify: `orchestrator/core/utils/enrich_process.py` (`enrich_step_details`: pass `callback_tokens` into the
  `child_steps` recursion)
- Test: `test/unit_tests/utils/test_enrich_process.py`

- [ ] **Step 1: Write the failing test**: a fork step whose child step state holds a known token in a non-standard
  key (`"vendor_url": f"https://vendor.example/hook?token={token}"`); `enrich_step_details(fork, None,
  callback_tokens=frozenset({token}))` must not contain the token anywhere in `child_steps`.
- [ ] **Step 2: Run it; it fails**
- [ ] **Step 3: Implement** the one-line change.
- [ ] **Step 4: Run** `uv run pytest test/unit_tests/utils/test_enrich_process.py -q`; **it passes**
- [ ] **Step 5: Commit**: "Redact callback tokens in the child steps of a fork step"

---

### Task 12: Documentation, PR description and design doc

**Files:**
- Modify: `docs/architecture/application/workflow.md` (Parallel Steps)
- Modify: `docs/designs/parallel-workflow-execution.md` (sections 4.1, 4.3, 4.4, 4.7)
- Modify: the docstrings of `parallel()` and `map_parallel()` in `dsl.py` (they still say "access branch data via
  `fork_step.child_steps`", which is `lazy="raise"`)

Content:

- **Status:** `awaiting_branches`: what it means, and that resume refuses it.
- **Marker rows:** Start, Done, Paused, Resumed. What each holds, and that `seed_state` on Start holds the full input.
- **Pause:** a branch stops at its next step; unpause continues it. A step in progress always finishes.
- **Celery:** do **not** enable `acks_late` for `tasks.execute_parallel_branch_*`. A redelivered task for an
  unfinished branch runs it twice, and that is only detected afterwards. Redis redelivers fetched but unstarted tasks
  after `visibility_timeout`; use `worker_prefetch_multiplier=1` for long queues.
- **Known limitations:**
  - a branch whose worker died leaves the process in `awaiting_branches`; abort is the only way out (operator recovery
    follows via orchestrator-shell);
  - nested parallel steps and `inputstep`/`retrystep`/`callback_step` in branches are rejected;
  - item keys can overwrite engine keys in `map_parallel`.
- **Release-note items** (into the PR description, under "Other noteworthy changes"):
  - review B2: hand-built steps are rejected;
  - review B3: wrapped steps keep their auth callbacks;
  - the step group pause fix;
  - the new process status;
  - the migration's constraint, now added `NOT VALID`.
- Update the PR description's first paragraph (no `|` operator, no dict syntax; review F9) with
  `gh pr edit 1444 --body-file …`, keeping its existing sections.

- [ ] **Step 1: Make the changes**, then label every touched section according to the Diátaxis rules.
- [ ] **Step 2: Run** `DIATAXIS_VERBOSITY=2 uv run python scripts/check_diataxis.py <touched docs>` (0 FAIL) **and**
  `NO_MKDOCS_2_WARNING=1 uv run mkdocs build --strict`. Expected: no warnings except a local cairosvg crash.
- [ ] **Step 3: Commit**: "Document awaiting_branches, branch marker rows, pause and acks_late for parallel steps"

---

### Task 13: Follow-up issues

Create the issues for the postponed groups in the design-choices doc. Each is labelled `kind/feature` or `kind/bug`,
linked to epic #870, and refers to the doc section and review IDs:

1. Branch table with a claim (2C), with operator recovery of a single branch via orchestrator-shell.
2. Remove the Waiting/Suspend/AwaitingCallback handling for branches.
3. Support nested parallel steps and wrappers.
4. Branch step logging that matches the main log.
5. API and UI: branch rows in the top-level list, `state_delta`, `branch_index`, GraphQL flag, N+1.
6. Smaller items: `map_parallel` item validation, `CELERY_TARGET_QUEUES`, `retry_auth_callback` for `map_parallel`,
   code cleanups.
7. "Max recursion", as listed.

Add the failure-mode items to #1780 as a checklist.

- [ ] **Step 1: Draft every issue body in one local file, and show it to the user before creating anything.**
- [ ] **Step 2: After approval, create them with `gh issue create`, and update #1780 with `gh issue edit`.**

---

## Self-review notes

- **Spec coverage:**
  - Topic 1a → Task 3, 4; 1b → Task 6; 1c → Task 12 (documented).
  - Topic 2A → Task 4, 5; topic 3 → Task 4.
  - Topic 4a B → Task 8; sub-choice → Task 7; the required fixes → Task 1, 8.
  - Topic 5 → Task 12; topic 6 → Task 5 (commit), 9, 10, 11.
  - Nesting and step types → Task 2. Postponed → Task 13.
- **Order:** Task 1 and 2 are independent of the rest. Tasks 3 → 4 → 5 → 6 → 8 build on each other; 7 needs 1;
  9, 10 and 11 can run after 5. Task 12 comes last but one, and Task 13 last.
- **Open for the implementer:**
  - where the parent's lock in Task 6 sits exactly, decided by the tests;
  - how `_recoverwf` treats a paused step group row (Task 7).
