---
# tutorial | how-to | reference | explanation | mixed
diataxis: mixed
reviewed: false
---

# Parallel steps: design choices before merging
<!-- diataxis: mixed -->

Branch `parallel-step-design` (PR [#1444](https://github.com/workfloworchestrator/orchestrator-core/pull/1444)), at
`8aee5297`. Target: merge and release 5.8.0a1.

This document collects the decisions that were needed before the implementation plan could be written. They were
made on 14 December 2026; see [Decisions](#decisions). The topics below keep the options that were considered, with a
**Decided** line per topic. It combines:

- the review comments on PR #1444 (the review pass on `128fc5ee`, and the Greptile security findings);
- [Review of the parallel steps branch](20261208-parallel-steps-review.md), which merges the review document and its
  triage. Its finding IDs (B1, P1, …) are used below.

Each topic lists the options and what each one implies. **Suggested** marks the preference before the decision;
**Decided** marks the choice.

## Terminology: which table holds what
<!-- diataxis: reference -->

"Row" in this document always means a row in one of these three tables. All three exist on this branch; migration
`18a7c2676fd3` adds `process_step_relations` and the `branch_*` columns.

| Term | Table (ORM class) | What it is |
|---|---|---|
| **process row** | `processes` (`ProcessTable`) | One row per process. Its `last_status` column (values of `ProcessStatus`: `running`, `waiting`, `failed`, …) is what the API shows as the process status and what every resume path checks. `last_step` names the last step. |
| **step row** | `process_steps` (`ProcessStepTable`) | One row per logged step of a process, linked by `pid`. Columns include `name`, `status` (values of `StepStatus`: `success`, `waiting`, `failed`, `complete`, …), `state` (JSONB), `started_at`, `completed_at`. A normal workflow writes one step row per step it runs; this is the process log that the UI shows. |
| **fork row** | `process_steps` | The step row of a parallel step. It is an ordinary step row with three extra columns set: `branch_kind` (`parallel` or `map_parallel`), `branch_count` (number of branches) and `branches_completed` (the counter the last branch uses to detect that it is last). `create_fork_step` in `beta/parallel/branching.py` inserts it. Ordinary step rows have `branch_kind` and `branch_count` NULL. |
| **branch step row** | `process_steps` | The step row written by one step *inside* a branch. Same table, same `pid` as the process, no `branch_*` columns. Its `name` is prefixed with the branch, for example `[Branch 0] Provision port`. `make_branch_dblogstep` in `branching.py` writes it. |
| **relation row** | `process_step_relations` (`ProcessStepRelationTable`) | Links a fork row to one of its branch step rows. Columns: `parent_step_id` (the fork row), `child_step_id` (the branch step row), `branch_index` (which branch), `order_id` (position within the branch; the highest is the latest attempt) and `seed_state` (JSONB, see topic 3). `make_branch_dblogstep` writes one per branch step row. |
| **main log** | `process_steps` | The step rows of a process that no relation row points to as `child_step_id`, so ordinary step rows plus fork rows. `load_process` and `_recoverwf` (`services/processes.py`) count only these to decide which workflow step comes next. |

So "a branch step writes a row" means: each step that runs inside a branch inserts **one branch step row in
`process_steps` plus one relation row in `process_step_relations`** that points from the fork row to it. A branch of
three steps therefore leaves three branch step rows and three relation rows behind. None of them is in the main log.

## Decisions
<!-- diataxis: reference -->

**Requirements set before the topics were discussed:**

1. Use `seed_state` on `process_step_relations`, unless it is hard to give it a clear meaning (topic 3).
2. A process must not be resumed while its branches are still running (topic 1).
3. Derive the number of completed branches from the branch step rows instead of the `branches_completed` counter on
   the fork row, so that a branch task delivered twice is not counted twice (topic 2).
4. Pausing and unpausing the engine while parallel workflows run must work (topic 4).
5. Branch tasks must not use `acks_late` (topic 5).

**Decided per topic (14 December 2026):**

| Topic | Decision |
|---|---|
| 1a. Process status while branches run | **B:** a new process status `awaiting_branches`. No resume path accepts it. |
| 1b. Ordering between the parent and the join | **ii:** the parent and the join both check under the fork row lock. Whichever comes last continues the workflow. |
| 1c. A branch that is "running" but not actually running | **Abort only** for 5.8.0a1, documented as a known limitation. Operator recovery comes later, through `orchestrator-shell` (see the direction below). |
| 2. Branch bookkeeping | **2A:** `[Branch i] Start` and `[Branch i] Done` marker rows, shown as normal rows in `child_steps`. The join counts finished branches under the fork row lock and writes `branches_completed`, which is kept. 2C is recorded as the follow-up for stronger guarantees. |
| 3. `seed_state` | The complete input of a branch for both `parallel()` and `map_parallel()`, stored on the relation row of the Start row. Branch tasks carry only ids. A retry builds the seed fresh from the state of that attempt. |
| 4a. What a pause means for running branches | **B with 2A marker rows:** a branch stops at its next step and writes a `[Branch i] Paused` row; unpause writes `[Branch i] Resumed` rows under the fork row lock and sends those branches again. |
| 4a, sub-choice | **Fix step groups on the main path too:** a pause inside a step group stops it at its next sub-step, and unpause continues from there. |
| 5. `acks_late` | **C: documentation only.** |
| 6. Small items | **All five** in this PR. |

**Also decided, from the postponed list:**

- **Nested parallel steps are rejected at definition time.** `make_workflow` raises `ValueError` for a parallel step
  inside a branch or a step group, and `steplens`/`focussteps` raise for a parallel step. A parallel step wrapped
  directly by `conditional` stays allowed. Supporting nesting is a follow-up.
- **`inputstep`, `retrystep` and `callback_step` are rejected anywhere inside a branch**, for both `parallel()` and
  `map_parallel()`, through the step tree walk. Removing the handling of their states is the follow-up.
- **"Max recursion"** stays in the postponed list as it is.

**Direction for stuck work:**

- [#1014](https://github.com/workfloworchestrator/orchestrator-core/issues/1014) ("Implement state machine and add
  PAUSED state") will make an engine pause move running workflows into a new `PAUSED` status, and unpause restart only
  `PAUSED` workflows. `RUNNING` then means that a worker holds the workflow.
- A workflow stuck in `RUNNING` because its worker died is recovered by an operator, through a new action in
  [orchestrator-shell](https://github.com/workfloworchestrator/orchestrator-shell). The operator checks that the
  worker is really gone and consciously overrides the status. There is no automatic expiry.
- Parallel branches follow the same rules. 2A can't mark a branch as held by a worker, so recovering a single branch
  needs 2C; see [Follow-up: branch table](#follow-up-branch-table-2c).

## Current behaviour, for reference
<!-- diataxis: explanation -->

On the worker executor (the only executor that supports parallel steps since `8aee5297`):

1. The parallel step inserts a **fork row** in `process_steps` with `status = 'success'`, `branch_count = N` and
   `branches_completed = 0`, and commits it. Then it sends one Celery task per branch. The message carries the process
   id, branch index, fork step id, the full workflow state, the user and the seed.
2. The parallel step returns `Waiting`. The parent's step logger (`safe_logstep`) overwrites the fork row instead of
   inserting a new step row (the `__replace_last_state` key). So the fork row's `status` becomes `waiting`, and the
   process row's `last_status` becomes `waiting`.
3. Each branch task runs its steps. Every step inserts a branch step row and a relation row. Then the task increments
   `branches_completed` on the fork row with `UPDATE … RETURNING`.
4. The task that brings `branches_completed` to `branch_count` resolves the fork row: it sets its `status` and `state`
   from the worst branch.
   - If every branch succeeded, it resumes the parent.
   - Otherwise it records the outcome on the process row (since `e3fa854f`).

Several reviewed failures come from this flow:

| What goes wrong | Source |
|---|---|
| The process row sits in plain `waiting`, so the hourly `task_resume_workflows`, a manual retry or a bulk resume restarts the parallel step while its branches still run: every branch runs again and the step after the group can be skipped. | PR review (retry before branch 5); review P1 |
| If every branch finishes before the parent has logged `Waiting`, the join's resume is refused (`last_status` is still `running`). The parent then overwrites the already resolved fork row with `status = 'waiting'`, and the process stays stuck. | PR review (join race); review P2 |
| If sending the tasks fails, the fork row keeps `status = 'success'`, so `_recoverwf` counts the parallel step as done and a retry skips it. | PR review; review P3 |
| A redelivered branch task increments `branches_completed` again and can complete the group before every branch has run. | Greptile; PR review; review P4 |
| If writing a branch step row fails, `run_branch` still increments `branches_completed`, so the group can succeed with a branch missing. | PR review (join trusts logged rows) |
| Pausing the engine during a branch turns its remaining steps into no-ops (no branch step rows), and the group counts as successful. On the main path, the `_exec_steps` rewrite keeps checking the lock for every remaining step, and the later steps can run on an outdated state. | PR review; review B1, P6 |
| The join writes the task's state, including the `map_parallel` seed of the last branch, onto the fork row's `state`; the parent resumes with it. | PR review; review P5 |
| The full workflow state travels in every Celery message (Redis memory, persistence and monitoring), outside the database's access control. | Greptile |

---

## Topic 1: No resume while branches run
<!-- diataxis: explanation -->

**The question:** how does the system know that a process is waiting on its branches, and what stops every resume path
from restarting it?

These paths can resume a process today. All of them look at `processes.last_status`:

- the resume endpoint and the bulk resume (`can_be_resumed`);
- `task_resume_workflows` (hourly, picks up `last_status = 'waiting'`);
- `marshall_processes` on unpause (picks up `last_status = 'running'`);
- the join itself (through the RESUME executor, which also checks `can_be_resumed`).

### 1a. How "branches in flight" is represented
<!-- diataxis: explanation -->

| Option | What it means | Implications |
|---|---|---|
| **A. Process status `running`** | While branches run, the process row keeps `last_status = 'running'`. The fork row has a step status that `_recoverwf` does not count as done, such as `waiting`. | `can_be_resumed`, bulk resume and the hourly task already exclude `running`, so no API change and the UI shows the truth. **But** `marshall_processes` resumes every `running` process on unpause, so it needs a filter for processes with a fork row in flight; otherwise topic 4 breaks. `_update_process` sets `last_status` from the step result (`Waiting` gives `waiting`), so the fork step needs a special case there. |
| **B. New process status** (for example `awaiting_branches`, like `awaiting_callback`) | A dedicated `last_status` value that nothing resumes. | It is excluded from every resume path by construction, and the meaning is explicit in the UI and in filters. **But** `ProcessStatus` is a Strawberry enum, so the GraphQL schema gains a value: a stable API change that is hard to undo. orchestrator-ui-library needs to know the status, and so do status counts, `is_process_active` in the websocket module and process filters. No migration (`last_status` is a string column). |
| **C. Keep `waiting`, add a guard** | `last_status` stays `waiting`; one check refuses to resume while the latest fork row of the process is still in flight. | No API change. The guard must sit where every path passes: `resume_process` and `_celery_set_process_status_resumed`. The UI shows a retry button that returns 409. The hourly task keeps finding the process and logs a refusal every hour, unless its query also excludes it. The join passes the guard by resolving the fork row first. |

**Suggested:** A or C. A is the most truthful status; C has the smallest change to stable code. B gives the clearest
semantics but adds to the stable API for an alpha feature.

**Decided:** B, with the status `awaiting_branches`. The name mirrors `awaiting_callback` and doesn't say "parallel",
so loop steps (#1947) can reuse it. Option A was ruled out by the direction for stuck work: `running` means that a
worker holds the process, and none does while it waits on branches.

All options also fix "sending the tasks fails, retry skips the group": the fork row must be inserted with a `status`
that `_recoverwf` does not count as done (`waiting`, or whatever 1a uses) instead of `success`. That also fixes the zero
duration the API shows for a group that is still running (`started_at` and `completed_at` of the fork row are now both
set at insert).

### 1b. Ordering between the parent and the join
<!-- diataxis: explanation -->

The last branch can finish before the parent has committed the `Waiting` update of the fork row and of the process row.
Three ways to make this safe:

| Option | What it means | Implications |
|---|---|---|
| **i. Send after commit** | The branch tasks are sent only after the parent's update of the fork row and the process row is committed. For example, the `Waiting` result carries the tasks to send and `_exec_step` sends them after `dblogstep`. | It removes the race at the source. **But** the code that sends tasks moves into the engine (`workflow.py`, stable code), and a crash between the commit and sending leaves a fork row with no tasks (the same recovery problem as a crashed worker, #1780). |
| **ii. Both sides check under a row lock** ("signal through the DB", as suggested in review) | The parent and the join both lock the fork row (`SELECT … FOR UPDATE`). The parent sets "in flight" only if the fork row is not resolved yet. The join resolves only if the parent has set "in flight". Whichever comes last continues the workflow. | No sending moves into the engine and it is robust to any ordering. **But** the parent's step logger must learn about fork rows: it must not overwrite a resolved fork row, and it must continue when it finds one resolved. This is the most logic in `services/processes.py`. |
| **iii. Status set before sending** | `create_fork_step` sets the process row's `last_status` (1a) in the same transaction as inserting the fork row, before sending. The parent's step logger must not overwrite a fork row that the join already resolved. | Smallest change. **But** the parent's `_update_process` still runs afterwards and sets `last_status` from `Waiting`, which can overwrite a status the join just set, such as `resumed`. That needs its own guard, so in practice this becomes ii. |

**Suggested:** i if we accept a small engine change; ii otherwise.

**Decided:** ii. Sending the branch tasks stays in `beta/parallel`.

### 1c. Recovering a branch that is "running" but not actually running
<!-- diataxis: explanation -->

**The problem.** Topic 1 stops a resume from restarting branches that are still running. But nothing in the database
can tell a branch that is *slow* from a branch that is *lost*:

- **Slow:** a branch is in a step that takes an hour, for example while it waits on an external API. Its worker is
  alive and will report.
- **Lost:** its task will never report, because:
  - the worker died during the branch (OOM, a deploy, a node failure). With `acks_late` off (topic 5), the task was
    acknowledged before it ran, so the broker does not deliver it again;
  - the task failed before it ran any step, for example because the workflow or group was not found on that worker
    (review F1, F2);
  - sending stopped partway: three of ten branch tasks were sent, then the broker went down.

In both cases the fork row is unresolved and no new branch step row has been written for a while.

**Example.** A `map_parallel` over 10 ports. The worker that runs port 7 is OOM-killed in that branch's second step.
The other nine branches finish, and the fork shows 9 of 10, so the join never runs. With the guard, a retry is refused
and the hourly resume skips the process. Both are what the guard is for. The only way out is to abort, which ends the
process, so a new process provisions all ten ports again.

Today, without the guard, the hourly `task_resume_workflows` "recovers" such a process: it runs the parallel step again
in a new fork row and sends *every* branch again, because only failed forks are inherited from. That is wrong, but the
process does move.

**This is the same problem as a normal workflow stuck in `RUNNING`.** Today an engine pause and unpause resumes every
`RUNNING` process, whether a worker still holds it or not. #1014 makes this explicit, and an operator recovers stuck
work by hand (see the direction for stuck work in [Decisions](#decisions)).

| Option | Implications |
|---|---|
| **Abort only** (until operator recovery exists) | Simple. An operator must abort and restart the whole workflow. |
| **Retry allowed after inactivity** | The guard lets a resume through when no branch step row was written for the fork for N minutes (a setting). A slow branch runs twice when N is shorter than its slowest step; no N fits every workflow. |
| **Force flag on the resume endpoint** | An explicit operator action, with an API change. It can't act on a single branch. |

**Suggested:** abort only for the alpha, and document it as a known limitation. Pair it with "abort stops queued
branches" (topic 6).

**Decided:** abort only, documented. Operator recovery comes later as an action in `orchestrator-shell`, which is a
separate repository. Recovering a single branch (send it again, or fail it so that a normal retry inherits the others)
needs the per-branch status of 2C.

---

## Topic 2: Completed branches derived from the branch step rows
<!-- diataxis: explanation -->

**The question:** what marks a branch as finished, and how does the join resolve the fork row exactly once?

Today the join reads the `branches_completed` counter on the fork row. The requirement is to derive it from the branch
step rows instead. Counting distinct `branch_index` values in `process_step_relations` for the fork row is not enough:
a branch of three steps writes its first relation row after step 1, long before it is finished. The join needs an
explicit end marker per branch.

| Option | What it means | Implications |
|---|---|---|
| **A. Start and Done step rows per branch** | When the tasks are sent, every branch gets a branch step row named `[Branch i] Start` (status `success`) with a relation row (`order_id` 0) that holds the branch's `seed_state`. When the branch ends successfully, it writes a branch step row `[Branch i] Done` (status `complete`) plus its relation row, like `Start` and `Done` in the main log. A failing branch ends on its failed branch step row. A branch is finished when its latest relation row (highest `order_id`) points to a step row with status `complete` or `failed`. | It follows the existing log model and needs no schema change. It also fixes "a branch whose last step was skipped runs again on retry", because the Done row is what counts. **But** two extra branch step rows per branch appear in `child_steps` in the API and UI, and the UI must hide them or show them as markers. A unique constraint on `process_step_relations (parent_step_id, branch_index, order_id)` only *detects* two workers on one branch, after both have run a step: a branch step row is written after its step has run. Nothing records that a worker holds a branch. |
| **B. Infer from the number of branch step rows** | A branch is finished when its latest branch step row failed, or when its number of relation rows equals the length of the branch's step list. | No extra rows. **But** it is fragile: step groups and `conditional` change how many step rows a step writes, and a redelivered branch that runs again adds rows. |
| **C. One row per branch in a new table** (for example `process_step_branches` with `fork_step_id, branch_index, status, seed_state, started_at, completed_at`) | Status `pending` is set for every branch when the tasks are sent. A task claims its branch by changing `pending` to `running` in a single `UPDATE … RETURNING`; a redelivery that loses the claim exits. The branch ends as `success` or `failed`. Branch step rows and relation rows are still written as today. | It is the cleanest model: an idempotent claim, `seed_state` on the branch it belongs to, and a natural basis for pause and crash recovery later (topic 4B, #1780). **But** it is a larger schema change (still possible, the migration is unreleased). It doesn't literally "derive from the branch step rows", and `process_step_relations.seed_state` becomes redundant. |

Independent of the option:

- **Resolve exactly once.** The join locks the fork row with `SELECT … FOR UPDATE`, counts finished branches, and
  changes the fork row's `status` from "in flight" to resolved only if it is still in flight. Only the transaction that
  makes that change resumes the parent or records the outcome on the process row (as Greptile suggested).
- **Writing a branch step row fails.** A branch whose branch step row could not be written must count as failed, not
  finished.
- **The `branches_completed` column on `process_steps`.** Either drop it (the migration is unreleased) and derive the
  value in the API, or keep it as a value the join writes under the lock. Keeping it avoids a query per fork row in the
  API.

**Suggested:** A for this PR, because it fits the requirement and the existing model. C is the better long-term base
if branch-level pause or crash recovery is expected soon.

**Decided:** A. The marker rows are normal branch step rows in `child_steps`, with no special importance. The
`branches_completed` column is kept, and only the join writes it, under the fork row lock. C is recorded below as the
follow-up for the guarantees that A can't give.

### Follow-up: branch table (2C)
<!-- diataxis: explanation -->

What 2A leaves open, and what a branch table with a claim would add later:

| Guarantee | 2A (this PR) | 2C (follow-up) |
|---|---|---|
| A redelivered task for a *finished* branch doesn't run or count again | Yes: the task checks whether its branch is finished, and the count is per branch. | Yes: the claim fails. |
| Two workers never run one *unfinished* branch at the same time | No. Detected afterwards at best (unique constraint). It happens through Redis redelivery after `visibility_timeout`, or `acks_late` enabled by the application (topic 5 is documentation only). | Yes: only one `pending` → `running` claim can win. |
| An operator can see which branches a worker holds, and recover one | No. A slow branch looks the same as a lost one. | Yes: branches with status `running`, with `started_at` and optionally the worker and task id. |
| Pause per branch | Yes, through `Paused` and `Resumed` rows under the fork row lock. | Yes, through a `paused` status on the branch row. |

Because database schema can't be beta, the branch table is stable from the moment it ships. Design it generically,
so loop steps (#1947) can use it as well. Moving from 2A to 2C later is a migration of released data: the marker rows
stay as history, and new forks use the table.

---

## Topic 3: Use `seed_state`
<!-- diataxis: explanation -->

**What it is:** the JSONB column `seed_state` on `process_step_relations`. It holds the per-branch input of a
`map_parallel` branch: the item itself when it is a dict, otherwise `{"item": …, "item_index": …}`. For `parallel()`
it is NULL. Today `make_branch_dblogstep` writes it on the first relation row of each branch (`order_id` 0), and
`create_fork_step` copies it when a retry inherits a branch, but no code reads it. The docstring says it was meant "so
the join can strip seed keys from branch results".

**Decided:** `seed_state` holds the *complete* input of a branch, for both functions:

- `parallel()`: the process state when the parallel step starts;
- `map_parallel()`: that state merged with the item.

It lives on the relation row of the `[Branch i] Start` row, which is written before the branch task is sent. A branch
task carries only the fork step id and the branch index. A retry creates a new fork row and builds the seeds fresh from
the state of that attempt, like a normal step that is retried; inherited branches keep their own rows.

What that implies:

- **Storage.** The state is stored once per branch, plus once on the fork row. For example, 1,000 items with a 100 KB
  state is about 100 MB per fork. This is the accepted cost of a robust, secure and predictable approach; a more
  efficient storage can come later.
- **Predictable.** Each branch's first step gets its input back from the database as JSON, like steps in the main flow.
  That fixes the "live objects" part of
  [r4853580716](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580716) for the
  first step of a branch. The input of every branch stays visible afterwards.
- **Secure.** The state is no longer in Redis messages. In the database it is no more exposed than today, since step
  rows already hold the state. The callback-token redaction (topic 6) covers the Start row like any other row.
- **Not solved by this:** item keys can still overwrite engine keys such as `process_id` in `map_parallel()`. That
  stays postponed.

The rest of this topic is the analysis from before the decision.

**Uses that make sense of it:**

1. **Celery messages carry only ids.** The branch task reads the parent state from the fork row's `state` and its seed
   from the relation row. This fixes the Greptile finding about state in the broker, and shrinks the messages.
2. **The join stops leaking the seed.** It writes the parent state from the fork row's `state` (without the
   `__parallel_waiting` and `__fork_step_id` keys, which nothing reads) instead of the state of the last branch.
   Stripping seed keys is then unnecessary.
3. **Retries reuse the stored seed**, so a branch keeps its input even if the item list would be computed differently.
   Inheriting a seed is already done.
4. **The API and UI can show which item a branch handles.**

**Where it lives depends on topic 2:**

| Topic 2 choice | Where the seed lives | Implications |
|---|---|---|
| A (Start and Done step rows) | On the relation row of the `[Branch i] Start` branch step row, written when the tasks are sent. | Uses the existing column as intended. |
| B (inferred) | Only on the relation row of the first real branch step row, which exists only after the branch ran. | The message must still carry the seed, so use 1 is lost and the column stays write-only. Then drop it. |
| C (branch table) | On the branch's row in the new table. | Drop `process_step_relations.seed_state`. |

A side issue: the fork row's `state` is the parent's whole state, which can be large. Reading it once per branch task
is a database read instead of a broker copy, so it is no worse than today.

---

## Topic 4: Pause and unpause while parallel workflows run
<!-- diataxis: explanation -->

The engine is paused through `engine_settings.global_lock`. `_exec_step` checks it before each step;
`marshall_processes` resumes every process row with `last_status = 'running'` when the lock is released.

**Required whatever the option** (these are regressions or wrong outcomes):

- `_exec_steps` must stop at the first paused step again, as on `main`.
- A paused branch must never count as successful.

### 4a. What a pause means for running branches
<!-- diataxis: explanation -->

| Option | What it means | Implications |
|---|---|---|
| **A. Pause at top-level steps only** | Branches that have started, and step groups, run to completion. The parent stops at its next top-level step; unpause resumes it. Branch execution does not check the lock. | Small, and no new state. A pause during a long `map_parallel` takes effect only after the group. The engine shows "pausing" until the branch tasks finish: the status comes from the worker monitor's count of running jobs, which includes branch tasks. A join that resumes the parent while the engine is paused is fine: the parent's first step sees the lock and the process row stays `running` until unpause. Unpause must not resume a parent with a fork row in flight (topic 1a, option A). |
| **B. Branches stop at their next step** | A branch that sees the lock stops and records "paused" for its branch. Unpause sends the unfinished branches again, and they continue after their latest branch step row. | It matches the epic (#870): "parallel branches should honor the paused state" and "starting the engine should resume all paused steplists". **But** it needs resumable branches, a claim per branch so that two deliveries don't run one branch, and changes to `marshall_processes`. This is the same machinery as crash recovery (#1780), and it is much easier on topic 2C. |
| **C. Queued branches wait, running ones finish** | A branch task that starts while the engine is paused sends itself again with a delay (Celery retry with a countdown) instead of running. Branches already running finish. | No new state, and the pause takes effect quickly for large fan-outs. **But** it relies on Celery retries (task options, and how a delayed task interacts with Redis' `visibility_timeout`, see topic 5), and the engine can show "paused" while tasks keep cycling in the queue. |

**Sub-choice:** should option A also apply to step groups on the main path? On `main`, a pause inside a step group skips
its remaining sub-steps and logs the group's step row as `success`. That is the same bug, but in stable behaviour.
Fixing it changes what users of `main` see during a pause, for the better.

**Suggested:** A for the alpha, documented as "a pause takes effect between top-level steps"; B as a follow-up together
with #1780. C only if large `map_parallel` runs make A unacceptable.

**Decided:** B, with 2A marker rows, and the step group fix on the main path (the sub-choice above).

### 4b. How option B works with 2A marker rows
<!-- diataxis: explanation -->

1. **Pausing.** A branch checks the lock between its steps. When it is set, the branch writes a branch step row
   `[Branch i] Paused` (status `suspend`, holding the branch's current state) with its relation row, and the task
   exits. Branches can't contain inputsteps, so `suspend` has no other meaning there.
2. **The join.** A paused branch is not finished, so the fork stays in flight and the process stays
   `awaiting_branches`.
3. **Unpausing.** Unpause finds processes with status `awaiting_branches`. Under the fork row lock, it writes a
   `[Branch i] Resumed` row for each branch whose latest row is `Paused`, commits, and then sends those branches again.
   A second unpause sees `Resumed` as the latest row and sends nothing.
4. **Continuing.** The resent task continues after the last real step of the branch, from the state on the `Paused`
   row, the same way `_recoverwf` continues the main log.

**Why it's safe:** unpause only acts on branches whose latest row is `Paused`. A branch in the middle of a long step has
no `Paused` row, so unpause leaves it alone and it can't run twice because of a pause. Recording the pause and deciding
to resend can't interleave, because both happen under the fork row lock.

**What it doesn't cover:** a worker that dies while it holds a branch (topic 1c), and Redis redelivering a branch task
(topic 5). Both need the claim of 2C.

**Step groups.** On the main path, and in a branch, a pause inside a step group stops the group at its next sub-step;
unpause continues it from there, using the group's existing `__sub_step` resume. A top-level step that is paused
leaves the process `running`, as today. Making that a real `PAUSED` status is #1014's job.

---

## Topic 5: No `acks_late` for branch tasks
<!-- diataxis: explanation -->

Background: with `acks_late`, a task is acknowledged after it ran, so a worker crash redelivers it and the branch runs
twice. With early acknowledgement (the Celery default), a task is acknowledged just before it runs. Messages that a
worker fetched in advance but has not started are still unacknowledged. With Redis as the broker, those are delivered
again after `visibility_timeout` (default one hour). So **turning off `acks_late` does not rule out a second
delivery**; topic 2 still has to make delivery idempotent.

| Option | Implications |
|---|---|
| **A. Set it on the tasks** (`acks_late=False`, `reject_on_worker_lost=False` on both branch tasks) | Overrides whatever the application configures, without failing. A worker that crashes loses its branch (no redelivery), so the process waits until #1780 adds recovery or an operator aborts it (1c). |
| **B. Check at startup** | Fail or warn in `initialise_celery` when the application sets `task_acks_late=True`. That is visible, but it can break downstream setups that use `acks_late` for their other tasks. |
| **C. Documentation only** | No protection. |

**Suggested:** A, plus a note in the docs about `visibility_timeout` and `worker_prefetch_multiplier=1` for long
queues.

**Decided:** C, documentation only. The documentation says plainly that `acks_late` must not be enabled for the branch
tasks: with 2A, a redelivered task for an unfinished branch runs it a second time, and that is only detected
afterwards. It also covers `visibility_timeout` and `worker_prefetch_multiplier=1`.

---

## Topic 6: Small items, now or later
<!-- diataxis: explanation -->

Each item is small. The question is only whether it goes into this PR.

| Item | Why now | Why later |
|---|---|---|
| **Migration: add the check constraint on `process_steps` as `NOT VALID`** (the constraint that `branch_kind` and `branch_count` are set together) | Without it, upgrading locks `process_steps` for a full scan. After 5.8.0a1 the migration can't be edited in place without affecting alpha users. | A new migration can still change it later; few users run the alpha. |
| **Migration: drop the unique index `process_step_relation_p_c_o_ix`** (same three columns as the primary key of `process_step_relations`) | Same reason. Topic 2A adds a unique constraint on `(parent_step_id, branch_index, order_id)`, and topic 2C changes the schema, so the migration is touched anyway. | Same as above. |
| **Abort stops queued branches** (a branch task does nothing when the process row's `last_status` is `aborted` or `completed`) | With the resume guard (1c), abort is the only way out of a stuck fork. Without this, every queued branch of a large `map_parallel` still runs its side effects after the abort. | Abort is already possible; the side effects are the cost. |
| **Redact callback tokens in `child_steps`** (Greptile, security P2: pass `callback_tokens` into the `child_steps` recursion) | A one-line security fix in stable code (`utils/enrich_process.py`). | Only reachable when a parallel step is the action of a `callback_step`. |
| **Remove the `commit()` in `make_branch_dblogstep`** | It logs a "tried to issue a `COMMIT`" warning for every branch step row and does nothing. Topic 2 rewrites this function anyway. | Log noise only. |

**Suggested:** all five now; together they are less than a day of work.

**Decided:** all five in this PR.

---

## How the topics depend on each other
<!-- diataxis: explanation -->

- **1a and 4.** With 1a option A, unpause (`marshall_processes`) must skip processes with a fork row in flight. With B
  or C it does so by itself.
- **2 and 3.** Topic 2 decides where `seed_state` can live: A gives the relation row of the `Start` branch step row, B
  leaves it write-only, C moves it to the new branch table.
- **2 and 4B.** Branch-level pause needs a "paused" marker per branch and a way to resend each paused branch once. With
  2A that is the `Paused` and `Resumed` rows under the fork row lock (4b); with 2C, a status on the branch row.
- **5 and 2.** Turning off `acks_late` lowers the chance of a second delivery, but doesn't remove it. Topic 2 must be
  idempotent either way.
- **1c and 6.** If retry is blocked while branches run, "abort stops queued branches" becomes the only clean way out.

---

## Postponed to follow-up issues
<!-- diataxis: reference -->

Grouped by issue. The sources are comments on PR #1444 (link fragments `#discussion_r<id>`) and the
[review](20261208-parallel-steps-review.md).

### Unsupported step types and their states (new issue)
<!-- diataxis: reference -->

This PR already rejects `inputstep`, `retrystep` and `callback_step` anywhere inside a branch (see
[Decisions](#decisions)). That fixes review F4 and makes P7 unreachable. What remains for the follow-up:

- Remove the handling of the states these steps produce: `worst_status` and its status priority still handle Waiting,
  Suspend and AwaitingCallback
  ([r4843035600](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4843035600)).
- If support is wanted later: a retry after a `Waiting` outcome runs the successful branches again, because
  `create_fork_step` only inherits relation rows from fork rows with `status = 'failed'`
  ([r4853580705](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580705); review
  P7).

### Nested parallel steps and wrappers (new issue, or extend #1780)
<!-- diataxis: reference -->

This PR rejects these constructs at definition time (see [Decisions](#decisions)). Supporting them needs:

- A fork row created inside a branch, a `step_group` or a `focussteps`/`steplens` lens is an extra main-log step row,
  so `_recoverwf` counts one step too many and a retry skips the next step
  ([r4853580844](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580844); review
  P8).
- A lens around a parallel step hides `__replace_last_state` and loses state
  ([r4853580815](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580815)).
- A nested parallel step on the worker resumes the whole process instead of the outer branch (#1780).
- A nested group in a `map_parallel` template can inherit another item's branches on retry (#1780).

Step groups inside a branch stay allowed. They log through `step_log_fn_var`, which a branch task does not set: on a
fresh worker that is a `LookupError`, and on a reused worker the group writes step rows for another process
([r4853580761](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580761)). Pausing
inside a step group in a branch (topic 4b) depends on step groups working there, so this is fixed in this PR.

### Limits: "max recursion" (new issue)
<!-- diataxis: reference -->

- No cap on the number of `map_parallel` branches; Mark suggested a configurable cap such as 1000
  ([r4842441899](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4842441899)).
- No limit on nesting depth.
- Possibly also meant: the test helper that called itself
  ([r4853580870](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580870)). That
  appears resolved by `8aee5297`, because the new `_worker_helpers.py` imports `run_branch` directly.

### Failure modes and recovery (#1780)
<!-- diataxis: reference -->

- A worker crashes before the join, or a branch task fails before its `try` (workflow or group not found, branch index
  out of range). The fork stays in flight and the process stays `awaiting_branches` forever, with no detection or
  logging
  ([r4853582192](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853582192); review
  F1, F2).
- Recovering a single branch whose worker died: needs 2C and the `orchestrator-shell` action (topic 1c).
- A rolling deploy: branch tasks go to the existing `new_tasks`/`new_workflows` queues, so a worker that is not upgraded
  yet discards them as unregistered (review body, not reproduced).
- Downgrading the migration drops `process_step_relations` and the `branch_*` columns, so fork rows and branch step rows
  become ordinary step rows and old code counts them in the main log (review body).

### Branch step logging, to match the main log (new issue)
<!-- diataxis: reference -->

- No JSON round trip: the next branch step receives the live objects that were stored in the branch step row's `state`,
  so a step that passes a subscription model to the next step works in the main flow and fails in a branch
  ([r4853580716](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580716)).
- `__remove_keys` is ignored (removed secrets stay in the branch state and in the branch step row's `state`),
  `__last_step_started_at` is persisted, `started_at` is not set, and nothing is broadcast while branches progress
  ([r4853580724](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580724)).

### API and UI (new issue, with orchestrator-ui-library #2628)
<!-- diataxis: reference -->

- Branch step rows appear both as top-level steps and under `child_steps`; `state_delta` of the step after the group is
  computed against a branch step row; ordering mixes app and database clocks; search can show a branch step row as the
  "last step"
  ([r4853580861](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580861)).
- No `branch_index` in `child_steps`; the steps of different branches are interleaved (review F6).
- GraphQL decides once per query whether to load `childSteps` (review F7).
- An extra query per `load_process` (to find the branch step rows to exclude), which makes a GraphQL page N+1
  ([r4853580853](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580853)).

### Smaller items (one cleanup issue)
<!-- diataxis: reference -->

- `map_parallel` accepts a string or a dict as the item list, and item keys can overwrite engine keys such as
  `process_id` ([r4853580773](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580773)).
- Branch tasks ignore `CELERY_TARGET_QUEUES` (review F8).
- `retry_auth_callback` for `map_parallel`, like `parallel()`
  ([r4843168960](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4843168960)).
- Code cleanups from the review: `_STATUS_PRIORITY` next to `StepStatus`, the process check in
  `_resolve_branch_from_db`, the `type: ignore[unreachable]` in `StepList.__rshift__`, `_STATUSES` replaced by
  `Process.from_status`, and why branches honour `__step_name_override`.

### Release notes only (no code)
<!-- diataxis: reference -->

- `conditional`, `steplens` and `focussteps` now keep the auth callbacks of the step they wrap, which can make
  authorisation stricter or looser for existing workflows
  ([r4853580804](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580804)).
- The `Step` protocol has three new members, so hand-built steps that don't use `make_step_function` are rejected
  ([r4853580828](https://github.com/workfloworchestrator/orchestrator-core/pull/1444#discussion_r4853580828)).
- The docstrings of `parallel()` and `map_parallel()` say to read results through `fork_step.child_steps`, which is
  `lazy="raise"` (review body).
- The PR description's first paragraph still mentions the `|` operator and the dict syntax.

## Resolved since the reviews
<!-- diataxis: reference -->

| Finding | Resolved by |
|---|---|
| A failing branch is sent again forever | `e3fa854f` (only a successful group resumes the parent) |
| Seeds not deep-copied, failures dropped, connection budget, nested forks: everything about the thread pool | `8aee5297` (parallel steps only run on the worker executor) |
| The dict syntax for parallel steps | `128fc5ee` |
| The todos file and the package structure design in the repo | `562912c0` (moved to issue #2123) |

## Next step
<!-- diataxis: how-to -->

The decisions go into an implementation plan for this PR. The postponed groups above become the follow-up issues (or
additions to #1780), together with the branch table (2C).
