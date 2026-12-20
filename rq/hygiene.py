import os
import subprocess

from rq import lease
from rq import score
from rq import store


def sweep(connection_state, float_now):
    str_machine = store.machine_name()
    dict_reasons = {}
    list_live = []
    for row_task in connection_state.execute("select * from task where state in ('queued', 'running') order by queued_at, id"):
        list_live.append(dict(row_task))
    for dict_task in list_live:
        dict_weights = store.load_project(dict_task["project"])["weights"]
        if dict_task["source"] == "rq":
            if dict_task["machine"] == str_machine:
                if dict_task["holder_pid"] > 0 and not lease.process_alive(dict_task["holder_pid"], dict_task["holder_start"]):
                    dict_reasons[dict_task["id"]] = "owner gone (client process " + str(dict_task["holder_pid"]) + " ended)"
                elif dict_task["owner_pid"] > 0 and not lease.process_alive(dict_task["owner_pid"], dict_task["owner_start"]):
                    dict_reasons[dict_task["id"]] = "owner gone (process " + str(dict_task["owner_pid"]) + " ended)"
            if dict_task["id"] not in dict_reasons and dict_task["heartbeat_at"] is not None:
                if float_now - dict_task["heartbeat_at"] > dict_weights["lease_timeout_seconds"]:
                    dict_reasons[dict_task["id"]] = "heartbeat lost for " + str(int(float_now - dict_task["heartbeat_at"])) + " s"
    dict_merged_cache = {}
    dict_newest_by_signature = {}
    for dict_task in list_live:
        if dict_task["state"] == "queued" and dict_task["id"] not in dict_reasons:
            dict_project = store.load_project(dict_task["project"])
            str_worktree = dict_task["worktree"]
            if str_worktree.startswith("/") and not os.path.isdir(str_worktree):
                dict_reasons[dict_task["id"]] = "worktree deleted (" + str_worktree + ")"
            elif str_worktree.startswith("/") and dict_task["commit_sha"] != "" and dict_task["own_commits"] > 0 and dict_project.get("base_branch", "") != "":
                str_base = dict_project["base_branch"]
                str_cache_key = str_worktree + "|" + dict_task["commit_sha"]
                if str_cache_key not in dict_merged_cache:
                    bool_merged = False
                    if dict_task["branch"] != "" and dict_task["branch"] != str_base.split("/")[-1]:
                        process_git = subprocess.run(
                            ["git", "-C", str_worktree, "merge-base", "--is-ancestor", dict_task["commit_sha"], str_base],
                            capture_output=True,
                        )
                        bool_merged = process_git.returncode == 0
                        if bool_merged:
                            str_dirty = subprocess.run(
                                ["git", "-C", str_worktree, "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True
                            ).stdout.strip()
                            bool_merged = str_dirty == ""
                    dict_merged_cache[str_cache_key] = bool_merged
                if dict_merged_cache[str_cache_key]:
                    dict_reasons[dict_task["id"]] = "branch " + dict_task["branch"] + " already in " + str_base
            if dict_task["id"] not in dict_reasons and dict_task["worktree"] != "":
                str_signature = dict_task["project"] + "|" + dict_task["worktree"] + "|" + dict_task["kind"] + "|" + dict_task["source"]
                if str_signature in dict_newest_by_signature:
                    dict_older = dict_newest_by_signature[str_signature]
                    dict_reasons[dict_older["id"]] = "superseded by task " + str(dict_task["id"]) + " (same worktree and kind)"
                dict_newest_by_signature[str_signature] = dict_task
    dict_plan = score.schedule(connection_state, float_now)
    for dict_entry in dict_plan["entries"]:
        if len(dict_entry["candidate_names"]) == 0 and dict_entry["task"]["id"] not in dict_reasons:
            dict_reasons[dict_entry["task"]["id"]] = "no enabled resource matches its requirements"
    list_dropped = []
    for dict_task in list_live:
        if dict_task["id"] in dict_reasons:
            str_reason = dict_reasons[dict_task["id"]]
            if dict_task["source"] != "rq":
                if dict_task["flag"] != str_reason:
                    connection_state.execute("update task set flag = ? where id = ?", (str_reason, dict_task["id"]))
                    store.log_event(connection_state, float_now, dict_task["id"], "would-drop", str_reason, "sweep")
            elif dict_task["state"] == "running":
                lease.finish_task(connection_state, dict_task["id"], float_now, 143, None, None, "released", str_reason, "sweep")
                list_dropped.append((dict_task["id"], str_reason))
            else:
                connection_state.execute(
                    "update task set state = 'dropped', ended_at = ?, reason = ? where id = ?", (float_now, str_reason, dict_task["id"])
                )
                store.log_event(connection_state, float_now, dict_task["id"], "drop", str_reason, "sweep")
                list_dropped.append((dict_task["id"], str_reason))
        elif dict_task["source"] != "rq" and dict_task["flag"] != "":
            connection_state.execute("update task set flag = '' where id = ?", (dict_task["id"],))
    return list_dropped


def scheduling_pass(connection_state, float_now):
    connection_state.execute("begin immediate")
    list_dropped = sweep(connection_state, float_now)
    list_granted = score.grant(connection_state, float_now)
    connection_state.execute("commit")
    return list_dropped, list_granted


def review(connection_state, float_now):
    list_queued = []
    for row_task in connection_state.execute("select * from task where state = 'queued' order by queued_at, id"):
        list_queued.append(dict(row_task))
    list_review = []
    for dict_task in list_queued:
        dict_weights = store.load_project(dict_task["project"])["weights"]
        float_waited_minutes = (float_now - dict_task["queued_at"]) / 60
        float_class_weight = dict_weights["class_weights"].get(dict_task["class"], dict_weights["class_weights"]["normal"])
        list_reasons = []
        if float_waited_minutes > dict_weights["review_after_minutes"]:
            list_reasons.append("queued for " + str(int(float_waited_minutes)) + " min")
        if float_class_weight <= dict_weights["class_weights"]["normal"] and len(list_queued) > dict_weights["review_queue_length"]:
            list_reasons.append("class " + dict_task["class"] + " while " + str(len(list_queued)) + " tasks are queued")
        if dict_task["flag"] != "":
            list_reasons.append("would drop: " + dict_task["flag"])
        if len(list_reasons) > 0:
            list_review.append({"task": dict_task, "reasons": list_reasons, "waited_minutes": float_waited_minutes})
    return list_review
