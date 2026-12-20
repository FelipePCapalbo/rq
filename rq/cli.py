import argparse
import datetime
import json
import os
import signal
import statistics
import subprocess
import sys
import time
import tomllib

from rq import hygiene
from rq import lease
from rq import probe
from rq import score
from rq import store

dict_stop = {"signal": 0}


def remember_signal(int_signal_number, frame):
    dict_stop["signal"] = int_signal_number


def format_minutes(float_minutes):
    str_text = str(int(round(float_minutes))) + "m"
    if float_minutes >= 120:
        str_text = str(int(float_minutes // 60)) + "h" + str(int(round(float_minutes % 60))).zfill(2)
    return str_text


def format_clock(float_moment, float_now):
    str_text = "-"
    if float_moment is not None:
        if float_moment <= float_now + 1:
            str_text = "now"
        else:
            str_text = datetime.datetime.fromtimestamp(float_moment).strftime("%H:%M") + " (+" + format_minutes((float_moment - float_now) / 60) + ")"
    return str_text


def short_worktree(str_worktree):
    return os.path.basename(str_worktree.rstrip("/"))


def git_output(str_directory, list_arguments):
    process_git = subprocess.run(["git", "-C", str_directory] + list_arguments, capture_output=True, text=True)
    str_output = ""
    if process_git.returncode == 0:
        str_output = process_git.stdout.strip()
    return str_output


def create_task(connection_state, namespace_arguments, str_command, int_holder_pid):
    float_now = time.time()
    str_project = namespace_arguments.project
    dict_project = store.load_project(str_project)
    str_kind = namespace_arguments.kind
    dict_rule = {}
    if str_kind == "":
        str_kind, dict_rule = score.derive_kind(dict_project, str_command)
    else:
        if not str_kind.startswith(str_project + ":"):
            str_kind = str_project + ":" + str_kind
        dict_rule = score.rule_for_kind(dict_project, str_kind)
    str_worktree = namespace_arguments.worktree
    if str_worktree == "":
        str_worktree = git_output(os.getcwd(), ["rev-parse", "--show-toplevel"])
    if str_worktree == "":
        str_worktree = os.getcwd()
    str_worktree = os.path.abspath(str_worktree)
    str_class = namespace_arguments.task_class
    if str_class == "":
        str_class = dict_rule.get("class", "")
    if str_class == "":
        str_class = probe.class_for(dict_project, short_worktree(str_worktree), "")
    list_requires = store.split_list(namespace_arguments.requires)
    for str_tag in dict_rule.get("requires", []):
        if str_tag not in list_requires:
            list_requires.append(str_tag)
    list_locks = store.split_list(namespace_arguments.lock)
    for str_lock in dict_rule.get("locks", []):
        if str_lock not in list_locks:
            list_locks.append(str_lock)
    int_light = 0
    if namespace_arguments.light or dict_rule.get("light", False):
        int_light = 1
    int_unblocks = 0
    str_unblock_ids = ""
    if namespace_arguments.unblocks.isdigit():
        int_unblocks = int(namespace_arguments.unblocks)
    else:
        str_unblock_ids = namespace_arguments.unblocks
    int_owner_pid = namespace_arguments.pid
    if int_owner_pid == 0:
        int_owner_pid = os.getppid()
    str_deadline = namespace_arguments.deadline
    float_deadline = None
    if str_deadline != "":
        if ":" in str_deadline and len(str_deadline) <= 5:
            list_clock = str_deadline.split(":")
            datetime_now = datetime.datetime.fromtimestamp(float_now)
            datetime_deadline = datetime_now.replace(hour=int(list_clock[0]), minute=int(list_clock[1]), second=0, microsecond=0)
            if datetime_deadline.timestamp() < float_now:
                datetime_deadline = datetime_deadline + datetime.timedelta(days=1)
            float_deadline = datetime_deadline.timestamp()
        elif "T" in str_deadline or "-" in str_deadline:
            float_deadline = datetime.datetime.fromisoformat(str_deadline).timestamp()
        else:
            float_deadline = float(str_deadline)
    cursor_insert = connection_state.execute(
        "insert into task (project, kind, command, worktree, branch, commit_sha, own_commits, owner_name, owner_pid, owner_start, holder_pid, holder_start, machine, pane, class, requires, locks, pools, pin_resource, cores, memory_gb, unblocks, unblock_ids, deadline, light, state, queued_at, heartbeat_at, source) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, 'rq')",
        (
            str_project,
            str_kind,
            str_command,
            str_worktree,
            git_output(str_worktree, ["branch", "--show-current"]),
            git_output(str_worktree, ["rev-parse", "HEAD"]),
            store.own_commit_count(str_worktree, dict_project.get("base_branch", "")),
            lease.owner_name(int_owner_pid),
            int_owner_pid,
            lease.process_start(int_owner_pid),
            int_holder_pid,
            lease.process_start(int_holder_pid),
            store.machine_name(),
            os.environ.get("TMUX_PANE", ""),
            str_class,
            ",".join(list_requires),
            ",".join(list_locks),
            namespace_arguments.pool,
            namespace_arguments.host,
            namespace_arguments.cores,
            namespace_arguments.memory_gb,
            int_unblocks,
            str_unblock_ids,
            float_deadline,
            int_light,
            float_now,
            None,
        ),
    )
    int_task_id = cursor_insert.lastrowid
    store.log_event(connection_state, float_now, int_task_id, "submit", str_kind + " class " + str_class, lease.owner_name(int_owner_pid))
    return int_task_id


def grant_description(connection_state, dict_task, float_waited_seconds):
    row_resource = connection_state.execute("select * from resource where name = ?", (dict_task["resource"],)).fetchone()
    dict_grant = {
        "id": dict_task["id"],
        "state": dict_task["state"],
        "resource": dict_task["resource"],
        "ssh": "",
        "os": "",
        "tags": [],
        "locks": store.split_list(dict_task["held_locks"]),
        "estimate_minutes": 0.0,
        "waited_seconds": int(float_waited_seconds),
        "reason": dict_task["reason"],
    }
    if row_resource is not None:
        dict_grant["ssh"] = row_resource["ssh"]
        dict_grant["os"] = row_resource["os"]
        dict_grant["tags"] = store.split_list(row_resource["tags"])
        dict_grant["estimate_minutes"] = round(score.estimate_minutes(connection_state, dict_task, dict(row_resource)), 2)
    return dict_grant


def release_on_signal(connection_state, int_task_id):
    row_task = connection_state.execute("select state from task where id = ?", (int_task_id,)).fetchone()
    str_reason = "client stopped by signal " + str(dict_stop["signal"])
    if row_task["state"] == "running":
        connection_state.execute("begin immediate")
        lease.finish_task(connection_state, int_task_id, time.time(), 128 + dict_stop["signal"], None, None, "released", str_reason, "client")
        connection_state.execute("commit")
    elif row_task["state"] == "queued":
        connection_state.execute("update task set state = 'dropped', ended_at = ?, reason = ? where id = ?", (time.time(), str_reason, int_task_id))
        store.log_event(connection_state, time.time(), int_task_id, "drop", str_reason, "client")


def command_acquire(connection_state, namespace_arguments, bool_run):
    signal.signal(signal.SIGTERM, remember_signal)
    signal.signal(signal.SIGINT, remember_signal)
    signal.signal(signal.SIGHUP, remember_signal)
    str_command = " ".join(namespace_arguments.command_words)
    if str_command.startswith("-- "):
        str_command = str_command[3:]
    if namespace_arguments.description != "":
        str_command = namespace_arguments.description
    int_task_id = namespace_arguments.id
    if int_task_id == 0:
        int_task_id = create_task(connection_state, namespace_arguments, str_command, os.getpid())
    else:
        connection_state.execute(
            "update task set holder_pid = ?, holder_start = ? where id = ?", (os.getpid(), lease.process_start(os.getpid()), int_task_id)
        )
    print("rq: task " + str(int_task_id) + " queued", file=sys.stderr, flush=True)
    float_queued_at = time.time()
    bool_quiet = namespace_arguments.quiet
    str_state = "queued"
    float_last_report = 0.0
    while str_state == "queued" and dict_stop["signal"] == 0:
        connection_state.execute("update task set heartbeat_at = ? where id = ? and state = 'queued'", (time.time(), int_task_id))
        hygiene.scheduling_pass(connection_state, time.time())
        row_task = connection_state.execute("select state from task where id = ?", (int_task_id,)).fetchone()
        str_state = row_task["state"]
        if str_state == "queued":
            if not bool_quiet and time.time() - float_last_report > 120:
                float_last_report = time.time()
                dict_plan = score.schedule(connection_state, time.time())
                for dict_entry in dict_plan["entries"]:
                    if dict_entry["task"]["id"] == int_task_id:
                        print(
                            "rq: task " + str(int_task_id) + " waiting, rank " + str(dict_entry["rank"]) + " of " + str(len(dict_plan["entries"])) + ", expected start " + format_clock(dict_entry["expected_start"], time.time()) + ", " + dict_entry["reason"],
                            file=sys.stderr,
                            flush=True,
                        )
            time.sleep(float(os.environ.get("RQ_POLL_SECONDS", "2")))
    dict_task = dict(connection_state.execute("select * from task where id = ?", (int_task_id,)).fetchone())
    int_exit_code = 0
    if dict_stop["signal"] != 0:
        release_on_signal(connection_state, int_task_id)
        int_exit_code = 128 + dict_stop["signal"]
    elif dict_task["state"] != "running":
        print(json.dumps(grant_description(connection_state, dict_task, time.time() - float_queued_at)), flush=True)
        int_exit_code = 75
    else:
        dict_grant = grant_description(connection_state, dict_task, time.time() - float_queued_at)
        int_owner_pid = dict_task["owner_pid"]
        if not bool_run:
            print(json.dumps(dict_grant), flush=True)
            str_state = "running"
            while str_state == "running" and dict_stop["signal"] == 0 and lease.process_alive(int_owner_pid, dict_task["owner_start"]):
                connection_state.execute("update task set heartbeat_at = ? where id = ?", (time.time(), int_task_id))
                time.sleep(float(os.environ.get("RQ_HOLD_SECONDS", "5")))
                str_state = connection_state.execute("select state from task where id = ?", (int_task_id,)).fetchone()["state"]
            if str_state == "running" and dict_stop["signal"] == 0:
                connection_state.execute("begin immediate")
                lease.finish_task(connection_state, int_task_id, time.time(), 143, None, None, "released", "owner gone (process " + str(int_owner_pid) + " ended)", "client")
                connection_state.execute("commit")
                int_exit_code = 143
            elif str_state == "running":
                release_on_signal(connection_state, int_task_id)
                int_exit_code = 128 + dict_stop["signal"]
        else:
            print("rq: task " + str(int_task_id) + " granted " + dict_grant["resource"] + " after " + str(dict_grant["waited_seconds"]) + " s (estimate " + format_minutes(dict_grant["estimate_minutes"]) + ")", file=sys.stderr, flush=True)
            dict_environment = dict(os.environ)
            dict_environment["RQ_TASK_ID"] = str(int_task_id)
            dict_environment["RQ_RESOURCE"] = dict_grant["resource"]
            dict_environment["RQ_SSH"] = dict_grant["ssh"]
            dict_environment["RQ_LOCKS"] = ",".join(dict_grant["locks"])
            list_command = list(namespace_arguments.command_words)
            if len(list_command) > 0 and list_command[0] == "--":
                list_command = list_command[1:]
            process_command = subprocess.Popen(list_command, env=dict_environment, start_new_session=True)
            dict_peak = {"cores": 0.0, "memory_gb": 0.0}
            bool_local = dict_grant["ssh"] == ""
            str_state = "running"
            while process_command.poll() is None and dict_stop["signal"] == 0 and str_state == "running":
                connection_state.execute("update task set heartbeat_at = ? where id = ?", (time.time(), int_task_id))
                if bool_local:
                    int_root_pid = process_command.pid
                    str_table = subprocess.run(["ps", "-Ao", "pid=,ppid=,pcpu=,rss="], capture_output=True, text=True).stdout
                    dict_parent = {}
                    dict_cores = {}
                    dict_memory = {}
                    for str_line in str_table.splitlines():
                        list_fields = str_line.split()
                        if len(list_fields) == 4:
                            dict_parent[list_fields[0]] = list_fields[1]
                            dict_cores[list_fields[0]] = float(list_fields[2].replace(",", ".")) / 100
                            dict_memory[list_fields[0]] = int(list_fields[3]) / 1048576
                    float_cores = 0.0
                    float_memory = 0.0
                    for str_pid in dict_parent:
                        str_ancestor = str_pid
                        int_depth = 0
                        while str_ancestor in dict_parent and str_ancestor != str(int_root_pid) and int_depth < 40:
                            str_ancestor = dict_parent[str_ancestor]
                            int_depth = int_depth + 1
                        if str_ancestor == str(int_root_pid):
                            float_cores = float_cores + dict_cores[str_pid]
                            float_memory = float_memory + dict_memory[str_pid]
                    dict_peak["cores"] = max(dict_peak["cores"], float_cores)
                    dict_peak["memory_gb"] = max(dict_peak["memory_gb"], float_memory)
                time.sleep(float(os.environ.get("RQ_HOLD_SECONDS", "3")))
                str_state = connection_state.execute("select state from task where id = ?", (int_task_id,)).fetchone()["state"]
            if str_state != "running":
                os.killpg(process_command.pid, signal.SIGTERM)
                process_command.wait()
                print("rq: task " + str(int_task_id) + " was " + str_state + " while running; command stopped", file=sys.stderr, flush=True)
                int_exit_code = 143
            elif dict_stop["signal"] != 0:
                os.killpg(process_command.pid, signal.SIGTERM)
                process_command.wait()
                release_on_signal(connection_state, int_task_id)
                int_exit_code = 128 + dict_stop["signal"]
            else:
                int_exit_code = process_command.returncode
                if int_exit_code < 0:
                    int_exit_code = 128 - int_exit_code
                float_peak_cores = None
                float_peak_memory = None
                if bool_local and dict_peak["cores"] > 0:
                    float_peak_cores = round(dict_peak["cores"], 2)
                    float_peak_memory = round(dict_peak["memory_gb"], 3)
                connection_state.execute("begin immediate")
                lease.finish_task(connection_state, int_task_id, time.time(), int_exit_code, float_peak_cores, float_peak_memory, "done", "exit " + str(int_exit_code), "client")
                connection_state.execute("commit")
                dict_task = dict(connection_state.execute("select * from task where id = ?", (int_task_id,)).fetchone())
                print("rq: task " + str(int_task_id) + " done, exit " + str(int_exit_code) + ", cycle " + format_minutes((dict_task["ended_at"] - dict_task["queued_at"]) / 60) + " (waited " + format_minutes((dict_task["started_at"] - dict_task["queued_at"]) / 60) + ", ran " + format_minutes((dict_task["ended_at"] - dict_task["started_at"]) / 60) + ")", file=sys.stderr, flush=True)
    return int_exit_code


def upsert_resource(connection_state, dict_fields):
    row_existing = connection_state.execute("select name from resource where name = ?", (dict_fields["name"],)).fetchone()
    list_columns = []
    list_values = []
    for str_column in dict_fields:
        list_columns.append(str_column)
        list_values.append(dict_fields[str_column])
    if row_existing is None:
        connection_state.execute(
            "insert into resource (" + ", ".join(list_columns) + ") values (" + ", ".join(["?"] * len(list_columns)) + ")", list_values
        )
    else:
        str_assignments = ""
        for str_column in list_columns:
            str_assignments = str_assignments + ", " + str_column + " = ?"
        connection_state.execute("update resource set " + str_assignments[2:] + " where name = ?", list_values + [dict_fields["name"]])


def main(list_arguments):
    parser_main = argparse.ArgumentParser(prog="rq", description="deterministic resource queue for shared build and test machines")
    parser_commands = parser_main.add_subparsers(dest="command", required=True)
    list_task_parsers = []
    for str_name in ["submit", "acquire", "run"]:
        parser_task = parser_commands.add_parser(str_name)
        parser_task.add_argument("--project", default=os.environ.get("RQ_PROJECT", "default"))
        parser_task.add_argument("--kind", default="")
        parser_task.add_argument("--class", dest="task_class", default="")
        parser_task.add_argument("--requires", default="")
        parser_task.add_argument("--lock", default="")
        parser_task.add_argument("--pool", default="")
        parser_task.add_argument("--host", default="")
        parser_task.add_argument("--cores", type=float, default=None)
        parser_task.add_argument("--memory-gb", type=float, default=None)
        parser_task.add_argument("--unblocks", default="0")
        parser_task.add_argument("--deadline", default="")
        parser_task.add_argument("--light", action="store_true")
        parser_task.add_argument("--worktree", default="")
        parser_task.add_argument("--pid", type=int, default=0)
        parser_task.add_argument("--description", default="")
        parser_task.add_argument("--quiet", action="store_true")
        parser_task.add_argument("--id", type=int, default=0)
        parser_task.add_argument("command_words", nargs=argparse.REMAINDER)
        list_task_parsers.append(parser_task)
    parser_done = parser_commands.add_parser("done")
    parser_done.add_argument("id", type=int)
    parser_done.add_argument("--exit", type=int, default=0)
    parser_done.add_argument("--cores", type=float, default=None)
    parser_done.add_argument("--memory-gb", type=float, default=None)
    parser_status = parser_commands.add_parser("status")
    parser_status.add_argument("--project", default="")
    parser_status.add_argument("--json", action="store_true")
    parser_explain = parser_commands.add_parser("explain")
    parser_explain.add_argument("id", type=int)
    for str_name in ["bump", "class", "unblocks"]:
        parser_change = parser_commands.add_parser(str_name)
        parser_change.add_argument("id", type=int)
        parser_change.add_argument("value")
    parser_cancel = parser_commands.add_parser("cancel")
    parser_cancel.add_argument("ids", type=int, nargs="+")
    parser_cancel.add_argument("--admin", action="store_true")
    parser_commands.add_parser("sweep")
    parser_review = parser_commands.add_parser("review")
    parser_review.add_argument("--ask", action="store_true")
    for str_name in ["costs", "cycles"]:
        parser_report = parser_commands.add_parser(str_name)
        parser_report.add_argument("--project", default="")
    parser_resources = parser_commands.add_parser("resources")
    parser_resources.add_argument("action", choices=["list", "add", "disable", "enable", "probe", "sync"])
    parser_resources.add_argument("name", nargs="?", default="")
    parser_resources.add_argument("--kind", dest="resource_kind", default="host", choices=["host", "lock", "pool"])
    parser_resources.add_argument("--project", default="")
    parser_resources.add_argument("--tags", default="")
    parser_resources.add_argument("--ssh", default="")
    parser_resources.add_argument("--os", default="linux")
    parser_resources.add_argument("--cores", dest="resource_cores", type=float, default=0.0)
    parser_resources.add_argument("--memory-gb", dest="resource_memory_gb", type=float, default=0.0)
    parser_resources.add_argument("--disk-floor-gb", type=float, default=0.0)
    parser_resources.add_argument("--slots", type=int, default=1)
    parser_resources.add_argument("--speed", type=float, default=1.0)
    parser_resources.add_argument("--quota", type=int, default=0)
    parser_resources.add_argument("--window-minutes", type=float, default=0.0)
    parser_plan = parser_commands.add_parser("plan")
    parser_plan.add_argument("action", choices=["load", "done", "list"])
    parser_plan.add_argument("target", nargs="?", default="")
    parser_plan.add_argument("--project", default=os.environ.get("RQ_PROJECT", "default"))
    parser_shadow = parser_commands.add_parser("shadow")
    parser_shadow.add_argument("action", choices=["record", "report"])
    parser_shadow.add_argument("project")
    namespace_arguments = parser_main.parse_args(list_arguments)
    connection_state = store.open_state()
    float_now = time.time()
    str_actor = lease.owner_name(os.getppid())
    int_exit_code = 0
    str_command = namespace_arguments.command
    if str_command == "submit":
        str_description = namespace_arguments.description
        if str_description == "":
            str_description = " ".join(namespace_arguments.command_words)
        int_task_id = create_task(connection_state, namespace_arguments, str_description, 0)
        print(int_task_id)
    elif str_command == "acquire":
        int_exit_code = command_acquire(connection_state, namespace_arguments, False)
    elif str_command == "run":
        int_exit_code = command_acquire(connection_state, namespace_arguments, True)
    elif str_command == "done":
        connection_state.execute("begin immediate")
        lease.finish_task(connection_state, namespace_arguments.id, float_now, namespace_arguments.exit, namespace_arguments.cores, namespace_arguments.memory_gb, "done", "exit " + str(namespace_arguments.exit), str_actor)
        connection_state.execute("commit")
    elif str_command == "status":
        float_now = time.time()
        hygiene.scheduling_pass(connection_state, float_now)
        dict_plan = score.schedule(connection_state, float_now)
        list_entries = []
        for dict_entry in dict_plan["entries"]:
            if namespace_arguments.project == "" or dict_entry["task"]["project"] == namespace_arguments.project:
                list_entries.append(dict_entry)
        list_sorted = list(list_entries)
        list_sorted.sort(key=lambda dict_entry: (dict_entry["task"]["external_id"], dict_entry["task"]["queued_at"], dict_entry["task"]["id"]))
        dict_counters = {}
        dict_positions = {}
        for dict_entry in list_sorted:
            str_queue_key = dict_entry["task"]["source"]
            if dict_entry["task"]["source"] == "shadow":
                str_queue_key = dict_entry["task"]["pin_resource"] + "/" + dict_entry["task"]["external_queue"]
            dict_counters[str_queue_key] = dict_counters.get(str_queue_key, 0) + 1
            dict_positions[dict_entry["task"]["id"]] = str_queue_key.split("/")[-1].replace("rq", "") + "#" + str(dict_counters[str_queue_key])
        if namespace_arguments.json:
            list_output = []
            for dict_entry in list_entries:
                list_output.append({
                    "id": dict_entry["task"]["id"],
                    "rank": dict_entry["rank"],
                    "fifo": dict_positions[dict_entry["task"]["id"]],
                    "project": dict_entry["task"]["project"],
                    "kind": dict_entry["task"]["kind"],
                    "class": dict_entry["task"]["class"],
                    "worktree": short_worktree(dict_entry["task"]["worktree"]),
                    "owner": dict_entry["task"]["owner_name"],
                    "source": dict_entry["task"]["source"],
                    "score": round(dict_entry["score"], 4),
                    "value": dict_entry["value"]["value"],
                    "waited_minutes": round(dict_entry["waited_minutes"], 1),
                    "estimate_minutes": round(dict_entry["estimate_minutes"], 1),
                    "resource": dict_entry["resource"],
                    "expected_start": dict_entry["expected_start"],
                    "fits_now": dict_entry["fits_now"],
                    "pinned": dict_entry["pinned"],
                    "reason": dict_entry["reason"],
                    "flag": dict_entry["task"]["flag"],
                })
            list_running = []
            for dict_task in dict_plan["running"]:
                list_running.append({"id": dict_task["id"], "project": dict_task["project"], "kind": dict_task["kind"], "resource": dict_task["resource"], "started_at": dict_task["started_at"], "worktree": short_worktree(dict_task["worktree"]), "source": dict_task["source"]})
            list_review = []
            for dict_item in hygiene.review(connection_state, float_now):
                list_review.append({"id": dict_item["task"]["id"], "reasons": dict_item["reasons"]})
            print(json.dumps({"now": float_now, "queued": list_output, "running": list_running, "review": list_review}, indent=1))
        else:
            print("resources:")
            for str_name in dict_plan["hosts"]:
                dict_host = dict_plan["hosts"][str_name]
                dict_resource = dict_host["resource"]
                str_measure = "not probed"
                if dict_resource["probed_at"] is not None:
                    str_measure = "busy " + str(round(dict_resource["measured_busy_cores"], 1)) + " cores, " + str(round(dict_resource["measured_free_memory_gb"], 1)) + " GB free, disk " + str(int(dict_resource["measured_free_disk_gb"])) + " GB, probed " + format_minutes((float_now - dict_resource["probed_at"]) / 60) + " ago"
                str_enabled = ""
                if dict_resource["enabled"] == 0:
                    str_enabled = " DISABLED"
                print("  " + str_name.ljust(14) + " " + str(int(dict_resource["cores"])).rjust(3) + " cores " + str(int(dict_resource["memory_gb"])).rjust(4) + " GB  slots " + str(dict_host["lanes_used"]) + "/" + str(dict_resource["slots"]) + "  speed " + str(round(dict_resource["speed"], 2)) + "  [" + dict_resource["tags"] + "]  " + str_measure + str_enabled)
            print("running:")
            for dict_task in dict_plan["running"]:
                if namespace_arguments.project == "" or dict_task["project"] == namespace_arguments.project:
                    print("  #" + str(dict_task["id"]) + " " + dict_task["resource"].ljust(12) + " " + format_minutes((float_now - dict_task["started_at"]) / 60).rjust(6) + "  " + dict_task["class"].ljust(15) + " " + short_worktree(dict_task["worktree"])[:22].ljust(22) + " " + dict_task["kind"][:50] + "  (" + dict_task["source"] + ")")
            print("queued, in the order rq would start them (fifo = position in today's first-come queue of that host):")
            print("  " + "rank".rjust(4) + " " + "id".rjust(5) + " " + "fifo".ljust(10) + " " + "score".rjust(7) + " " + "value".rjust(6) + " " + "waited".rjust(6) + " " + "est".rjust(6) + "  " + "start".ljust(16) + " " + "host".ljust(12) + " " + "class".ljust(15) + " " + "worktree".ljust(22) + " kind")
            for dict_entry in list_entries:
                dict_task = dict_entry["task"]
                str_pin = ""
                if dict_entry["pinned"]:
                    str_pin = " PINNED"
                str_flag = ""
                if dict_task["flag"] != "":
                    str_flag = "  FLAG: " + dict_task["flag"]
                print("  " + str(dict_entry["rank"]).rjust(4) + " " + str(dict_task["id"]).rjust(5) + " " + dict_positions[dict_task["id"]].ljust(10) + " " + str(round(dict_entry["score"], 2)).rjust(7) + " " + str(round(dict_entry["value"]["value"], 1)).rjust(6) + " " + format_minutes(dict_entry["waited_minutes"]).rjust(6) + " " + format_minutes(dict_entry["estimate_minutes"]).rjust(6) + "  " + format_clock(dict_entry["expected_start"], float_now).ljust(16) + " " + dict_entry["resource"].ljust(12) + " " + dict_task["class"].ljust(15) + " " + short_worktree(dict_task["worktree"])[:22].ljust(22) + " " + dict_task["kind"][:50] + str_pin + str_flag)
            list_review = hygiene.review(connection_state, float_now)
            if len(list_review) > 0:
                print("to review (rq review): " + str(len(list_review)) + " task(s)")
        int_exit_code = 0
    elif str_command == "explain":
        int_task_id = namespace_arguments.id
        float_now = time.time()
        dict_task = dict(connection_state.execute("select * from task where id = ?", (int_task_id,)).fetchone())
        print("task " + str(int_task_id) + ": " + dict_task["state"] + ", " + dict_task["project"] + " " + dict_task["kind"] + ", class " + dict_task["class"] + ", worktree " + dict_task["worktree"] + ", owner " + dict_task["owner_name"])
        print("command: " + dict_task["command"])
        if dict_task["state"] == "queued":
            dict_plan = score.schedule(connection_state, float_now)
            for dict_entry in dict_plan["entries"]:
                if dict_entry["task"]["id"] == int_task_id:
                    dict_value = dict_entry["value"]
                    dict_weights = store.load_project(dict_task["project"])["weights"]
                    print("value = class " + str(dict_value["class_weight"]) + " + unblocks " + str(dict_value["unblocks"]) + " x " + str(dict_weights["unblock_weight"]) + " + deadline " + str(dict_value["deadline_boost"]) + " + bump " + str(dict_value["bump"]) + " = " + str(round(dict_value["value"], 2)))
                    print("score = (value " + str(round(dict_value["value"], 2)) + " + aging " + str(dict_weights["aging"]) + " x waited " + str(round(dict_entry["waited_minutes"], 1)) + " min) / estimate " + str(round(max(dict_entry["best_estimate_minutes"], 1.0), 2)) + " min = " + str(round(dict_entry["score"], 3)))
                    if dict_entry["pinned"]:
                        print("pinned: waited more than max_wait " + str(dict_weights["max_wait_minutes"]) + " min, so it goes to the head of its resource")
                    print("rank " + str(dict_entry["rank"]) + " of " + str(len(dict_plan["entries"])) + "; tasks ahead:")
                    for dict_ahead in dict_plan["entries"]:
                        if dict_ahead["rank"] < dict_entry["rank"]:
                            print("  rank " + str(dict_ahead["rank"]) + " #" + str(dict_ahead["task"]["id"]) + " score " + str(round(dict_ahead["score"], 3)) + " " + dict_ahead["task"]["kind"][:60])
                    print("resources (best expected finish first):")
                    for dict_option in dict_entry["options"]:
                        str_blockers = "fits now"
                        if not dict_option["fits_now"]:
                            str_blockers = "; ".join(dict_option["blockers"])
                        print("  " + dict_option["resource"].ljust(14) + " estimate " + format_minutes(dict_option["estimate_minutes"]) + ", start " + format_clock(dict_option["start"], float_now) + ", finish " + format_clock(dict_option["finish"], float_now) + ": " + str_blockers)
                    if len(dict_entry["options"]) == 0:
                        print("  none: " + dict_entry["reason"])
        for row_event in connection_state.execute("select * from event where task_id = ? order by id", (int_task_id,)):
            print("  " + datetime.datetime.fromtimestamp(row_event["at"]).strftime("%m-%d %H:%M:%S") + " " + row_event["action"] + " " + row_event["detail"] + " (" + row_event["actor"] + ")")
        int_exit_code = 0
    elif str_command in ("bump", "class", "unblocks"):
        row_task = connection_state.execute("select * from task where id = ?", (namespace_arguments.id,)).fetchone()
        str_detail = ""
        if str_command == "bump":
            float_bump = row_task["bump"] + float(namespace_arguments.value)
            connection_state.execute("update task set bump = ? where id = ?", (float_bump, namespace_arguments.id))
            str_detail = "bump " + str(row_task["bump"]) + " -> " + str(float_bump)
        elif str_command == "class":
            connection_state.execute("update task set class = ? where id = ?", (namespace_arguments.value, namespace_arguments.id))
            str_detail = "class " + row_task["class"] + " -> " + namespace_arguments.value
        elif namespace_arguments.value.isdigit():
            connection_state.execute("update task set unblocks = ?, unblock_ids = '' where id = ?", (int(namespace_arguments.value), namespace_arguments.id))
            str_detail = "unblocks " + str(row_task["unblocks"]) + " -> " + namespace_arguments.value
        else:
            connection_state.execute("update task set unblocks = 0, unblock_ids = ? where id = ?", (namespace_arguments.value, namespace_arguments.id))
            str_detail = "unblocks plan items " + namespace_arguments.value
        store.log_event(connection_state, float_now, namespace_arguments.id, "priority", str_detail, str_actor)
        print("rq: task " + str(namespace_arguments.id) + " " + str_detail)
    elif str_command == "cancel":
        for int_task_id in namespace_arguments.ids:
            row_task = connection_state.execute("select * from task where id = ?", (int_task_id,)).fetchone()
            if row_task is None or row_task["state"] not in ("queued", "running"):
                print("rq: task " + str(int_task_id) + " is not queued or running")
            elif row_task["owner_name"] != str_actor and not namespace_arguments.admin:
                print("rq: task " + str(int_task_id) + " belongs to " + row_task["owner_name"] + ", not to " + str_actor + " (use --admin)")
                int_exit_code = 1
            else:
                connection_state.execute("begin immediate")
                if row_task["state"] == "running":
                    lease.finish_task(connection_state, int_task_id, float_now, 143, None, None, "released", "cancelled by " + str_actor, str_actor)
                else:
                    connection_state.execute("update task set state = 'dropped', ended_at = ?, reason = ? where id = ?", (float_now, "cancelled by " + str_actor, int_task_id))
                    store.log_event(connection_state, float_now, int_task_id, "drop", "cancelled by " + str_actor, str_actor)
                connection_state.execute("commit")
                if row_task["machine"] == store.machine_name() and row_task["holder_pid"] > 0 and lease.process_alive(row_task["holder_pid"], row_task["holder_start"]):
                    os.kill(row_task["holder_pid"], signal.SIGTERM)
                print("rq: task " + str(int_task_id) + " cancelled")
    elif str_command == "sweep":
        list_dropped, list_granted = hygiene.scheduling_pass(connection_state, float_now)
        for int_task_id, str_reason in list_dropped:
            print("rq: dropped task " + str(int_task_id) + ": " + str_reason)
        for int_task_id in list_granted:
            print("rq: granted task " + str(int_task_id))
        list_flagged = []
        for row_task in connection_state.execute("select id, flag from task where state = 'queued' and flag != '' order by id"):
            list_flagged.append("#" + str(row_task["id"]) + " " + row_task["flag"])
        if len(list_flagged) > 0:
            print("rq: shadow tasks rq would drop: " + "; ".join(list_flagged))
    elif str_command == "review":
        for dict_item in hygiene.review(connection_state, float_now):
            dict_task = dict_item["task"]
            print("#" + str(dict_task["id"]) + " " + dict_task["owner_name"] + " " + short_worktree(dict_task["worktree"]) + " " + dict_task["kind"] + " class " + dict_task["class"] + ": " + "; ".join(dict_item["reasons"]))
            if namespace_arguments.ask:
                str_git_state = ""
                if os.path.isdir(dict_task["worktree"]):
                    str_git_state = git_output(dict_task["worktree"], ["log", "--oneline", "-5"]) + "\n" + git_output(dict_task["worktree"], ["status", "--short"])
                str_prompt = "A shared build queue holds this task. Reply KEEP or DROP and one sentence why. Do not act, only advise.\nTask: " + json.dumps(dict_task) + "\nReview reasons: " + "; ".join(dict_item["reasons"]) + "\nGit state of its worktree:\n" + str_git_state
                process_advice = subprocess.run(["claude", "-p", str_prompt], capture_output=True, text=True, timeout=300)
                print("  advice: " + process_advice.stdout.strip()[:400])
    elif str_command == "costs":
        str_project = namespace_arguments.project
        float_now = time.time()
        dict_kinds = {}
        for row_history in connection_state.execute("select project, kind from history where learned = 1 order by project, kind"):
            dict_kinds[row_history["project"] + "|" + row_history["kind"]] = (row_history["project"], row_history["kind"])
        for row_task in connection_state.execute("select distinct project, kind from task where state in ('queued', 'running')"):
            dict_kinds[row_task["project"] + "|" + row_task["kind"]] = (row_task["project"], row_task["kind"])
        print("kind".ljust(60) + " runs  minutes  source   cores  memory GB")
        for str_key in sorted(dict_kinds):
            str_kind_project, str_kind = dict_kinds[str_key]
            if str_project == "" or str_project == str_kind_project:
                float_minutes, int_runs = score.base_minutes(connection_state, str_kind_project, str_kind)
                float_cores, float_memory = score.task_cost(connection_state, {"project": str_kind_project, "kind": str_kind, "cores": None, "memory_gb": None})
                str_source = "default"
                if int_runs >= 3:
                    str_source = "median"
                print(str_kind[:60].ljust(60) + " " + str(int_runs).rjust(4) + "  " + str(round(float_minutes, 1)).rjust(7) + "  " + str_source.ljust(7) + " " + str(round(float_cores, 1)).rjust(5) + "  " + str(round(float_memory, 1)).rjust(9))
        print("host speed (1.0 = reference; 1.7 = takes 70 % longer):")
        for row_resource in connection_state.execute("select name, speed from resource where kind = 'host' order by name"):
            print("  " + row_resource["name"].ljust(14) + " " + str(round(row_resource["speed"], 3)))
        int_exit_code = 0
    elif str_command == "cycles":
        str_project = namespace_arguments.project
        float_now = time.time()
        list_history = []
        for row_history in connection_state.execute("select * from history order by id"):
            list_history.append(dict(row_history))
        print("minutes, finished runs only: wait = queued to started, run = started to ended, cycle = both")
        for int_window_hours in [3, 24, 168]:
            print("last " + str(int_window_hours) + " hours:")
            dict_groups = {}
            for dict_run in list_history:
                if float_now - dict_run["ended_at"] < int_window_hours * 3600 and (str_project == "" or dict_run["project"] == str_project):
                    str_key = dict_run["kind"] + " @ " + dict_run["resource"]
                    if str_key not in dict_groups:
                        dict_groups[str_key] = []
                    dict_groups[str_key].append(dict_run)
            for str_key in sorted(dict_groups):
                list_wait = []
                list_run = []
                list_cycle = []
                for dict_run in dict_groups[str_key]:
                    list_wait.append((dict_run["started_at"] - dict_run["queued_at"]) / 60)
                    list_run.append((dict_run["ended_at"] - dict_run["started_at"]) / 60)
                    list_cycle.append((dict_run["ended_at"] - dict_run["queued_at"]) / 60)
                print("  " + str_key[:70].ljust(70) + " runs " + str(len(list_cycle)).rjust(4) + "  wait " + str(round(statistics.median(list_wait), 1)).rjust(6) + "  run " + str(round(statistics.median(list_run), 1)).rjust(6) + "  cycle " + str(round(statistics.median(list_cycle), 1)).rjust(6))
        int_exit_code = 0
    elif str_command == "resources":
        float_now = time.time()
        int_exit_code = 0
        str_action = namespace_arguments.action
        if str_action == "list":
            for row_resource in connection_state.execute("select * from resource order by kind, name"):
                str_state = "enabled"
                if row_resource["enabled"] == 0:
                    str_state = "disabled"
                print(row_resource["name"].ljust(20) + " " + row_resource["kind"].ljust(5) + " " + str_state.ljust(8) + " project " + row_resource["project"].ljust(10) + " tags [" + row_resource["tags"] + "] cores " + str(row_resource["cores"]) + " memory " + str(row_resource["memory_gb"]) + " GB slots " + str(row_resource["slots"]) + " speed " + str(row_resource["speed"]) + " ssh " + row_resource["ssh"])
        elif str_action == "add":
            dict_fields = {
                "name": namespace_arguments.name,
                "kind": namespace_arguments.resource_kind,
                "project": namespace_arguments.project,
                "tags": namespace_arguments.tags,
                "ssh": namespace_arguments.ssh,
                "os": namespace_arguments.os,
                "cores": namespace_arguments.resource_cores,
                "memory_gb": namespace_arguments.resource_memory_gb,
                "disk_floor_gb": namespace_arguments.disk_floor_gb,
                "slots": namespace_arguments.slots,
                "speed": namespace_arguments.speed,
                "quota_limit": namespace_arguments.quota,
                "quota_window_minutes": namespace_arguments.window_minutes,
                "enabled": 1,
            }
            upsert_resource(connection_state, dict_fields)
            store.log_event(connection_state, float_now, None, "resource-add", json.dumps(dict_fields), lease.owner_name(os.getppid()))
            print("rq: resource " + namespace_arguments.name + " saved")
        elif str_action in ("disable", "enable"):
            int_enabled = 0
            if str_action == "enable":
                int_enabled = 1
            connection_state.execute("update resource set enabled = ? where name = ?", (int_enabled, namespace_arguments.name))
            store.log_event(connection_state, float_now, None, "resource-" + str_action, namespace_arguments.name, lease.owner_name(os.getppid()))
            print("rq: resource " + namespace_arguments.name + " " + str_action + "d")
        elif str_action == "probe":
            for row_resource in connection_state.execute("select * from resource where kind = 'host' and enabled = 1 order by name").fetchall():
                if namespace_arguments.name == "" or namespace_arguments.name == row_resource["name"]:
                    dict_measure = probe.run_probe(dict(row_resource), {})
                    if dict_measure["error"] == "":
                        probe.record_measurement(connection_state, row_resource["name"], dict_measure, time.time())
                        print(row_resource["name"] + ": " + dict_measure["cores"] + " cores, busy " + dict_measure["busy_cores"] + ", " + dict_measure["free_memory_gb"] + " GB free, disk " + dict_measure["free_disk_gb"] + " GB")
                    else:
                        print(row_resource["name"] + ": probe failed: " + dict_measure["error"][:160])
                        int_exit_code = 1
        elif str_action == "sync":
            dict_project = store.load_project(namespace_arguments.name)
            dict_sync = dict_project.get("sync", {})
            list_synced = []
            if dict_sync.get("hosts_command", "") != "":
                str_hosts_text = subprocess.run(["bash", "-c", dict_sync["hosts_command"]], capture_output=True, text=True).stdout
                dict_hosts_file = json.loads(str_hosts_text)
                dict_os_tags = dict_sync.get("os_tags", {})
                dict_extra_tags = dict_sync.get("extra_tags", {})
                for dict_host in dict_hosts_file[dict_sync.get("hosts_key", "hosts")]:
                    str_name = dict_host["name"]
                    list_tags = []
                    for str_tag in dict_os_tags.get(dict_host.get("os", ""), [dict_host.get("os", "")]):
                        list_tags.append(str_tag)
                    for str_flag_field in dict_sync.get("flag_tags", []):
                        if dict_host.get(str_flag_field, False):
                            list_tags.append(str_flag_field)
                    str_lock_field = dict_sync.get("lock_field", "")
                    str_lock_name = dict_sync.get("lock_name", "lock")
                    if str_lock_field != "" and len(dict_host.get(str_lock_field, [])) > 0:
                        list_tags.append(str_lock_name)
                        upsert_resource(connection_state, {"name": str_lock_name + "@" + str_name, "kind": "lock", "project": namespace_arguments.name, "enabled": 1})
                        list_synced.append(str_lock_name + "@" + str_name)
                    for str_tag in dict_extra_tags.get(str_name, []):
                        list_tags.append(str_tag)
                    str_os = "linux"
                    if "windows" in list_tags:
                        str_os = "windows"
                    if "mac" in list_tags:
                        str_os = "mac"
                    int_enabled = 1
                    if dict_host.get("disabled", False):
                        int_enabled = 0
                    upsert_resource(connection_state, {
                        "name": str_name,
                        "kind": "host",
                        "project": namespace_arguments.name,
                        "tags": ",".join(list_tags),
                        "ssh": dict_host.get(dict_sync.get("ssh_field", "ssh"), ""),
                        "os": str_os,
                        "slots": int(dict_host.get(dict_sync.get("slots_field", "slots"), 1)),
                        "disk_floor_gb": float(dict_host.get(dict_sync.get("disk_floor_field", "disk_floor_gb"), 0)),
                        "enabled": int_enabled,
                    })
                    list_synced.append(str_name)
            for dict_declared in dict_project.get("resources", []):
                dict_fields = dict(dict_declared)
                dict_fields["project"] = namespace_arguments.name
                if "tags" in dict_fields and not isinstance(dict_fields["tags"], str):
                    dict_fields["tags"] = ",".join(dict_fields["tags"])
                if "enabled" in dict_fields:
                    dict_fields["enabled"] = int(dict_fields["enabled"])
                upsert_resource(connection_state, dict_fields)
                list_synced.append(dict_fields["name"])
            for row_resource in connection_state.execute("select name from resource where project = ? and enabled = 1", (namespace_arguments.name,)).fetchall():
                if row_resource["name"] not in list_synced:
                    connection_state.execute("update resource set enabled = 0 where name = ?", (row_resource["name"],))
                    print("rq: " + row_resource["name"] + " is no longer in the project's host list: disabled")
            store.log_event(connection_state, float_now, None, "resource-sync", namespace_arguments.name + ": " + ", ".join(list_synced), lease.owner_name(os.getppid()))
            print("rq: synced " + ", ".join(list_synced))
    elif str_command == "plan":
        if namespace_arguments.action == "load":
            handle_plan = open(namespace_arguments.target, "rb")
            dict_plan_file = tomllib.load(handle_plan)
            handle_plan.close()
            for dict_item in dict_plan_file.get("item", []):
                int_done = 0
                if dict_item.get("done", False):
                    int_done = 1
                connection_state.execute(
                    "insert or replace into plan_item (project, id, title, depends_on, done) values (?, ?, ?, ?, ?)",
                    (namespace_arguments.project, dict_item["id"], dict_item.get("title", ""), ",".join(dict_item.get("depends_on", [])), int_done),
                )
            store.log_event(connection_state, float_now, None, "plan-load", namespace_arguments.target, str_actor)
            print("rq: plan loaded for " + namespace_arguments.project + " (" + str(len(dict_plan_file.get("item", []))) + " items)")
        elif namespace_arguments.action == "done":
            connection_state.execute("update plan_item set done = 1 where project = ? and id = ?", (namespace_arguments.project, namespace_arguments.target))
            store.log_event(connection_state, float_now, None, "plan-done", namespace_arguments.target, str_actor)
        else:
            for row_item in connection_state.execute("select * from plan_item where project = ? order by id", (namespace_arguments.project,)):
                print(row_item["id"].ljust(16) + " done " + str(row_item["done"]) + " depends on [" + row_item["depends_on"] + "] " + row_item["title"])
    elif str_command == "shadow":
        if namespace_arguments.action == "record":
            str_project = namespace_arguments.project
            dict_project = store.load_project(str_project)
            dict_shadow = dict_project.get("shadow", {})
            list_report = []
            for str_host in dict_shadow.get("hosts", []):
                row_resource = connection_state.execute("select * from resource where name = ?", (str_host,)).fetchone()
                if row_resource is None:
                    list_report.append(str_host + ": not a resource (run rq resources sync " + str_project + ")")
                elif row_resource["enabled"] == 0:
                    list_report.append(str_host + ": disabled, not observed")
                else:
                    dict_measure = probe.run_probe(dict(row_resource), dict_shadow)
                    if dict_measure["error"] != "":
                        list_report.append(str_host + ": unreachable (" + dict_measure["error"][:120] + ")")
                    else:
                        connection_state.execute("begin immediate")
                        probe.record_measurement(connection_state, str_host, dict_measure, float_now)
                        probe.apply_observation(connection_state, str_project, str_host, dict_measure, float_now)
                        connection_state.execute("commit")
                        list_report.append(str_host + ": " + str(len(dict_measure["tickets"])) + " ticket(s), " + str(len(dict_measure["slots"])) + " busy slot(s)")
            connection_state.execute("begin immediate")
            hygiene.sweep(connection_state, float_now)
            dict_plan = score.schedule(connection_state, float_now)
            dict_fifo = {}
            list_shadow_entries = []
            for dict_entry in dict_plan["entries"]:
                if dict_entry["task"]["source"] == "shadow" and dict_entry["task"]["project"] == str_project:
                    list_shadow_entries.append(dict_entry)
            list_shadow_entries.sort(key=lambda dict_entry: dict_entry["task"]["external_id"])
            for dict_entry in list_shadow_entries:
                str_queue_key = dict_entry["task"]["pin_resource"] + "/" + dict_entry["task"]["external_queue"]
                dict_fifo[str_queue_key] = dict_fifo.get(str_queue_key, 0) + 1
                float_base, int_runs = score.base_minutes(connection_state, str_project, dict_entry["task"]["kind"])
                if dict_entry["expected_start"] is not None:
                    connection_state.execute(
                        "insert into prediction (task_id, at, predicted_start, rank, fifo_position, kind_runs) values (?, ?, ?, ?, ?, ?)",
                        (dict_entry["task"]["id"], float_now, dict_entry["expected_start"], dict_entry["rank"], dict_fifo[str_queue_key], int_runs),
                    )
            connection_state.execute("commit")
            for str_line in list_report:
                print("rq shadow: " + str_line)
        else:
            str_project = namespace_arguments.project
            float_now = time.time()
            list_rows = []
            for row_task in connection_state.execute(
                "select * from task where project = ? and source = 'shadow' and started_at is not null and started_at > queued_at order by started_at", (str_project,)
            ):
                dict_task = dict(row_task)
                row_prediction = connection_state.execute(
                    "select * from prediction where task_id = ? and at < ? order by at limit 1", (dict_task["id"], dict_task["started_at"])
                ).fetchone()
                if row_prediction is not None:
                    float_real_wait = (dict_task["started_at"] - row_prediction["at"]) / 60
                    float_predicted_wait = (row_prediction["predicted_start"] - row_prediction["at"]) / 60
                    float_error = abs(float_predicted_wait - float_real_wait) / max(float_real_wait, 5.0)
                    list_rows.append({"task": dict_task, "prediction": dict(row_prediction), "real": float_real_wait, "predicted": float_predicted_wait, "error": float_error})
            print("expected start against the real start, first prediction of each run that was seen waiting:")
            dict_by_kind = {}
            for dict_row in list_rows:
                str_group = "kinds with fewer than 3 runs"
                if dict_row["prediction"]["kind_runs"] >= 3:
                    str_group = dict_row["task"]["kind"]
                if str_group not in dict_by_kind:
                    dict_by_kind[str_group] = []
                dict_by_kind[str_group].append(dict_row)
            int_hits_learned = 0
            int_total_learned = 0
            for str_group in sorted(dict_by_kind):
                list_errors = []
                int_hits = 0
                for dict_row in dict_by_kind[str_group]:
                    list_errors.append(dict_row["error"])
                    if dict_row["error"] <= 0.3:
                        int_hits = int_hits + 1
                if str_group != "kinds with fewer than 3 runs":
                    int_hits_learned = int_hits_learned + int_hits
                    int_total_learned = int_total_learned + len(list_errors)
                print("  " + str_group[:60].ljust(60) + " runs " + str(len(list_errors)).rjust(3) + "  within 30 %: " + str(int_hits).rjust(3) + "  median error " + str(int(round(statistics.median(list_errors) * 100))) + " %")
            if int_total_learned > 0:
                print("kinds with 3+ runs: " + str(int_hits_learned) + " of " + str(int_total_learned) + " starts within 30 % of the prediction")
            int_reordered = 0
            int_passes = 0
            for row_pass in connection_state.execute(
                "select at, count(*) as n, sum(case when rank_in_host != fifo_position then 1 else 0 end) as moved from (select p.at, p.fifo_position, row_number() over (partition by p.at, t.pin_resource, t.external_queue order by p.rank) as rank_in_host from prediction p join task t on t.id = p.task_id where t.project = ?) group by at",
                (str_project,),
            ):
                int_passes = int_passes + 1
                if row_pass["moved"] > 0:
                    int_reordered = int_reordered + 1
            print("observation passes: " + str(int_passes) + "; passes where rq would have reordered a host queue: " + str(int_reordered))
            list_history = []
            for row_history in connection_state.execute("select kind, count(*) as n from history where project = ? and source = 'shadow' group by kind order by n desc", (str_project,)):
                list_history.append(row_history["kind"] + " " + str(row_history["n"]))
            print("observed runs per kind: " + ", ".join(list_history))
            int_exit_code = 0
    return int_exit_code
