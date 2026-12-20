---
name: rq-onboard
description: Add a project or a machine to rq - write the project file (kind rules, classes, weights, hosts file sync, shadow queues), add hosts, locks and quota pools, and check the result.
---

# Onboard a project or a machine

## A project

1. Copy `projects/example.toml` of the rq repository to `~/.rq/projects/<project>.toml`. Keep project files with real host names out of the public rq repository; they can also live in the project's own repository.
2. Write `[[kinds]]` rules from the commands the project really runs: a `pattern` (regular expression searched in the command; the first group refines the signature), `default_minutes`, `cores`, `memory_gb`, and optionally `requires`, `locks`, `class`, `light`. Order matters: the first match wins.
3. Add `[[classes]]` rules on worktree names if branches follow a naming convention (`^hotfix-` gives release-blocker).
4. Set `base_branch` so tickets of already merged branches are dropped.
5. If the project keeps a hosts file, fill `[sync]` and run `rq resources sync <project>`; otherwise add machines by hand (below).
6. Check: `rq run --project <project> -- <a real command>` and `rq explain <id>` show the expected kind, class and machine.

## A machine

```sh
rq resources add <name> --os linux|windows|mac --tags linux,gpu --slots 3 --ssh <ssh target> [--disk-floor-gb 40] [--speed 1.0] --project <project>
rq resources add <lock>@<name> --kind lock            # an exclusive app or license on that machine
rq resources add <pool> --kind pool --quota 50 --window-minutes 300   # a rate limit (tasks use --pool <pool>)
rq resources probe <name>
```

- The probe scripts in `probes/` are read-only (cores, load, free memory, free disk, optional queue listing). They run over ssh with `BatchMode`.
- Slots are the number of heavy runs at once; cores and memory are checked too, from the probe and from the learned cost of each kind.
- The speed factor starts at 1.0 and is learned from history; set it only to seed a known difference.

## An existing queue (shadow first)

Declare `[shadow]` (hosts, `queue_dirs`, `slot_root`, `worktree_root`) and run `rq shadow record <project>` for a day from the manager cycle before letting rq decide. Compare with `rq shadow report <project>`.
