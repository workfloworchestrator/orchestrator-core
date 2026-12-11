---
# tutorial | how-to | reference | explanation | mixed
diataxis: mixed
reviewed: false
---

# Review of the parallel steps branch
<!-- diataxis: mixed -->

- **Branch:** `parallel-step-design` (PR [#1444](https://github.com/workfloworchestrator/orchestrator-core/pull/1444)),
  compared with `main`.
- **Scope:** the changes under `orchestrator/core`. The test suite was not reviewed.
- **History:** the review was done on `c0639429` (7 December 2026) and triaged on `760ad8e9` (8 December 2026). This
  document merges the review and its triage. Every finding was checked again on `8aee5297` (11 December 2026); findings
  that were resolved by then are left out.
- **Decisions:** what to fix in this PR and what to postpone is worked out in
  [Parallel steps: design choices before merging](20261211-parallel-steps-design-choices.md). The
  [Disposition](#disposition) section below links each finding to it.

## Terminology
<!-- diataxis: reference -->

"Row" always means a row in one of the tables below. The full description is in the
[terminology section of the design choices](20261211-parallel-steps-design-choices.md#terminology-which-table-holds-what).

- **process row:** the row of a process in `processes` (`ProcessTable`). Its `last_status` is the process status.
- **fork row:** the step row of a parallel step in `process_steps` (`ProcessStepTable`), with `branch_kind`,
  `branch_count` and `branches_completed` set.
- **branch step row:** the row in `process_steps` that one step inside a branch writes, named like
  `[Branch 0] Provision port`.
- **relation row:** the row in `process_step_relations` (`ProcessStepRelationTable`) that links a fork row to a branch
  step row.
- **main log:** the rows in `process_steps` of a process that no relation row points to. `_recoverwf` counts these to
  decide which workflow step runs next.

## How the findings were verified
<!-- diataxis: reference -->

- **Reading:** both design documents, all changed files under `orchestrator/core`, and the unchanged code that calls
  them.
- **Runs on `8aee5297`:** repro tests through the real step logging and recovery (`safe_logstep`, `load_process`,
  real commits), with every thread and database scope on its own connection, as in production.
- **Celery was emulated:** a fake task records each branch task instead of sending it, and the test then calls the
  function the Celery task calls (`executor.run_branch`). No broker or workers were used, so an ordering that a repro
  forces shows that the ordering is possible and unguarded, not how often it happens.
- **Pause** was simulated by setting `engine_settings.global_lock`, or by patching the lookup of it.
- **Not measured:** the migration lock and the extra queries (B4, B5).

"Confirmed by a run" means that a repro on `8aee5297` showed the behaviour.

## Findings
<!-- diataxis: reference -->

### Changes to existing behaviour
<!-- diataxis: reference -->

These affect workflows that don't use parallel steps.

| ID | Change | Who notices | How established |
|---|---|---|---|
| **B1** | **Pause no longer stops the step loop.** `_exec_steps` in `workflow.py` is now a `reduce` over `_exec_step`, which returns the unchanged process when the engine is paused. The `reduce` then calls `_exec_step` for every remaining step, so each one checks the lock and logs "Not executing Step". If the engine is started again while that loop runs, the later steps run on the state from before the paused step. In the repro, steps 1 and 2 hit the lock, then the lock was released: steps 3 and 4 ran, steps 1 and 2 never did. On `main` the loop returns at the first paused step. | Every workflow that runs while the engine is paused | Run |
| **B2** | **Hand-built steps are rejected.** The runtime-checkable `Step` protocol has three new members (`branching`, `sub_steps`, `is_callback_step`). A step that sets the attributes itself, without `make_step_function`, now fails `isinstance(x, Step)`, so `>>` and `workflow()` reject it. It worked on `main`. | Downstream code with hand-built steps, or plain mocks used as steps | Run |
| **B3** | **Wrapped steps keep their auth callbacks.** `conditional`, `steplens` and `focussteps` now copy `retry_auth_callback` and `resume_auth_callback` (`_rewrap_step` in `workflow.py`); on `main` they dropped them. `get_auth_callbacks` takes the last callback that is set, so the effective callback of existing workflows can become stricter or looser. | Workflows that wrap steps with these callbacks | Reading |
| **B4** | **Process loading does more work for every process.** Two extra queries in `_get_process` and `get_process_async` (`process_steps_loader` loads the relation rows), one extra query per `load_process` (to find the branch step rows to exclude), and one subquery for every logged step (`_get_current_step_to_update` excludes branch step rows) in `services/processes.py`. | All workflows: slower step logging and process loading | Reading |
| **B5** | **The migration validates a new check constraint on `process_steps`** (`branch_kind` and `branch_count` set together). PostgreSQL scans every row while it holds the lock. | Large deployments, during the upgrade | Reading |
| **B6** | **Every step in the REST and GraphQL API gains** `branch_count`, `branch_kind`, `branches_completed` and `child_steps`. The change is additive. | Clients with strict schemas | Reading |

### Parallel steps: confirmed by a run
<!-- diataxis: reference -->

All on the worker executor, the only executor that runs parallel steps since `8aee5297`.

| ID | Finding |
|---|---|
| **P1** | **A resume while the branches still run starts them all again.** While branches run, the process row has `last_status = 'waiting'`, which `task_resume_workflows` (hourly), the resume endpoint and the bulk resume all accept. In the repro, a resume while both branch tasks were still queued created a second fork row and sent both branches again (4 branch tasks in total). Both joins then resumed the parent, and the resume skipped the step after the group. |
| **P2** | **Branches that finish before the parent has saved its `Waiting` result leave the process stuck.** The join resolves the fork row and asks to resume, but the process row is still `running`, so the resume is refused ("Process has incorrect status to resume: running"). The parent then overwrites the resolved fork row with `status = 'waiting'`. All branches are done, the process stays `waiting`, and only a resume (which runs every branch again, see P1) moves it. The repro forced this ordering; it does not show how often it happens. |
| **P3** | **If sending the branch tasks fails, a retry skips the parallel step.** `create_fork_step` in `beta/parallel/branching.py` inserts the fork row with `status = 'success'` before any task is sent. With the broker unreachable, the repro left that fork row plus a separate failed step row; `_recoverwf` counts the fork row as done, so the retry continued with the step after the group. |
| **P4** | **A branch task that is delivered twice completes the group early.** `_atomic_increment_completed` in `beta/parallel/executor.py` counts deliveries, not distinct branches. Delivering branch 0 twice set the fork row to `branches_completed = 2` of 2, resolved it as success and resumed the parent, while branch 1 never ran. Greptile raised the same issue. |
| **P5** | **`map_parallel` item data ends up in the main workflow state.** `_resolve_fork_step` writes the `initial_state` of the last branch task onto the fork row's `state`. For `map_parallel` that is the parent state merged with the item, so the parent resumes with `item`, `item_index` (or the keys of a dict item) and `__last_step_started_at` of whichever branch finished last. |
| **P6** | **A pause during a branch skips the rest of that branch.** A branch step that pauses the engine is logged, and the remaining steps of the branch return without running (B1) and without a branch step row. The branch task still counts the branch as completed, the fork row resolves as `success` and the join resumes the parent, so the workflow continues after the group without those steps. |
| **P7** | **After a `Waiting` outcome, a retry runs the successful branches again.** `create_fork_step` only copies relation rows from an earlier fork row with `status = 'failed'`. In the repro, a group with one successful branch and one `retrystep` that waits ran the successful step again on retry, and left two fork rows with status `waiting`. The design document and the architecture docs now describe this as known behaviour. |
| **P8** | **A nested parallel step lets the workflow continue while the outer group is unfinished.** Branch 0 of the outer group stops with `Waiting` at the inner parallel step, so the outer fork row resolves as `waiting`. The inner group's join then resumes the whole process. Because the inner fork row counts as a main-log row, `_recoverwf` treats the outer group as done, and the step after it ran. The outer branch 0 never finishes. |
| **P9** | **Every branch step logs a warning.** `make_branch_dblogstep` in `branching.py` calls `commit()` while commits are disabled, so each branch step row produces "Code wrapped in transactional() tried to issue a `COMMIT`". Two branch steps gave two warnings. The commit does nothing: the surrounding transaction commits. |

### Parallel steps: found by reading
<!-- diataxis: reference -->

| ID | Finding |
|---|---|
| **F1** | **A worker crash before the join leaves the process waiting forever.** If a worker dies after its branch step rows are committed but before the increment, or a branch task fails before its `try` (`_resolve_branch_from_db` or `make_branch_dblogstep` raise: workflow or group not found, branch index out of range), the counter never reaches `branch_count`. Nothing detects or logs it. A test documents the current behaviour. |
| **F2** | **Branch task errors outside step execution are swallowed.** `_run_parallel_branch` in `services/tasks.py` logs "Parallel branch failed" and returns. The process row stays `waiting`, and nothing in the database shows why. |
| **F3** | **A parallel step inside a `map_parallel` template can inherit another item's branches on retry.** `create_fork_step` finds the earlier failed fork row by process, name and `branch_kind` only, and every item creates a fork row with the same name. A strict xfail test documents it. |
| **F4** | **Branch validation checks only top-level steps.** `make_parallel_step` in `beta/parallel/dsl.py` does not look inside step groups or wrappers, so an inputstep or callback step hidden deeper in a branch is missed. `map_parallel` validates nothing. |
| **F5** | **The fork row looks finished from the moment it is created.** `create_fork_step` sets `started_at` and `completed_at` to the same time, so the API shows the group as finished, with a duration of zero, while branches still run. |
| **F6** | **The API cannot show branches as a tree.** `enrich_step_details` in `utils/enrich_process.py` does not include the `branch_index` of a relation row in `child_steps`, and `child_step_relations` in `db/models.py` orders by `order_id` only, so the steps of different branches are interleaved. |
| **F7** | **GraphQL uses one query-wide flag for `child_steps`.** `_is_child_steps_selected` in `graphql/resolvers/process.py` is true if any part of the query selects `childSteps`. A query that also loads steps elsewhere without the relation rows would fail there. |
| **F8** | **Branch tasks ignore `CELERY_TARGET_QUEUES`.** The parent runs on the queue configured for the workflow's target; `dispatch_branches` in `executor.py` sends its branches to `PARALLEL_BRANCH_QUEUE` or `PARALLEL_BRANCH_WORKFLOW_QUEUE` instead. |
| **F9** | **The PR description is out of date.** Its first paragraph still mentions the `\|` operator and the dict syntax. |

### What could be simplified
<!-- diataxis: reference -->

| ID | Simplification | Fixes |
|---|---|---|
| **S1** | Remove the `commit()` call in `make_branch_dblogstep` (`branching.py`). | P9 |
| **S2** | Let the join write the parent's own state on the fork row, instead of the state of one branch task. | P5 |
| **S3** | Load the relation rows only when branch steps are requested, instead of in every `_get_process` and `get_process_async`. | Part of B4 |
| **S4** | Drop the unique index `process_step_relation_p_c_o_ix` (`db/models.py` and the migration). It has the same three columns as the primary key of `process_step_relations`. | |
| **S5** | Drop the state keys `__parallel_waiting` and `__fork_step_id`, set in `dispatch_branches` (`executor.py`). Nothing reads them. | |
| **S6** | Decide what `seed_state` on the relation rows is for. It is written, but no code reads it. | |
| **S7** | Collect the join of `run_branch` (`executor.py`) in one function: the increment, the update of the fork row and the transaction now sit inline. | |
| **S8** | Replace the import of `_STATUSES` in `branching.py`: `_latest_branch_results` can call `Process.from_status`. | |
| **S9** | Optional: the two identical Celery branch tasks and their two queue settings could become one task with a queue argument. This departs from the existing queue-routing convention. | |

## Disposition
<!-- diataxis: reference -->

Topics refer to [Parallel steps: design choices before merging](20261211-parallel-steps-design-choices.md).

| Finding | Disposition |
|---|---|
| B1, P6 | **This PR**, decided: pausing must work. Options in topic 4. |
| P1, P2, P3, F5 | **This PR**, decided: no resume while branches run. Options in topic 1. Creating the fork row in a status that is not counted as done fixes P3 and F5 as well. |
| P4 | **This PR**, decided: derive the completed branches from the branch step rows (topic 2), and no `acks_late` for branch tasks (topic 5). |
| P5, S2, S5, S6 | **This PR**, decided: use `seed_state` (topic 3). |
| B5, S4, P9, S1 | **Choice pending** (topic 6): small items that can be done now or later. |
| S7 | Do it with topic 2, which rewrites the join. |
| P7, F4 | **Follow-up issue**, decided: no support for `inputstep`, `retrystep` and `callback_step` in branches, nor for their states. |
| P8, F3 | **Follow-up issue**, decided: nested parallel steps. |
| F1, F2 | **#1780** (failure modes and recovery). |
| B4, S3, F6, F7 | **Follow-up issue** for the API and UI. Measure B4 first with the CodSpeed benchmarks. |
| F8, S8, S9 | **Follow-up issue** for smaller items. S9: no action recommended. |
| B2, B3 | **Release notes.** The release notes are generated from the merged pull requests, so describe both in the PR description; B3 is already there. |
| B6 | No action: additive, and already in the PR description. |
| F9 | Update the PR description before merging. |

## Repro files
<!-- diataxis: how-to -->

The repro files are in `/tmp/opencode/parallel-review-repros/8aee5297/` on the machine where the review ran. They are
not part of the test suite, and they assert the problem, so a passing test means the problem is still present.

To run a test file, copy it into `test/integration_tests/beta/parallel/` together with `test_zz_repro_parallel.py`,
whose helpers the others import, run it with `uv run pytest <file> -p no:randomly -s`, and remove the copies
afterwards. The two `repro_*.py` scripts need no database; run them with `uv run python <file>`.

| File | Findings |
|---|---|
| `test_zz_repro_parallel.py` | P2 (`test_6`), P3 (`test_5`), P4 (`test_4`), P5 (`test_7`). `test_1`, `test_2` and `test_8` use the thread pool and fail since `8aee5297`; `test_3` (P2 of the original review, fixed by `e3fa854f`) fails because the problem is gone. |
| `test_zz_repro_worker_ports.py` | P6, P7, P8, P9: the worker-executor versions of the thread-pool tests. |
| `test_zz_repro_resume_task.py` | P1. |
| `repro_pause_race.py` | B1. |
| `repro_handbuilt_step.py` | B2. |
