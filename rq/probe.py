import base64
import os
import re
import subprocess
import time

from rq import lease
from rq import score
from rq import store

str_probe_directory = os.path.join(store.str_repository_root, "probes")


def run_probe(dict_resource, dict_shadow):
    list_queue_dirs = dict_shadow.get("queue_dirs", [])
    str_slot_root = dict_shadow.get("slot_root", "")
    str_os = dict_resource["os"]
    if str_os == "":
        str_os = "linux"
    str_probe_name = dict_resource["probe"]
    if str_probe_name == "":
        str_probe_name = str_os
    str_extension = ".sh"
    if str_os == "windows":
        str_extension = ".ps1"
    handle_script = open(os.path.join(str_probe_directory, str_probe_name + str_extension))
    str_script = handle_script.read()
    handle_script.close()
    list_command = []
    str_input = ""
    if str_os == "windows":
        str_queue_literal = ""
        for str_queue in list_queue_dirs:
            str_queue_literal = str_queue_literal + ", '" + str_queue.replace("/", "\\") + "'"
        str_prefix = "$list_rq_queue_dirs = @(" + str_queue_literal[2:] + ")\n$str_rq_slot_root = '" + str_slot_root.replace("/", "\\") + "'\n"
        str_encoded = base64.b64encode((str_prefix + str_script).encode("utf-16-le")).decode("ascii")
        list_command = ["powershell", "-NoProfile", "-EncodedCommand", str_encoded]
    else:
        str_input = "RQ_QUEUE_DIRS='" + " ".join(list_queue_dirs) + "'\nRQ_SLOT_ROOT='" + str_slot_root + "'\n" + str_script
        list_command = ["bash", "-s"]
    if dict_resource["ssh"] != "":
        str_remote = " ".join(list_command)
        list_command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", dict_resource["ssh"], str_remote]
    float_before = time.time()
    str_stdout = ""
    str_stderr = ""
    try:
        process_probe = subprocess.run(list_command, input=str_input, capture_output=True, text=True, timeout=90)
        str_stdout = process_probe.stdout
        str_stderr = process_probe.stderr
    except subprocess.TimeoutExpired:
        str_stderr = "probe timed out after 90 s"
    float_after = time.time()
    dict_measure = {"tickets": [], "slots": [], "error": "", "observed_at": (float_before + float_after) / 2}
    for str_line in str_stdout.splitlines():
        list_fields = str_line.rstrip("\r").split("\t")
        if list_fields[0] == "ticket" and len(list_fields) >= 4:
            dict_measure["tickets"].append({"queue": list_fields[1].replace("\\", "/"), "name": list_fields[2], "owner": list_fields[3]})
        elif list_fields[0] == "slot" and len(list_fields) >= 4:
            dict_measure["slots"].append({"name": list_fields[1], "kind": list_fields[2], "owner": list_fields[3]})
        elif len(list_fields) == 2:
            dict_measure[list_fields[0]] = list_fields[1]
    if "cores" not in dict_measure:
        dict_measure["error"] = (str_stderr.strip() + " " + str_stdout.strip())[:300]
    return dict_measure


def record_measurement(connection_state, str_name, dict_measure, float_now):
    if dict_measure["error"] == "":
        connection_state.execute(
            "update resource set measured_busy_cores = ?, measured_free_memory_gb = ?, measured_free_disk_gb = ?, probed_at = ?, cores = case when cores > 0 then cores else ? end, memory_gb = case when memory_gb > 0 then memory_gb else ? end where name = ?",
            (
                float(dict_measure["busy_cores"]),
                float(dict_measure["free_memory_gb"]),
                float(dict_measure["free_disk_gb"]),
                float_now,
                float(dict_measure["cores"]),
                float(dict_measure["total_memory_gb"]),
                str_name,
            ),
        )


def ticket_time(str_ticket_name):
    float_stamp = float(str_ticket_name.split("-")[0])
    float_unix = float_stamp / 1e9
    if float_stamp < 1e18:
        float_unix = (float_stamp - 621355968000000000) / 1e7
    return float_unix


def class_for(dict_project, str_worktree_name, str_queue):
    str_class = dict_project.get("shadow", {}).get("queue_classes", {}).get(str_queue, "")
    for dict_rule in dict_project.get("classes", []):
        if str_class == "" and re.search(dict_rule["worktree"], str_worktree_name):
            str_class = dict_rule["class"]
    if str_class == "":
        str_class = "normal"
    return str_class


def worktree_details(dict_project, str_worktree_name):
    str_root = os.path.expanduser(dict_project.get("shadow", {}).get("worktree_root", ""))
    dict_details = {"worktree": str_worktree_name, "branch": "", "commit_sha": "", "own_commits": 0}
    if str_root != "":
        dict_details["worktree"] = os.path.join(str_root, str_worktree_name)
        if os.path.isdir(dict_details["worktree"]):
            dict_details["branch"] = subprocess.run(
                ["git", "-C", dict_details["worktree"], "branch", "--show-current"], capture_output=True, text=True
            ).stdout.strip()
            dict_details["commit_sha"] = subprocess.run(
                ["git", "-C", dict_details["worktree"], "rev-parse", "HEAD"], capture_output=True, text=True
            ).stdout.strip()
            dict_details["own_commits"] = store.own_commit_count(dict_details["worktree"], dict_project.get("base_branch", ""))
    return dict_details


def apply_observation(connection_state, str_project, str_host, dict_measure, float_now):
    dict_project = store.load_project(str_project)
    dict_shadow = dict_project.get("shadow", {})
    list_light_queues = dict_shadow.get("light_queues", [])
    float_started_offset = 0.0
    if "now_local" in dict_measure:
        list_clock = dict_measure["now_local"].split(" ")[1].split(":")
        float_started_offset = int(list_clock[0]) * 60 + int(list_clock[1]) + int(list_clock[2]) / 60
    dict_live = {}
    for row_task in connection_state.execute(
        "select * from task where source = 'shadow' and project = ? and pin_resource = ? and state in ('queued', 'running') order by id",
        (str_project, str_host),
    ):
        dict_live[row_task["external_id"]] = dict(row_task)
    list_slot_owners = []
    for dict_slot in dict_measure["slots"]:
        str_owner = dict_slot["owner"]
        str_since = ""
        if " since " in str_owner:
            str_since = str_owner.rsplit(" since ", 1)[1].strip()
            str_owner = str_owner.rsplit(" since ", 1)[0]
        list_slot_owners.append({"owner": str_owner.strip(), "since": str_since, "kind": dict_slot["kind"], "slot": dict_slot["name"]})
    list_seen = []
    for dict_ticket in sorted(dict_measure["tickets"], key=lambda dict_item: (dict_item["queue"], dict_item["name"])):
        str_external_id = str_host + "/" + dict_ticket["queue"] + "/" + dict_ticket["name"]
        list_seen.append(str_external_id)
        if str_external_id not in dict_live:
            str_owner = dict_ticket["owner"].strip()
            str_worktree_name = str_owner.split(" ")[0]
            str_command = str_owner[len(str_worktree_name):].strip()
            str_kind, dict_rule = score.derive_kind(dict_project, str_command)
            dict_details = worktree_details(dict_project, str_worktree_name)
            int_light = 0
            if dict_ticket["queue"] in list_light_queues or dict_rule.get("light", False):
                int_light = 1
            connection_state.execute(
                "insert into task (project, kind, command, worktree, branch, commit_sha, own_commits, owner_name, class, pin_resource, light, state, queued_at, heartbeat_at, source, external_id, external_queue) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, 'shadow', ?, ?)",
                (
                    str_project,
                    str_kind,
                    str_owner,
                    dict_details["worktree"],
                    dict_details["branch"],
                    dict_details["commit_sha"],
                    dict_details["own_commits"],
                    str_worktree_name,
                    class_for(dict_project, str_worktree_name, dict_ticket["queue"]),
                    str_host,
                    int_light,
                    ticket_time(dict_ticket["name"]),
                    dict_measure["observed_at"],
                    str_external_id,
                    dict_ticket["queue"],
                ),
            )
            dict_live[str_external_id] = dict(connection_state.execute("select * from task where external_id = ? order by id desc", (str_external_id,)).fetchone())
        else:
            connection_state.execute("update task set heartbeat_at = ? where id = ?", (dict_measure["observed_at"], dict_live[str_external_id]["id"]))
    list_running_ids = []
    for dict_slot_owner in list_slot_owners:
        dict_match = {}
        list_owner_matches = []
        for str_external_id in dict_live:
            dict_task = dict_live[str_external_id]
            if dict_task["command"] == dict_slot_owner["owner"] and dict_task["id"] not in list_running_ids:
                list_owner_matches.append(dict_task)
        list_owner_matches.sort(key=lambda dict_task: (dict_task["state"] != "running", dict_task["queued_at"], dict_task["id"]))
        if len(list_owner_matches) > 0:
            dict_match = list_owner_matches[0]
        float_started_at = dict_measure["observed_at"]
        if dict_slot_owner["since"] != "" and "now_local" in dict_measure:
            list_since = dict_slot_owner["since"].split(":")
            float_minutes_ago = (float_started_offset - (int(list_since[0]) * 60 + int(list_since[1]))) % 1440
            float_started_at = dict_measure["observed_at"] - float_minutes_ago * 60
        if len(dict_match) == 0:
            str_worktree_name = dict_slot_owner["owner"].split(" ")[0]
            str_command = dict_slot_owner["owner"][len(str_worktree_name):].strip()
            str_kind, dict_rule = score.derive_kind(dict_project, str_command)
            dict_details = worktree_details(dict_project, str_worktree_name)
            str_external_id = str_host + "/" + dict_slot_owner["slot"] + "/" + str(int(float_started_at))
            str_queue = ""
            if dict_slot_owner["kind"] == "ci":
                str_queue = dict_shadow.get("ci_queue", "")
            connection_state.execute(
                "insert into task (project, kind, command, worktree, branch, commit_sha, own_commits, owner_name, class, pin_resource, light, state, resource, queued_at, started_at, heartbeat_at, source, external_id, external_queue) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, 'shadow', ?, '')",
                (
                    str_project,
                    str_kind,
                    dict_slot_owner["owner"],
                    dict_details["worktree"],
                    dict_details["branch"],
                    dict_details["commit_sha"],
                    dict_details["own_commits"],
                    str_worktree_name,
                    class_for(dict_project, str_worktree_name, str_queue),
                    str_host,
                    int(dict_slot_owner["kind"] == "light"),
                    str_host,
                    float_started_at,
                    float_started_at,
                    dict_measure["observed_at"],
                    str_external_id,
                ),
            )
            dict_match = dict(connection_state.execute("select * from task where external_id = ? order by id desc", (str_external_id,)).fetchone())
            dict_live[str_external_id] = dict_match
            store.log_event(connection_state, float_now, dict_match["id"], "observed-running", dict_slot_owner["slot"], "shadow")
        elif dict_match["state"] == "queued":
            if float_started_at < dict_match["queued_at"]:
                float_started_at = dict_match["queued_at"]
            connection_state.execute(
                "update task set state = 'running', resource = ?, started_at = ?, heartbeat_at = ? where id = ?",
                (str_host, float_started_at, dict_measure["observed_at"], dict_match["id"]),
            )
            store.log_event(connection_state, float_now, dict_match["id"], "observed-start", dict_slot_owner["slot"], "shadow")
        else:
            connection_state.execute("update task set heartbeat_at = ? where id = ?", (dict_measure["observed_at"], dict_match["id"]))
        list_running_ids.append(dict_match["id"])
    for str_external_id in dict_live:
        dict_task = dict(connection_state.execute("select * from task where id = ?", (dict_live[str_external_id]["id"],)).fetchone())
        if dict_task["state"] == "running" and dict_task["id"] not in list_running_ids:
            float_last_seen = dict_task["heartbeat_at"]
            float_end = float_last_seen + (dict_measure["observed_at"] - float_last_seen) / 2
            connection_state.execute("update task set heartbeat_at = null where id = ?", (dict_task["id"],))
            lease.finish_task(connection_state, dict_task["id"], float_end, 0, None, None, "done", "slot released on the host", "shadow")
        elif dict_task["state"] == "queued" and str_external_id not in list_seen:
            connection_state.execute(
                "update task set state = 'vanished', ended_at = ?, reason = 'left the host queue between two observations' where id = ?",
                (dict_measure["observed_at"], dict_task["id"]),
            )
