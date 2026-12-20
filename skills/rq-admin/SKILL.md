---
name: rq-admin
description: Operate the rq resource queue as a coordinator or manager - sweep and review the queue, change priorities, enable or disable machines, read learned costs and cycle times, and compare rq with an existing queue in shadow mode.
---

# Operate rq

## Each cycle

```sh
rq sweep                       # drop dead, stale, duplicate and impossible tickets; grant what fits
rq status [--project P]        # order, estimates, expected starts, machine load (--json for scripts)
rq review                      # tickets to ask their owners about
```

For each `rq review` item, ask the owner session whether the task is still needed (for example with SendMessage), then `rq cancel <id> --admin` or leave it. `rq review --ask` adds a keep/drop opinion from `claude -p`; it is advice only.

## Priorities (all logged, visible in `rq explain`)

```sh
rq class <id> release-blocker
rq unblocks <id> 3             # or plan item ids: rq unblocks <id> a1,b2
rq bump <id> 20                # adds to value; use sparingly and say why to the owner
rq explain <id>                # value, score, tasks ahead, each machine's verdict, events
```

Running work is never preempted. A task that waited past `max_wait` is pinned at the head and holds its machine.

## Machines

```sh
rq resources list
rq resources probe [name]      # refresh measured cores, memory, disk (read-only)
rq resources disable <name>    # stop granting it; queued tasks that only fit there are dropped
rq resources enable <name>
rq resources sync <project>    # rebuild from the project's hosts file
```

## Measurements

```sh
rq costs [--project P]         # learned minutes per kind, cores, memory, host speed
rq cycles [--project P]        # median wait, run and cycle per kind and machine (3 h, 24 h, 7 d)
```

To tune, change `[weights]` in the project file and compare `rq cycles` before and after.

## Shadow mode

```sh
rq shadow record <project>     # read the hosts' own queues over ssh (read-only), score them, record predictions
rq shadow report <project>     # predicted against real starts, how often rq would reorder
```

Run `record` from the manager cycle. `rq status` then shows each task's first-come position (`fifo`) next to rq's rank, plus `FLAG:` lines for tickets rq would drop.
