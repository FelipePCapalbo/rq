# The rq method

This document explains how rq models work, orders it, places it on machines and keeps the queue clean, and how to tune it. The diagram [queue_algorithm.svg](queue_algorithm.svg) shows one scheduling pass.

## Model

Everything lives in one SQLite database (`~/.rq/state.db`, WAL mode).

- **resource**: a machine (`host`), an exclusive lock (`lock`, named `<lock>@<host>`) or a rate pool (`pool`, with `quota_limit` starts per `quota_window_minutes`).
  - A host has tags (os and capabilities), slots, cores, memory, a disk floor, a speed factor and the last measurement of its probe: busy cores, free memory, free disk.
- **task**: one ticket. It has a project, a kind, a command, a worktree (with branch and commit), an owner (name, pid and start time of the owning process, the client pid, machine, terminal pane), a class, requirements (tags, locks, pools, an optional pinned host), optional cores and memory, unblocks (a number or plan item ids), a deadline and a bump. Its state is `queued`, `running`, `done`, `released` (lease ended without a normal finish), `dropped` or `vanished` (shadow only).
- **history**: every finished run, with queued, started and ended times, wall minutes, minutes normalized by the host speed, peak cores and memory, exit code, and whether it was used for learning.
- **cost**: the learned cores and memory per kind (exponential average, 0.7 old and 0.3 new).
- **event**: every grant, drop, priority change and resource change, with its actor.
- **plan_item**: optional plan items with dependencies, loaded with `rq plan load`.
- **prediction**: in shadow mode, the expected start rq gave each observed waiting run, its rank and its first-come position.

### Kind

The project file's `[[kinds]]` rules turn a command into a kind signature: `project:rule[:first capture group]`, for example `myproject:unit:core`. Each kind has a duration estimate:

- with fewer than 3 learned runs, the rule's `default_minutes`;
- from 3 runs on, the median of the runs' normalized minutes (wall minutes divided by the speed of the host they ran on).

The estimate on a given host is that median times the host's speed. Runs that were cancelled, killed or released (exit 124, 130, 137, 143, or not `done`) are kept in history but not learned from.

### Host speed

After a learned run of a kind that already had 3 runs, the host speed moves toward `wall / kind median`: `speed = 0.7 x speed + 0.3 x ratio`, clamped to 0.2 to 5. A slower machine ends up with a speed above 1 and gets work only when it finishes sooner than waiting for the faster one.

## Score

```
value = class_weight[class] + unblock_weight x unblocks + deadline_boost + bump
score = (value + aging x waited_minutes) / max(estimate_minutes, 1)
```

- `estimate_minutes` is the estimate on the fastest machine the task can use.
- `unblocks` is the declared number plus, for plan ids, the number of open items that depend on them, directly or transitively.
- `deadline_boost = deadline_weight x closeness`, where closeness goes from 0 (deadline `deadline_horizon_minutes` away or more) to 1 (deadline now or past).
- A task that has waited more than `max_wait_minutes` is **pinned**.
- Order: pinned first, then score from high to low, then queued time, then id. The order depends only on the database and the current time, so the same state always gives the same order.

This is Weighted Shortest Job First: value per minute of machine time. A short valuable task overtakes, a long low one climbs as it waits, and the pinned head bounds the wait.

## Allocation

One pass walks the ordered queue and simulates each machine:

1. Each host has `slots` lanes. A running task occupies a lane until `started + estimate` (at least one more minute if it is overdue). Cores and memory in use are the larger of what rq granted and what the probe measured.
2. For each task, the candidates are the enabled hosts whose tags include all its requirements (or whose name is one of them), that match its pinned host, that have each of its locks (`<lock>@<host>`) and whose pools exist.
3. For each candidate: start = when a lane frees up (and when its locks and pools free up); finish = start + estimate on that host. The task goes to the candidate with the earliest finish (ties by name).
4. It **starts now** only if, on that host, a lane is free, its cores and memory fit (a host with nothing granted always accepts one task), the disk is above the floor, its locks are free, its pools have quota left, the same worktree is not already running there, and the host is not held for a pinned task.
5. A pinned task that cannot start holds its host: nothing else starts there until it does.
6. Light tasks use separate light lanes (a quarter of the host's cores, at least one) and never wait for build slots.

Granted tasks of real clients become `running`. Shadow tasks are only simulated.

## Leases

- `rq acquire` and `rq run` record the client process (pid and start time) and the owner process (`--pid`, or the parent).
- While waiting, the client runs a pass every 2 seconds under `BEGIN IMMEDIATE`: sweep, rank, grant. Then it reads its own row. There is no daemon.
- Once granted, it heartbeats every few seconds. The lease ends with `rq done`, when the command ends (`rq run`), on a signal (Ctrl-C, SIGTERM, SIGHUP), or when the owner process ends.
- Any pass on the same machine releases a lease whose client or owner process is gone. Leases from another machine are released after `lease_timeout_seconds` without a heartbeat.
- A process id that was reused by another process does not keep a lease alive, because the start time must match too.

## Hygiene

`rq sweep` (and every pass) drops, with a logged reason:

- owner gone, or heartbeat lost;
- worktree deleted;
- branch merged: when the task was queued, its branch had commits of its own (ahead of `base_branch`), all of them are now in `base_branch`, and the worktree has no uncommitted changes. A fresh branch whose tip equals a base commit, or a dirty tree, is never stale;
- a duplicate: the same project, worktree and kind queued again. The newest one stays;
- no enabled resource matches the task's requirements.

In shadow mode nothing is dropped: the reason is stored as a flag, so the comparison shows what rq would have done.

`rq review` lists tasks queued longer than `review_after_minutes`, and tasks of class normal or lower while more than `review_queue_length` tasks wait. The coordinator asks their owners. `--ask` adds advice from `claude -p` and never acts on it.

## Shadow mode

For queues that already exist as files on the hosts:

- `rq shadow record <project>` runs the host probe over ssh, read-only. It lists every ticket file (`<sortable time>-<pid>`, first line `<worktree> <command>`) and every busy slot folder (`lock/`, `kind`, `owner` with `since HH:MM`);
- a new ticket becomes a shadow task pinned to its host, queued at the ticket's time (.NET ticks or Unix nanoseconds);
- a ticket that appears in a slot becomes running, from its `since` time (converted with the host's clock). When the slot frees, the run is finished at the midpoint between the last two observations and learned like any run;
- after each observation, rq ranks the queue and records the expected start of every waiting run.

`rq shadow report` compares the first prediction of each run with its real start: `error = |predicted wait - real wait| / max(real wait, 5 min)`. A start within 30 % is a hit. The report groups by kind (kinds with 3+ learned runs apart) and counts the passes where rq would have reordered a host's queue.

## Tuning

All weights live in the project file's `[weights]` table. Defaults:

| weight | default | effect |
|---|---|---|
| class_weights | 100 / 80 / 40 / 10 / 1 | release-blocker / landing-ci / critical-path / normal / background |
| unblock_weight | 15 | value per unblocked task |
| aging | 0.2 | value gained per minute waited |
| max_wait_minutes | 90 | pin a task at the head after this |
| review_after_minutes | 60 | list in `rq review` after this |
| review_queue_length | 8 | low classes are reviewed when more tasks than this wait |
| deadline_weight, deadline_horizon_minutes | 50, 240 | how much and how early a deadline counts |
| default_minutes, default_cores, default_memory_gb | 10, 2, 2 | for kinds without a rule |
| lease_timeout_seconds | 300 | heartbeat timeout for remote clients |

How to tune:

- Look at `rq cycles`, the median wait per kind and machine. If high classes still wait, widen the class gaps. If background work never runs, raise `aging` or lower `max_wait_minutes`.
- Look at `rq explain <id>` for a task that ran too late: the arithmetic shows which term dominated.
- An estimate that is far off usually means a kind rule is too broad (one signature for runs of very different size). Split the rule, or add a capture group to the pattern.
