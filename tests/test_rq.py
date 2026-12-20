import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

str_repository = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str_repository)

from rq import hygiene
from rq import lease
from rq import probe
from rq import score
from rq import store

float_base_now = 1_800_000_000.0

str_test_project = """
base_branch = "main"

[[kinds]]
name = "verify"
pattern = "verify(?: -p (\\\\S+))?"
default_minutes = 25
cores = 4
memory_gb = 4

[[kinds]]
name = "hotfix"
pattern = "hotfix"
default_minutes = 3

[[kinds]]
name = "long"
pattern = "long"
default_minutes = 40

[[kinds]]
name = "short"
pattern = "short"
default_minutes = 10

[[kinds]]
name = "probe"
pattern = "probe"
default_minutes = 1
light = true

[[classes]]
worktree = "^fix-"
class = "release-blocker"

[shadow]
hosts = ["host-a"]
queue_dirs = ["work/queue", "work/ci-queue"]
slot_root = "work"
queue_classes = { "work/ci-queue" = "landing-ci" }
ci_queue = "work/ci-queue"
"""


def add_host(connection_state, str_name, float_speed, int_slots, str_tags):
    connection_state.execute(
        "insert into resource (name, kind, tags, cores, memory_gb, slots, speed, os) values (?, 'host', ?, 16, 64, ?, ?, 'linux')",
        (str_name, str_tags, int_slots, float_speed),
    )


def add_task(connection_state, dict_fields):
    dict_row = {
        "project": "demo",
        "kind": "demo:short",
        "class": "normal",
        "queued_at": float_base_now,
        "state": "queued",
        "worktree": "",
        "source": "rq",
    }
    for str_key in dict_fields:
        dict_row[str_key] = dict_fields[str_key]
    list_columns = []
    list_values = []
    for str_key in dict_row:
        list_columns.append(str_key)
        list_values.append(dict_row[str_key])
    cursor_insert = connection_state.execute(
        "insert into task (" + ", ".join(list_columns) + ") values (" + ", ".join(["?"] * len(list_columns)) + ")", list_values
    )
    return cursor_insert.lastrowid


def ordered_ids(dict_plan):
    list_ids = []
    for dict_entry in dict_plan["entries"]:
        list_ids.append(dict_entry["task"]["id"])
    return list_ids


def entry_of(dict_plan, int_task_id):
    dict_found = {}
    for dict_entry in dict_plan["entries"]:
        if dict_entry["task"]["id"] == int_task_id:
            dict_found = dict_entry
    return dict_found


def state_of(connection_state, int_task_id):
    return connection_state.execute("select state from task where id = ?", (int_task_id,)).fetchone()["state"]


class RqTest(unittest.TestCase):
    def setUp(self):
        self.str_home = tempfile.mkdtemp(prefix="rq-test-")
        os.environ["RQ_HOME"] = self.str_home
        os.environ["RQ_MACHINE"] = "test-machine"
        os.makedirs(os.path.join(self.str_home, "projects"))
        handle_project = open(os.path.join(self.str_home, "projects", "demo.toml"), "w")
        handle_project.write(str_test_project)
        handle_project.close()
        store.dict_project_cache.clear()
        self.connection_state = store.open_state()

    def tearDown(self):
        self.connection_state.close()
        shutil.rmtree(self.str_home)

    def test_same_state_gives_same_order(self):
        add_host(self.connection_state, "host-a", 1.0, 2, "linux")
        add_host(self.connection_state, "host-b", 1.5, 2, "linux")
        list_specs = [
            ("demo:short", "normal", 0, 0),
            ("demo:long", "background", 0, 300),
            ("demo:hotfix", "release-blocker", 0, 600),
            ("demo:verify", "normal", 2, 900),
            ("demo:short", "critical-path", 1, 1200),
            ("demo:long", "normal", 0, 1500),
        ]
        int_index = 0
        for str_kind, str_class, int_unblocks, int_offset in list_specs:
            int_index = int_index + 1
            add_task(self.connection_state, {"kind": str_kind, "class": str_class, "unblocks": int_unblocks, "queued_at": float_base_now + int_offset, "worktree": "w" + str(int_index)})
        float_now = float_base_now + 1800
        dict_first = score.schedule(self.connection_state, float_now)
        dict_second = score.schedule(self.connection_state, float_now)
        self.assertEqual(ordered_ids(dict_first), ordered_ids(dict_second))
        list_first_hosts = []
        list_second_hosts = []
        for dict_entry in dict_first["entries"]:
            list_first_hosts.append((dict_entry["resource"], dict_entry["expected_start"]))
        for dict_entry in dict_second["entries"]:
            list_second_hosts.append((dict_entry["resource"], dict_entry["expected_start"]))
        self.assertEqual(list_first_hosts, list_second_hosts)
        str_copy_path = os.path.join(self.str_home, "copy.db")
        connection_copy = sqlite3.connect(str_copy_path)
        self.connection_state.backup(connection_copy)
        connection_copy.close()
        connection_copy = sqlite3.connect(str_copy_path)
        connection_copy.row_factory = sqlite3.Row
        dict_third = score.schedule(connection_copy, float_now)
        self.assertEqual(ordered_ids(dict_first), ordered_ids(dict_third))
        connection_copy.close()

    def test_ties_broken_by_arrival(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_later = add_task(self.connection_state, {"queued_at": float_base_now + 60, "worktree": "b"})
        int_earlier = add_task(self.connection_state, {"queued_at": float_base_now + 60, "worktree": "a"})
        dict_plan = score.schedule(self.connection_state, float_base_now + 60)
        self.assertEqual(ordered_ids(dict_plan), [int_later, int_earlier])
        int_oldest = add_task(self.connection_state, {"queued_at": float_base_now, "worktree": "c", "class": "normal", "bump": -0.5})
        dict_plan = score.schedule(self.connection_state, float_base_now + 60)
        self.assertEqual(ordered_ids(dict_plan)[0], int_later)
        self.assertIn(int_oldest, ordered_ids(dict_plan))

    def test_wsjf_short_release_blocker_before_long_background(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_background = add_task(self.connection_state, {"kind": "demo:long", "class": "background", "queued_at": float_base_now, "worktree": "bg"})
        int_blocker = add_task(self.connection_state, {"kind": "demo:hotfix", "class": "release-blocker", "queued_at": float_base_now + 1200, "worktree": "fix"})
        dict_plan = score.schedule(self.connection_state, float_base_now + 1200)
        self.assertEqual(ordered_ids(dict_plan), [int_blocker, int_background])
        self.assertTrue(entry_of(dict_plan, int_blocker)["fits_now"])
        self.assertFalse(entry_of(dict_plan, int_background)["fits_now"])
        self.assertAlmostEqual(entry_of(dict_plan, int_blocker)["score"], 100 / 3, places=4)

    def test_worked_example_of_the_readme(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        float_now = float_base_now + 3600
        int_hotfix = add_task(self.connection_state, {"kind": "demo:hotfix", "class": "release-blocker", "queued_at": float_now - 300, "worktree": "hotfix", "cores": 1.0})
        self.connection_state.execute("insert into history (project, kind, resource, queued_at, started_at, ended_at, wall_minutes, normalized_minutes) values ('demo', 'demo:hotfix', 'host-a', 0, 0, 480, 8, 8)")
        self.connection_state.execute("insert into history (project, kind, resource, queued_at, started_at, ended_at, wall_minutes, normalized_minutes) values ('demo', 'demo:hotfix', 'host-a', 0, 0, 480, 8, 8)")
        self.connection_state.execute("insert into history (project, kind, resource, queued_at, started_at, ended_at, wall_minutes, normalized_minutes) values ('demo', 'demo:hotfix', 'host-a', 0, 0, 480, 8, 8)")
        int_verify = add_task(self.connection_state, {"kind": "demo:verify", "class": "normal", "unblocks": 2, "queued_at": float_now - 3600, "worktree": "lane"})
        dict_plan = score.schedule(self.connection_state, float_now)
        self.assertAlmostEqual(entry_of(dict_plan, int_hotfix)["score"], 12.625, places=3)
        self.assertAlmostEqual(entry_of(dict_plan, int_verify)["score"], 2.08, places=3)
        self.assertEqual(ordered_ids(dict_plan), [int_hotfix, int_verify])

    def test_aging_lifts_a_long_low_task_after_max_wait(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_low = add_task(self.connection_state, {"kind": "demo:long", "class": "background", "queued_at": float_base_now, "worktree": "low"})
        int_running = add_task(self.connection_state, {"kind": "demo:short", "state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "busy"})
        list_fresh = []
        for int_offset in [1, 2, 3]:
            list_fresh.append(add_task(self.connection_state, {"kind": "demo:short", "class": "normal", "queued_at": float_base_now + int_offset * 60, "worktree": "fresh" + str(int_offset)}))
        dict_early = score.schedule(self.connection_state, float_base_now + 30 * 60)
        self.assertEqual(ordered_ids(dict_early)[-1], int_low)
        float_score_early = entry_of(dict_early, int_low)["score"]
        dict_later = score.schedule(self.connection_state, float_base_now + 80 * 60)
        self.assertGreater(entry_of(dict_later, int_low)["score"], float_score_early)
        self.assertFalse(entry_of(dict_later, int_low)["pinned"])
        dict_pinned = score.schedule(self.connection_state, float_base_now + 91 * 60)
        self.assertTrue(entry_of(dict_pinned, int_low)["pinned"])
        self.assertEqual(ordered_ids(dict_pinned)[0], int_low)
        self.assertEqual(dict_pinned["hosts"]["host-a"]["reserved_by"], int_low)
        self.connection_state.execute("update task set state = 'done' where id = ?", (int_running,))
        list_granted = score.grant(self.connection_state, float_base_now + 91 * 60)
        self.assertEqual(list_granted, [int_low])

    def test_pinned_task_holds_its_host_against_backfill(self):
        add_host(self.connection_state, "host-a", 1.0, 2, "linux")
        add_task(self.connection_state, {"kind": "demo:short", "state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "busy", "cores": 10.0})
        int_big = add_task(self.connection_state, {"kind": "demo:long", "class": "background", "queued_at": float_base_now, "worktree": "big", "cores": 12.0})
        int_small = add_task(self.connection_state, {"kind": "demo:hotfix", "class": "normal", "queued_at": float_base_now + 95 * 60, "worktree": "small", "cores": 1.0})
        dict_plan = score.schedule(self.connection_state, float_base_now + 95 * 60)
        self.assertFalse(entry_of(dict_plan, int_big)["fits_now"])
        self.assertFalse(entry_of(dict_plan, int_small)["fits_now"])
        self.assertIn("held for task " + str(int_big), entry_of(dict_plan, int_small)["reason"])

    def test_lease_freed_when_the_client_pid_dies(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        process_owner = subprocess.Popen(["sleep", "60"])
        str_owner_start = lease.process_start(process_owner.pid)
        self.assertNotEqual(str_owner_start, "")
        int_running = add_task(self.connection_state, {"owner_pid": process_owner.pid, "owner_start": str_owner_start, "machine": "test-machine", "worktree": "one", "state": "running", "resource": "host-a", "started_at": float_base_now})
        int_queued = add_task(self.connection_state, {"owner_pid": process_owner.pid, "owner_start": str_owner_start, "machine": "test-machine", "worktree": "two"})
        int_other = add_task(self.connection_state, {"worktree": "three"})
        hygiene.scheduling_pass(self.connection_state, float_base_now + 60)
        self.assertEqual(state_of(self.connection_state, int_running), "running")
        self.assertEqual(state_of(self.connection_state, int_queued), "queued")
        process_owner.kill()
        process_owner.wait()
        list_dropped, list_granted = hygiene.scheduling_pass(self.connection_state, float_base_now + 120)
        self.assertEqual(state_of(self.connection_state, int_running), "released")
        self.assertEqual(state_of(self.connection_state, int_queued), "dropped")
        self.assertEqual(list_granted, [int_other])
        row_history = self.connection_state.execute("select * from history where task_id = ?", (int_running,)).fetchone()
        self.assertEqual(row_history["learned"], 0)

    def test_pid_reuse_is_not_mistaken_for_the_owner(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_task = add_task(self.connection_state, {"owner_pid": os.getpid(), "owner_start": "Mon Jan  1 00:00:00 2001", "machine": "test-machine", "worktree": "one"})
        hygiene.scheduling_pass(self.connection_state, float_base_now)
        self.assertEqual(state_of(self.connection_state, int_task), "dropped")

    def test_heartbeat_lost_releases_a_lease_from_another_machine(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_task = add_task(self.connection_state, {"machine": "other-machine", "owner_pid": 1234567, "worktree": "one", "state": "running", "resource": "host-a", "started_at": float_base_now, "heartbeat_at": float_base_now})
        hygiene.scheduling_pass(self.connection_state, float_base_now + 100)
        self.assertEqual(state_of(self.connection_state, int_task), "running")
        hygiene.scheduling_pass(self.connection_state, float_base_now + 400)
        self.assertEqual(state_of(self.connection_state, int_task), "released")

    def test_acquire_client_end_to_end(self):
        str_rq = os.path.join(str_repository, "bin", "rq")
        dict_environment = dict(os.environ)
        dict_environment["RQ_POLL_SECONDS"] = "0.2"
        dict_environment["RQ_HOLD_SECONDS"] = "0.2"
        dict_environment["RQ_MACHINE"] = store.machine_name()
        subprocess.run([str_rq, "resources", "add", "host-a", "--slots", "1", "--cores", "8", "--memory-gb", "16"], env=dict_environment, check=True, capture_output=True)
        process_owner = subprocess.Popen(["sleep", "60"])
        process_holder = subprocess.Popen(
            [str_rq, "acquire", "--project", "demo", "--pid", str(process_owner.pid), "--worktree", "/tmp", "--description", "verify -p core", "--quiet"],
            env=dict_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        dict_grant = json.loads(process_holder.stdout.readline())
        self.assertEqual(dict_grant["resource"], "host-a")
        self.assertEqual(dict_grant["state"], "running")
        process_waiter = subprocess.Popen(
            [str_rq, "acquire", "--project", "demo", "--pid", str(process_owner.pid), "--worktree", "/var", "--description", "short", "--quiet"],
            env=dict_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(1.0)
        connection_check = store.open_state()
        self.assertEqual(connection_check.execute("select state from task where id = 2").fetchone()["state"], "queued")
        process_waiter.send_signal(signal.SIGINT)
        process_waiter.communicate(timeout=10)
        self.assertEqual(connection_check.execute("select state from task where id = 2").fetchone()["state"], "dropped")
        process_owner.kill()
        process_owner.wait()
        process_holder.communicate(timeout=10)
        int_exit_code = process_holder.returncode
        self.assertEqual(int_exit_code, 143)
        self.assertEqual(connection_check.execute("select state from task where id = ?", (dict_grant["id"],)).fetchone()["state"], "released")
        process_owner = subprocess.Popen(["sleep", "60"])
        process_holder = subprocess.Popen(
            [str_rq, "acquire", "--project", "demo", "--pid", str(process_owner.pid), "--worktree", "/tmp", "--description", "short", "--quiet"],
            env=dict_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        dict_grant = json.loads(process_holder.stdout.readline())
        process_holder.kill()
        process_holder.communicate()
        subprocess.run([str_rq, "sweep"], env=dict_environment, check=True, capture_output=True)
        self.assertEqual(connection_check.execute("select state from task where id = ?", (dict_grant["id"],)).fetchone()["state"], "released")
        process_owner.kill()
        process_owner.wait()
        process_run = subprocess.run([str_rq, "run", "--project", "demo", "--worktree", "/tmp", "--quiet", "--", "sh", "-c", "exit 3"], env=dict_environment, capture_output=True, text=True)
        self.assertEqual(process_run.returncode, 3)
        row_history = connection_check.execute("select * from history order by id desc limit 1").fetchone()
        self.assertEqual(row_history["exit_code"], 3)
        self.assertEqual(row_history["learned"], 1)
        connection_check.close()

    def test_dedup_keeps_the_newest(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        add_task(self.connection_state, {"kind": "demo:short", "state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "busy"})
        int_old = add_task(self.connection_state, {"kind": "demo:verify:core", "queued_at": float_base_now, "worktree": "lane", "commit_sha": "aaa"})
        int_other_kind = add_task(self.connection_state, {"kind": "demo:verify:ui", "queued_at": float_base_now + 10, "worktree": "lane"})
        int_new = add_task(self.connection_state, {"kind": "demo:verify:core", "queued_at": float_base_now + 20, "worktree": "lane", "commit_sha": "bbb"})
        list_dropped = hygiene.sweep(self.connection_state, float_base_now + 30)
        self.assertEqual(state_of(self.connection_state, int_old), "dropped")
        self.assertEqual(state_of(self.connection_state, int_new), "queued")
        self.assertEqual(state_of(self.connection_state, int_other_kind), "queued")
        self.assertIn("superseded by task " + str(int_new), list_dropped[0][1])

    def test_branch_already_merged_is_dropped(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        str_repository_path = os.path.join(self.str_home, "repo")
        os.makedirs(str_repository_path)
        list_git = ["git", "-C", str_repository_path, "-c", "user.email=t@example.com", "-c", "user.name=t"]
        subprocess.run(list_git + ["init", "-q", "-b", "main"], check=True)
        subprocess.run(list_git + ["commit", "-q", "--allow-empty", "-m", "base"], check=True)
        subprocess.run(list_git + ["checkout", "-q", "-b", "feature"], check=True)
        subprocess.run(list_git + ["commit", "-q", "--allow-empty", "-m", "feature work"], check=True)
        str_feature_commit = subprocess.run(list_git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(list_git + ["checkout", "-q", "-b", "open"], check=True)
        subprocess.run(list_git + ["commit", "-q", "--allow-empty", "-m", "open work"], check=True)
        str_open_commit = subprocess.run(list_git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(list_git + ["checkout", "-q", "main"], check=True)
        subprocess.run(list_git + ["merge", "-q", "--ff-only", "feature"], check=True)
        int_merged = add_task(self.connection_state, {"worktree": str_repository_path, "branch": "feature", "commit_sha": str_feature_commit, "own_commits": 1, "kind": "demo:verify"})
        int_open = add_task(self.connection_state, {"worktree": str_repository_path, "branch": "open", "commit_sha": str_open_commit, "kind": "demo:short"})
        int_deleted = add_task(self.connection_state, {"worktree": os.path.join(self.str_home, "gone"), "kind": "demo:long"})
        hygiene.sweep(self.connection_state, float_base_now)
        self.assertEqual(state_of(self.connection_state, int_merged), "dropped")
        self.assertEqual(state_of(self.connection_state, int_open), "queued")
        self.assertEqual(state_of(self.connection_state, int_deleted), "dropped")
        row_merged = self.connection_state.execute("select reason from task where id = ?", (int_merged,)).fetchone()
        self.assertIn("already in main", row_merged["reason"])

    def test_fresh_branch_without_own_commits_is_kept(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        str_repository_path = os.path.join(self.str_home, "fresh")
        os.makedirs(str_repository_path)
        list_git = ["git", "-C", str_repository_path, "-c", "user.email=t@example.com", "-c", "user.name=t"]
        subprocess.run(list_git + ["init", "-q", "-b", "main"], check=True)
        handle_file = open(os.path.join(str_repository_path, "probe.txt"), "w")
        handle_file.write("base\n")
        handle_file.close()
        subprocess.run(list_git + ["add", "probe.txt"], check=True)
        subprocess.run(list_git + ["commit", "-q", "-m", "base"], check=True)
        subprocess.run(list_git + ["checkout", "-q", "-b", "fresh-lane"], check=True)
        str_tip = subprocess.run(list_git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        handle_file = open(os.path.join(str_repository_path, "probe.txt"), "w")
        handle_file.write("work in progress\n")
        handle_file.close()
        self.assertEqual(store.own_commit_count(str_repository_path, "main"), 0)
        int_fresh = add_task(self.connection_state, {"worktree": str_repository_path, "branch": "fresh-lane", "commit_sha": str_tip, "own_commits": 0, "kind": "demo:short"})
        int_dirty_merged = add_task(self.connection_state, {"worktree": str_repository_path, "branch": "fresh-lane", "commit_sha": str_tip, "own_commits": 2, "kind": "demo:long"})
        hygiene.sweep(self.connection_state, float_base_now)
        self.assertEqual(state_of(self.connection_state, int_fresh), "queued")
        self.assertEqual(state_of(self.connection_state, int_dirty_merged), "queued")
        subprocess.run(list_git + ["checkout", "-q", "--", "probe.txt"], check=True)
        hygiene.sweep(self.connection_state, float_base_now + 1)
        self.assertEqual(state_of(self.connection_state, int_fresh), "queued")
        self.assertEqual(state_of(self.connection_state, int_dirty_merged), "dropped")

    def test_host_choice_prefers_the_faster_free_host(self):
        add_host(self.connection_state, "fast", 1.0, 1, "linux")
        add_host(self.connection_state, "slow", 1.7, 1, "linux")
        int_task = add_task(self.connection_state, {"kind": "demo:short", "worktree": "a"})
        dict_plan = score.schedule(self.connection_state, float_base_now)
        self.assertEqual(entry_of(dict_plan, int_task)["resource"], "fast")
        self.assertTrue(entry_of(dict_plan, int_task)["fits_now"])
        add_task(self.connection_state, {"kind": "demo:short", "state": "running", "resource": "fast", "started_at": float_base_now - 8 * 60, "worktree": "busy"})
        dict_plan = score.schedule(self.connection_state, float_base_now)
        self.assertEqual(entry_of(dict_plan, int_task)["resource"], "fast")
        self.assertFalse(entry_of(dict_plan, int_task)["fits_now"])
        self.connection_state.execute("update task set kind = 'demo:long', started_at = ? where state = 'running'", (float_base_now - 60,))
        dict_plan = score.schedule(self.connection_state, float_base_now)
        self.assertEqual(entry_of(dict_plan, int_task)["resource"], "slow")
        self.assertTrue(entry_of(dict_plan, int_task)["fits_now"])

    def test_requirements_and_locks(self):
        add_host(self.connection_state, "win-a", 1.0, 2, "windows,app")
        add_host(self.connection_state, "lin-a", 1.0, 2, "linux")
        self.connection_state.execute("insert into resource (name, kind) values ('app@win-a', 'lock')")
        int_first = add_task(self.connection_state, {"requires": "windows", "locks": "app", "worktree": "a"})
        int_second = add_task(self.connection_state, {"requires": "windows", "locks": "app", "worktree": "b", "queued_at": float_base_now + 1})
        int_linux = add_task(self.connection_state, {"requires": "linux", "worktree": "c", "queued_at": float_base_now + 2})
        list_granted = score.grant(self.connection_state, float_base_now + 5)
        self.assertEqual(sorted(list_granted), sorted([int_first, int_linux]))
        dict_plan = score.schedule(self.connection_state, float_base_now + 5)
        self.assertIn("lock app@win-a held", entry_of(dict_plan, int_second)["reason"])
        int_impossible = add_task(self.connection_state, {"requires": "gpu", "worktree": "d"})
        hygiene.sweep(self.connection_state, float_base_now + 6)
        self.assertEqual(state_of(self.connection_state, int_impossible), "dropped")

    def test_light_tasks_never_wait_for_build_slots(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        add_task(self.connection_state, {"kind": "demo:long", "state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "busy"})
        int_build = add_task(self.connection_state, {"kind": "demo:verify", "worktree": "build"})
        int_light = add_task(self.connection_state, {"kind": "demo:probe", "light": 1, "worktree": "probe", "queued_at": float_base_now + 5})
        list_granted = score.grant(self.connection_state, float_base_now + 10)
        self.assertEqual(list_granted, [int_light])
        self.assertEqual(state_of(self.connection_state, int_build), "queued")

    def test_one_run_per_worktree_per_host(self):
        add_host(self.connection_state, "host-a", 1.0, 3, "linux")
        add_task(self.connection_state, {"state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "same"})
        int_same = add_task(self.connection_state, {"kind": "demo:long", "worktree": "same"})
        dict_plan = score.schedule(self.connection_state, float_base_now + 1)
        self.assertIn("worktree already running here", entry_of(dict_plan, int_same)["reason"])

    def test_learning_from_history(self):
        add_host(self.connection_state, "host-a", 1.0, 2, "linux")
        float_minutes, int_runs = score.base_minutes(self.connection_state, "demo", "demo:short")
        self.assertEqual((float_minutes, int_runs), (10.0, 0))
        for int_run in range(4):
            int_task = add_task(self.connection_state, {"state": "running", "resource": "host-a", "started_at": float_base_now, "worktree": "r" + str(int_run)})
            float_minutes_run = [4.0, 6.0, 5.0, 10.0][int_run]
            lease.finish_task(self.connection_state, int_task, float_base_now + float_minutes_run * 60, 0, 2.0, 1.0, "done", "exit 0", "test")
        float_minutes, int_runs = score.base_minutes(self.connection_state, "demo", "demo:short")
        self.assertEqual(int_runs, 4)
        self.assertAlmostEqual(float_minutes, 5.5)
        float_speed = self.connection_state.execute("select speed from resource where name = 'host-a'").fetchone()["speed"]
        self.assertAlmostEqual(float_speed, 0.7 * 1.0 + 0.3 * (10.0 / 5.0), places=3)
        float_cores, float_memory = score.task_cost(self.connection_state, {"project": "demo", "kind": "demo:short", "cores": None, "memory_gb": None})
        self.assertLess(float_cores, 2.0 + 0.0001)
        self.assertGreater(float_memory, 1.0)

    def test_plan_unblocks_count_open_transitive_dependents(self):
        for str_id, str_depends, int_done in [("a", "", 0), ("b", "a", 0), ("c", "b", 0), ("d", "a", 1), ("e", "x", 0)]:
            self.connection_state.execute("insert into plan_item (project, id, depends_on, done) values ('demo', ?, ?, ?)", (str_id, str_depends, int_done))
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_task = add_task(self.connection_state, {"unblock_ids": "a", "worktree": "p"})
        dict_task = dict(self.connection_state.execute("select * from task where id = ?", (int_task,)).fetchone())
        dict_value = score.task_value(self.connection_state, dict_task, float_base_now)
        self.assertEqual(dict_value["unblocks"], 2)
        self.assertEqual(dict_value["value"], 10 + 15 * 2)

    def test_deadline_boost_rises_as_the_deadline_nears(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_task = add_task(self.connection_state, {"deadline": float_base_now + 240 * 60, "worktree": "d"})
        dict_task = dict(self.connection_state.execute("select * from task where id = ?", (int_task,)).fetchone())
        self.assertEqual(score.task_value(self.connection_state, dict_task, float_base_now)["deadline_boost"], 0.0)
        self.assertEqual(score.task_value(self.connection_state, dict_task, float_base_now + 120 * 60)["deadline_boost"], 25.0)
        self.assertEqual(score.task_value(self.connection_state, dict_task, float_base_now + 300 * 60)["deadline_boost"], 50.0)

    def test_kind_and_class_rules(self):
        dict_project = store.load_project("demo")
        str_kind, dict_rule = score.derive_kind(dict_project, "cargo verify -p core")
        self.assertEqual(str_kind, "demo:verify:core")
        self.assertEqual(dict_rule["default_minutes"], 25)
        str_kind, dict_rule = score.derive_kind(dict_project, "make docs")
        self.assertEqual(str_kind, "demo:other")
        self.assertEqual(probe.class_for(dict_project, "fix-crash", ""), "release-blocker")
        self.assertEqual(probe.class_for(dict_project, "lane", "work/ci-queue"), "landing-ci")
        self.assertEqual(probe.class_for(dict_project, "lane", "work/queue"), "normal")

    def test_ticket_time_reads_dotnet_ticks_and_nanoseconds(self):
        self.assertAlmostEqual(probe.ticket_time("00639333708920125908-19536"), (639333708920125908 - 621355968000000000) / 1e7, places=3)
        self.assertAlmostEqual(probe.ticket_time("1766232000123456789-42"), 1766232000.123456789, places=3)

    def test_shadow_observations_follow_a_ticket_to_the_end(self):
        add_host(self.connection_state, "host-a", 1.0, 2, "windows")
        float_first = 1_766_232_000.0
        str_ticket = str(int(float_first * 1e7) + 621355968000000000).zfill(20) + "-100"
        dict_measure = {
            "error": "",
            "observed_at": float_first + 600,
            "now_local": "2026-12-20 10:10:00",
            "cores": "12",
            "busy_cores": "6",
            "free_memory_gb": "20",
            "total_memory_gb": "32",
            "free_disk_gb": "300",
            "tickets": [
                {"queue": "work/queue", "name": str_ticket, "owner": "lane-a cargo verify -p core"},
                {"queue": "work/ci-queue", "name": str(int(float_first * 1e7) + 621355968000000000 + 10).zfill(20) + "-101", "owner": "land-b cargo check ci"},
            ],
            "slots": [{"name": "slot-1", "kind": "ci", "owner": "land-b cargo check ci since 10:05"}],
        }
        probe.apply_observation(self.connection_state, "demo", "host-a", dict_measure, dict_measure["observed_at"])
        list_rows = []
        for row_task in self.connection_state.execute("select * from task order by external_queue desc"):
            list_rows.append(dict(row_task))
        self.assertEqual(len(list_rows), 2)
        self.assertEqual(list_rows[0]["state"], "queued")
        self.assertEqual(list_rows[0]["kind"], "demo:verify:core")
        self.assertAlmostEqual(list_rows[0]["queued_at"], float_first, places=2)
        self.assertEqual(list_rows[1]["state"], "running")
        self.assertEqual(list_rows[1]["class"], "landing-ci")
        self.assertAlmostEqual(list_rows[1]["started_at"], float_first + 300, places=2)
        dict_measure["observed_at"] = float_first + 1200
        dict_measure["now_local"] = "2026-12-20 10:20:00"
        dict_measure["tickets"] = [dict_measure["tickets"][1]]
        dict_measure["slots"] = [
            {"name": "slot-1", "kind": "ci", "owner": "land-b cargo check ci since 10:05"},
            {"name": "slot-2", "kind": "build", "owner": "lane-a cargo verify -p core since 10:15"},
        ]
        probe.apply_observation(self.connection_state, "demo", "host-a", dict_measure, dict_measure["observed_at"])
        dict_lane = dict(self.connection_state.execute("select * from task where id = ?", (list_rows[0]["id"],)).fetchone())
        self.assertEqual(dict_lane["state"], "running")
        self.assertAlmostEqual(dict_lane["started_at"], float_first + 900, places=2)
        dict_measure["observed_at"] = float_first + 1800
        dict_measure["now_local"] = "2026-12-20 10:30:00"
        dict_measure["tickets"] = []
        dict_measure["slots"] = []
        probe.apply_observation(self.connection_state, "demo", "host-a", dict_measure, dict_measure["observed_at"])
        self.assertEqual(state_of(self.connection_state, list_rows[0]["id"]), "done")
        row_history = self.connection_state.execute("select * from history where task_id = ?", (list_rows[0]["id"],)).fetchone()
        self.assertEqual(row_history["source"], "shadow")
        self.assertAlmostEqual(row_history["wall_minutes"], 10.0, places=3)
        int_granted = len(score.grant(self.connection_state, float_first + 1800))
        self.assertEqual(int_granted, 0)

    def test_shadow_tasks_are_flagged_not_dropped(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_old = add_task(self.connection_state, {"source": "shadow", "pin_resource": "host-a", "worktree": "lane", "external_id": "host-a/q/1"})
        int_new = add_task(self.connection_state, {"source": "shadow", "pin_resource": "host-a", "worktree": "lane", "external_id": "host-a/q/2", "queued_at": float_base_now + 1})
        hygiene.sweep(self.connection_state, float_base_now + 2)
        self.assertEqual(state_of(self.connection_state, int_old), "queued")
        row_old = self.connection_state.execute("select flag from task where id = ?", (int_old,)).fetchone()
        self.assertIn("superseded by task " + str(int_new), row_old["flag"])

    def test_review_lists_old_and_low_tasks(self):
        add_host(self.connection_state, "host-a", 1.0, 1, "linux")
        int_old = add_task(self.connection_state, {"queued_at": float_base_now, "worktree": "old"})
        add_task(self.connection_state, {"queued_at": float_base_now + 3000, "worktree": "new", "class": "landing-ci"})
        list_review = hygiene.review(self.connection_state, float_base_now + 3700)
        self.assertEqual(len(list_review), 1)
        self.assertEqual(list_review[0]["task"]["id"], int_old)

    def test_resources_sync_from_a_hosts_file(self):
        str_hosts_path = os.path.join(self.str_home, "hosts.json")
        handle_hosts = open(str_hosts_path, "w")
        json.dump({"hosts": [
            {"name": "win-a", "ssh": "alias-a", "os": "windows", "lock": ["guard"], "ci": True, "check_slots": 3, "min_free_gigabytes": 60},
            {"name": "lin-b", "ssh": "alias-b", "os": "unix", "lock": [], "ci": False, "disabled": True},
        ]}, handle_hosts)
        handle_hosts.close()
        handle_project = open(os.path.join(self.str_home, "projects", "synced.toml"), "w")
        handle_project.write("[sync]\nhosts_command = \"cat " + str_hosts_path + "\"\nslots_field = \"check_slots\"\ndisk_floor_field = \"min_free_gigabytes\"\nlock_field = \"lock\"\nlock_name = \"app\"\nflag_tags = [\"ci\"]\nos_tags = { unix = [\"linux\"], windows = [\"windows\"] }\n\n[[resources]]\nname = \"laptop\"\ntags = [\"mac\"]\nos = \"mac\"\nslots = 2\n")
        handle_project.close()
        subprocess.run([os.path.join(str_repository, "bin", "rq"), "resources", "sync", "synced"], check=True, capture_output=True)
        dict_resources = {}
        connection_check = store.open_state()
        for row_resource in connection_check.execute("select * from resource"):
            dict_resources[row_resource["name"]] = dict(row_resource)
        self.assertEqual(sorted(dict_resources), ["app@win-a", "laptop", "lin-b", "win-a"])
        self.assertEqual(dict_resources["win-a"]["tags"], "windows,ci,app")
        self.assertEqual(dict_resources["win-a"]["slots"], 3)
        self.assertEqual(dict_resources["win-a"]["disk_floor_gb"], 60)
        self.assertEqual(dict_resources["lin-b"]["enabled"], 0)
        self.assertEqual(dict_resources["laptop"]["tags"], "mac")
        connection_check.close()


if __name__ == "__main__":
    unittest.main()
