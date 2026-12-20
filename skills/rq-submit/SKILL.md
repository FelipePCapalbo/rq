---
name: rq-submit
description: Queue build, test or remote work on shared machines through rq. Use before running any heavy command (builds, test suites, ci, remote runs, licensed-app jobs) on a shared host, to choose its class and unblocks, and to check where it stands in the queue.
---

# Queue work with rq

Shared machines are scheduled by `rq`. Every heavy command goes through it, so it runs where it fits, in value order, and is released when you stop.

## Run something

```sh
rq run --project <project> --class <class> [--unblocks N] [--requires tags] [--lock name] -- <command>
```

- `rq run` waits for a grant, then runs the command with `RQ_RESOURCE` (the host), `RQ_SSH` (its ssh target, empty for this machine) and `RQ_LOCKS`. Run on the granted host, never on one you chose yourself.
- Start long waits in the background and keep working; you are notified when it ends. Do not poll.
- A tool that dispatches its own remote work uses `rq acquire ...` (prints the grant as JSON, holds the lease) and `rq done <id> --exit <code>` at the end.

## Choose the class honestly

| class | when |
|---|---|
| release-blocker | fixes something that blocks a release |
| landing-ci | the ci of a landing (merge to the base branch) |
| critical-path | work others are waiting on right now |
| normal | ordinary development (the default) |
| background | nice to have, can wait hours |

`--unblocks N` says how many other tasks or people wait for this result (or `--unblocks id1,id2` for plan items). Inflating class or unblocks pushes others back; the coordinator sees it in `rq explain`.

## Probes and listings

Read-only commands that take seconds (`ls`, a log tail, a disk check) use `--light`: they never wait behind builds.

## Rules

- Never bypass the queue: no direct ssh build on a shared host, no second queue of your own.
- One task per worktree and kind: queueing it again replaces the older ticket.
- Batch what you need into one run instead of one run per test.
- If you no longer need a queued task, `rq cancel <id>`. If you stop, your tickets and leases are released automatically.
- `rq status` shows the order and expected start; `rq explain <id>` shows why.
