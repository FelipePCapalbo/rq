# rq: a deterministic resource queue for shared build and test machines

Several AI coding agents (or developers) share a few build and test machines. Each machine has its own first-come queue, and that wastes time:

- a 3-minute release fix waits behind an hour of low-value runs, and nobody can change the order;
- the same worktree is queued three times, and every copy holds a place;
- a one-line probe waits for a build slot;
- the client that queued a run dies (Ctrl-C, closed terminal, killed session), and its run stays queued or keeps running on the machine with stale code;
- one machine is overloaded while another one that could take the work sits idle.

**rq** is one small queue in front of all those machines. Every task says what it needs (OS, cores, memory, locks) and how much it matters (class, what it unblocks, deadline). rq learns how long each kind of task takes on each machine. On every pass it ranks the queue by value per minute of machine time (WSJF, with aging so nothing starves), gives each task the machine where it will finish first, and grants a lease that lives exactly as long as the client process. It also drops duplicates, tasks whose branch is already merged, and tasks whose owner is gone. There is no daemon: Python 3.11+ standard library and one SQLite file.

![how rq orders and allocates the queue](docs/queue_algorithm.svg)

## Quick start (5 minutes)

```sh
git clone <this repository> ~/rq
ln -s ~/rq/bin/rq ~/.local/bin/rq        # any directory on PATH

# 1. describe your machines (or sync them from a hosts file, see docs/method.md)
rq resources add laptop  --os mac   --tags mac          --slots 2
rq resources add builder --os linux --tags linux,gpu    --slots 3 --ssh builder.lan
rq resources add winbox  --os windows --tags windows,app --slots 2 --ssh winbox.lan
rq resources add app@winbox --kind lock                 # one licensed desktop app at a time
rq resources probe                                      # measure cores, memory, disk

# 2. run work through the queue
rq run --class normal -- make test
rq run --requires linux --class release-blocker -- ./ci/hotfix.sh
rq run --requires windows --lock app --unblocks 3 -- ./scripts/compare.ps1
rq run --light -- ls /var/log                          # light lane: never waits for build slots

# 3. look at the queue
rq status            # the order rq will use, with estimates and expected starts
rq explain 42        # why task 42 is where it is
```

`rq run` blocks until the task is granted, sets `RQ_RESOURCE`, `RQ_SSH` and `RQ_LOCKS` for your command, runs it and records its wall time (and, for local runs, its peak cores and memory). The command itself decides how to use the host it was given, for example `ssh "$RQ_SSH" ...`.

A tool that dispatches its own remote work uses `rq acquire` instead: it blocks, prints the grant as one JSON line, and holds the lease until the tool calls `rq done <id> --exit <code>` or dies.

```sh
rq acquire --project myproject --requires windows --class landing-ci --description "ci for branch x"
# {"id": 7, "state": "running", "resource": "winbox", "ssh": "winbox.lan", "locks": [], "estimate_minutes": 41.5, ...}
```

## Parameters

Each task carries:

| parameter | kind | where it comes from | example |
|---|---|---|---|
| class | qualitative | declared (`--class`), or a project rule on the worktree name | release-blocker, landing-ci, critical-path, normal, background |
| requirements | qualitative | `--requires` tags plus the kind rule | windows, linux, mac, gpu |
| locks | qualitative | `--lock app` (resolved per host as `app@<host>`) | one licensed desktop app at a time |
| light | qualitative | `--light`, or the kind rule | read-only probe, listing |
| kind | qualitative | derived from the command by the project's rules | `myproject:test:unit` |
| owner | automatic | the client process, its start time, its session name, worktree, branch, commit | |
| estimate | learned | median wall time of the kind (3+ runs), times the host speed; the rule default before that | 6.5 min |
| cores, memory | learned | peak of past runs, 0.7 old + 0.3 new | 8 cores, 6 GB |
| unblocks | quantitative | `--unblocks 3`, or plan item ids (`--unblocks a1,b2`) counted with their open dependents | 3 |
| deadline | quantitative | `--deadline 18:00` | |

Each resource carries tags, slots, cores, memory, a disk floor, measured free capacity (from its probe) and a speed factor learned from history (1.0 = reference, 1.7 = takes 70 % longer).

## The score

```
value = class_weight + unblock_weight x unblocks + deadline_boost + bump
score = (value + aging x waited_minutes) / max(estimate_minutes, 1)
order = pinned first, then score (highest first), then arrival
```

Default weights: release-blocker 100, landing-ci 80, critical-path 40, normal 10, background 1; `unblock_weight` 15; `aging` 0.2 per minute; a task that has waited more than `max_wait` (90 min) is **pinned**: it goes to the head and its machine is held for it, so a big task is not overtaken forever by small ones.

**Worked example** (tested in `tests/test_rq.py`):

| task | class | estimate | waited | score |
|---|---|---|---|---|
| hotfix | release-blocker | 8 min | 5 min | (100 + 0.2 x 5) / 8 = **12.6** |
| lane verify | normal, unblocks 2 | 25 min | 60 min | (10 + 15 x 2 + 0.2 x 60) / 25 = **2.1** |
| docs probe | background, light | 1 min | 0 | skips the build queue |

The hotfix runs first although it arrived last; the probe runs at once on the light lane; the lane verify keeps climbing while it waits.

**Allocation.** Walking the queue in that order, a task can go to any enabled machine whose tags match and whose lock exists. rq picks the machine with the earliest expected finish (work ahead on it plus the estimate times its speed), so "fast machine first, slower one as overflow" needs no rule. It starts the task only if a slot, the cores, the memory, the disk floor, the lock and any quota fit right now. There is no preemption: running work is never stopped to make room.

## Hygiene

Every client pass (and `rq sweep`) cleans the queue:

- **owner gone**: the client process ended (checked by pid and start time) or stopped sending heartbeats. Its lease or ticket is released at once;
- **stale**: its worktree was deleted, or its branch was merged (it had commits of its own when queued, they are all in the base branch now, and the tree is clean). A fresh branch with no commits yet is kept;
- **duplicate**: the same worktree and kind queued twice. The newest one stays;
- **impossible**: no enabled machine matches its requirements.

`rq review` lists tasks that have waited past `review_after` (60 min), or low-class tasks while the queue is long, so a coordinator can ask their owners whether they are still needed. `rq review --ask` asks a Claude Code agent (`claude -p`) for a keep or drop opinion based on the ticket and its git state. The advice is never applied automatically.

## Commands

| command | what it does |
|---|---|
| `rq run [opts] -- cmd` | acquire, run, release, record history |
| `rq acquire [opts]` | block, print the grant as JSON, hold the lease until `rq done` or the client dies |
| `rq submit [opts]` | queue without waiting (prints the id); `rq acquire --id N` waits for it later |
| `rq done <id> --exit N [--cores C --memory-gb M]` | finish a lease and report the measured cost |
| `rq status [--project P] [--json]` | the ordered queue, estimates, expected starts, machine load |
| `rq explain <id>` | the value and score arithmetic, the tasks ahead, each machine's verdict, the event log |
| `rq bump <id> <delta>`, `rq class <id> <class>`, `rq unblocks <id> <n or ids>` | logged priority changes |
| `rq cancel <id>... [--admin]` | cancel your own tasks (others' with `--admin`) |
| `rq sweep`, `rq review [--ask]` | hygiene |
| `rq costs`, `rq cycles` | learned cost per kind, host speeds; median wait, run and cycle time per kind and machine |
| `rq resources list/add/disable/enable/probe/sync` | machines, locks and quota pools |
| `rq plan load <file.toml>` | plan items with dependencies, for `--unblocks <ids>` |
| `rq shadow record/report <project>` | observe an existing file-based queue and compare it with rq's order |

Common task options: `--project`, `--kind`, `--class`, `--requires`, `--lock`, `--pool`, `--host` (pin), `--cores`, `--memory-gb`, `--unblocks`, `--deadline`, `--light`, `--worktree`, `--pid` (tie the lease to another process), `--description`, `--quiet`.

State lives in `~/.rq/state.db` (set `RQ_HOME` to move it). Project files are looked up in `~/.rq/projects/<name>.toml` first, then in this repository's `projects/`. See [projects/example.toml](projects/example.toml) and [docs/method.md](docs/method.md).

## Using it with agents

The `skills/` folder holds three Claude Code skills. Link them into `~/.claude/skills/` (`ln -s ~/rq/skills/rq-submit ~/.claude/skills/rq-submit`, and the same for the other two):

- **rq-submit**: how an agent queues work, chooses its class and unblocks, uses `--light` for probes, and never bypasses the queue;
- **rq-admin**: for a coordinating agent: sweep, review, priorities, resources, costs, shadow comparison;
- **rq-onboard**: add a project (kind rules, classes, hosts file sync) or a machine.

Other agents (any CLI agent, a CI job, a human) need no skill: the contract is the command line. Wrap remote work in `rq run`, or call `rq acquire` and `rq done` from your tool. Give long-lived agents the rq-submit text as part of their instructions.

## Shadow mode

Before you let rq decide, you can run it beside an existing queue. If your machines keep tickets as files (one file per waiting run, the first line naming the worktree and command, plus slot folders holding `lock`, `kind` and `owner`), declare them in the project's `[shadow]` section. `rq shadow record <project>` then reads them over ssh, read-only. rq scores the real queue, records its expected start for every waiting run, and learns real durations. `rq status` shows rq's order next to each machine's first-come position, and `rq shadow report` shows how close its predicted starts came to the real ones.

## FAQ

**Why no daemon?** Every waiting client runs the same deterministic pass under one SQLite write lock: it sweeps, ranks and grants, then polls its own row. Nothing has to stay up, there is nothing to restart, and the state is one file you can inspect with `sqlite3`.

**Why no preemption?** Builds and test runs lose all their work when killed, and a half-finished run on a shared machine leaves state behind. Priority is applied when a slot frees up. With aging and the pinned head, every task gets a turn.

**Is the order really deterministic?** Yes. The order is a pure function of the database and the current time: the same state gives the same ranks and the same machine choices. Ties go to arrival, then to id.

**How do I tune the weights?** In the project file's `[weights]` table. Raise `aging` if low tasks wait too long, lower `max_wait_minutes` to pin sooner, and widen the gap between classes if a class should always win. Check the effect with `rq explain` and `rq cycles` (median wait per kind) before and after.

**What about remote clients on other machines?** Leases from another machine are checked by heartbeat (`lease_timeout_seconds`, default 300) instead of by pid.

**Does it need Claude Code?** No. The skills are optional, and the only Claude-specific code reads a session's name, if present, to label tickets (set `RQ_OWNER` to name the owner yourself).

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests cover: same state gives the same order; ties by arrival; WSJF puts a 3-minute release blocker before a 40-minute background run; aging and the pinned head; a lease freed when the client pid dies (and when it is killed with SIGKILL, and when heartbeats stop); dedup keeps the newest; a merged branch and a deleted worktree are dropped; the faster free machine is chosen, and the slower one when the fast one is busy for long; locks, light lane, one run per worktree per machine; learning of durations, costs and host speed; plan dependencies; deadlines; shadow observation; hosts file sync.

## License

MIT, see [LICENSE](LICENSE).
