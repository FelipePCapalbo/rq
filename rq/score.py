import re
import statistics

from rq import store


def rule_for_kind(dict_project, str_kind):
    dict_found = {}
    list_parts = str_kind.split(":")
    str_rule_name = ""
    if len(list_parts) >= 2:
        str_rule_name = list_parts[1]
    for dict_rule in dict_project["kinds"]:
        if len(dict_found) == 0 and dict_rule.get("name", "") == str_rule_name:
            dict_found = dict_rule
    return dict_found


def derive_kind(dict_project, str_command):
    str_kind = dict_project["name"] + ":other"
    dict_matched_rule = {}
    for dict_rule in dict_project["kinds"]:
        if len(dict_matched_rule) == 0:
            match_command = re.search(dict_rule.get("pattern", "$^"), str_command)
            if match_command is not None:
                dict_matched_rule = dict_rule
                str_kind = dict_project["name"] + ":" + dict_rule["name"]
                if match_command.groups() and match_command.group(1):
                    str_kind = str_kind + ":" + " ".join(match_command.group(1).split())
    return str_kind, dict_matched_rule


def base_minutes(connection_state, str_project, str_kind):
    list_minutes = []
    for row_history in connection_state.execute(
        "select normalized_minutes from history where project = ? and kind = ? and learned = 1 order by id",
        (str_project, str_kind),
    ):
        list_minutes.append(row_history["normalized_minutes"])
    float_minutes = 0.0
    if len(list_minutes) >= 3:
        float_minutes = statistics.median(list_minutes)
    else:
        dict_project = store.load_project(str_project)
        dict_rule = rule_for_kind(dict_project, str_kind)
        float_minutes = float(dict_rule.get("default_minutes", dict_project["weights"]["default_minutes"]))
    return float_minutes, len(list_minutes)


def estimate_minutes(connection_state, dict_task, dict_resource):
    float_base, int_runs = base_minutes(connection_state, dict_task["project"], dict_task["kind"])
    return float_base * dict_resource["speed"]


def task_cost(connection_state, dict_task):
    dict_project = store.load_project(dict_task["project"])
    dict_rule = rule_for_kind(dict_project, dict_task["kind"])
    float_cores = float(dict_rule.get("cores", dict_project["weights"]["default_cores"]))
    float_memory = float(dict_rule.get("memory_gb", dict_project["weights"]["default_memory_gb"]))
    row_cost = connection_state.execute(
        "select cores, memory_gb from cost where project = ? and kind = ?", (dict_task["project"], dict_task["kind"])
    ).fetchone()
    if row_cost is not None:
        float_cores = row_cost["cores"]
        float_memory = row_cost["memory_gb"]
    if dict_task["cores"] is not None:
        float_cores = dict_task["cores"]
    if dict_task["memory_gb"] is not None:
        float_memory = dict_task["memory_gb"]
    return float_cores, float_memory


def task_value(connection_state, dict_task, float_now):
    dict_weights = store.load_project(dict_task["project"])["weights"]
    float_class_weight = dict_weights["class_weights"].get(dict_task["class"], dict_weights["class_weights"]["normal"])
    int_unblocks = dict_task["unblocks"]
    list_plan_ids = store.split_list(dict_task["unblock_ids"])
    if len(list_plan_ids) > 0:
        dict_dependents = {}
        for row_item in connection_state.execute(
            "select id, depends_on, done from plan_item where project = ?", (dict_task["project"],)
        ):
            for str_dependency in store.split_list(row_item["depends_on"]):
                if str_dependency not in dict_dependents:
                    dict_dependents[str_dependency] = []
                if row_item["done"] == 0:
                    dict_dependents[str_dependency].append(row_item["id"])
        list_frontier = list(list_plan_ids)
        list_seen = []
        while len(list_frontier) > 0:
            str_current = list_frontier.pop(0)
            for str_dependent in dict_dependents.get(str_current, []):
                if str_dependent not in list_seen and str_dependent not in list_plan_ids:
                    list_seen.append(str_dependent)
                    list_frontier.append(str_dependent)
        int_unblocks = int_unblocks + len(list_seen)
    float_deadline_boost = 0.0
    if dict_task["deadline"] is not None:
        float_minutes_left = (dict_task["deadline"] - float_now) / 60
        float_closeness = 1 - float_minutes_left / dict_weights["deadline_horizon_minutes"]
        if float_closeness > 1:
            float_closeness = 1.0
        if float_closeness < 0:
            float_closeness = 0.0
        float_deadline_boost = dict_weights["deadline_weight"] * float_closeness
    float_value = float_class_weight + dict_weights["unblock_weight"] * int_unblocks + float_deadline_boost + dict_task["bump"]
    return {
        "class_weight": float_class_weight,
        "unblocks": int_unblocks,
        "unblock_points": dict_weights["unblock_weight"] * int_unblocks,
        "deadline_boost": round(float_deadline_boost, 3),
        "bump": dict_task["bump"],
        "value": float_value,
    }


def resolve_lock(str_lock, str_host):
    str_resolved = str_lock + "@" + str_host
    if "@" in str_lock:
        str_resolved = str_lock
    return str_resolved


def schedule(connection_state, float_now):
    dict_resources = {}
    for row_resource in connection_state.execute("select * from resource order by name"):
        dict_resources[row_resource["name"]] = dict(row_resource)
    list_running = []
    for row_task in connection_state.execute("select * from task where state = 'running' order by started_at, id"):
        list_running.append(dict(row_task))
    list_queued = []
    for row_task in connection_state.execute("select * from task where state = 'queued' order by queued_at, id"):
        list_queued.append(dict(row_task))
    dict_hosts = {}
    for str_name in dict_resources:
        dict_resource = dict_resources[str_name]
        if dict_resource["kind"] == "host":
            float_probe_age = -1.0
            if dict_resource["probed_at"] is not None:
                float_probe_age = float_now - dict_resource["probed_at"]
            bool_fresh_probe = float_probe_age >= 0 and float_probe_age < store.dict_default_weights["probe_max_age_seconds"]
            int_light_lanes = int(dict_resource["cores"] * store.dict_default_weights["light_share"])
            if int_light_lanes < 1:
                int_light_lanes = 1
            list_lanes = []
            for int_lane in range(max(1, dict_resource["slots"])):
                list_lanes.append(float_now)
            dict_hosts[str_name] = {
                "resource": dict_resource,
                "fresh_probe": bool_fresh_probe,
                "lanes": list_lanes,
                "lanes_used": 0,
                "light_lanes": int_light_lanes,
                "light_busy": 0,
                "used_cores": 0.0,
                "used_memory_gb": 0.0,
                "running_worktrees": [],
                "reserved_by": 0,
                "running_ids": [],
            }
    dict_lock_free_at = {}
    for dict_task in list_running:
        if dict_task["resource"] in dict_hosts:
            dict_host = dict_hosts[dict_task["resource"]]
            float_cores, float_memory = task_cost(connection_state, dict_task)
            float_end = dict_task["started_at"] + estimate_minutes(connection_state, dict_task, dict_host["resource"]) * 60
            if float_end < float_now + 60:
                float_end = float_now + 60
            dict_host["running_ids"].append(dict_task["id"])
            dict_host["used_cores"] = dict_host["used_cores"] + float_cores
            dict_host["used_memory_gb"] = dict_host["used_memory_gb"] + float_memory
            dict_host["running_worktrees"].append(dict_task["project"] + "|" + dict_task["worktree"])
            if dict_task["light"] == 1:
                dict_host["light_busy"] = dict_host["light_busy"] + 1
            else:
                if dict_host["lanes_used"] < len(dict_host["lanes"]):
                    dict_host["lanes"][dict_host["lanes_used"]] = float_end
                else:
                    dict_host["lanes"].append(float_end)
                dict_host["lanes_used"] = dict_host["lanes_used"] + 1
            for str_lock in store.split_list(dict_task["held_locks"]):
                dict_lock_free_at[str_lock] = max(dict_lock_free_at.get(str_lock, float_now), float_end)
    for str_name in dict_hosts:
        dict_host = dict_hosts[str_name]
        dict_resource = dict_host["resource"]
        dict_host["lanes"].sort()
        float_busy_cores = dict_host["used_cores"]
        float_free_memory = dict_resource["memory_gb"] - dict_host["used_memory_gb"]
        bool_disk_ok = True
        if dict_host["fresh_probe"]:
            if dict_resource["measured_busy_cores"] is not None and dict_resource["measured_busy_cores"] > float_busy_cores:
                float_busy_cores = dict_resource["measured_busy_cores"]
            if dict_resource["measured_free_memory_gb"] is not None and dict_resource["measured_free_memory_gb"] < float_free_memory:
                float_free_memory = dict_resource["measured_free_memory_gb"]
            if dict_resource["measured_free_disk_gb"] is not None and dict_resource["measured_free_disk_gb"] < dict_resource["disk_floor_gb"]:
                bool_disk_ok = False
        dict_host["free_cores"] = dict_resource["cores"] - float_busy_cores
        dict_host["free_memory_gb"] = float_free_memory
        if dict_resource["cores"] <= 0:
            dict_host["free_cores"] = 1000000.0
        if dict_resource["memory_gb"] <= 0:
            dict_host["free_memory_gb"] = 1000000.0
        dict_host["disk_ok"] = bool_disk_ok
    dict_pool_starts = {}
    for str_name in dict_resources:
        if dict_resources[str_name]["kind"] == "pool":
            dict_pool = dict_resources[str_name]
            float_window_start = float_now - dict_pool["quota_window_minutes"] * 60
            list_starts = []
            for row_start in connection_state.execute(
                "select started_at, pools from task where started_at is not null and started_at >= ?", (float_window_start,)
            ):
                if str_name in store.split_list(row_start["pools"]):
                    list_starts.append(row_start["started_at"])
            list_starts.sort()
            dict_pool_starts[str_name] = list_starts
    list_entries = []
    for dict_task in list_queued:
        dict_project = store.load_project(dict_task["project"])
        dict_weights = dict_project["weights"]
        list_requires = store.split_list(dict_task["requires"])
        list_candidates = []
        for str_name in dict_hosts:
            dict_resource = dict_hosts[str_name]["resource"]
            list_tags = store.split_list(dict_resource["tags"])
            bool_matches = dict_resource["enabled"] == 1
            for str_tag in list_requires:
                if str_tag not in list_tags and str_tag != str_name:
                    bool_matches = False
            if dict_task["pin_resource"] != "" and dict_task["pin_resource"] != str_name:
                bool_matches = False
            for str_lock in store.split_list(dict_task["locks"]):
                str_resolved = resolve_lock(str_lock, str_name)
                if str_resolved not in dict_resources or dict_resources[str_resolved]["enabled"] == 0:
                    bool_matches = False
                elif "@" in str_lock and not str_lock.endswith("@" + str_name):
                    bool_matches = False
            for str_pool in store.split_list(dict_task["pools"]):
                if str_pool not in dict_resources or dict_resources[str_pool]["enabled"] == 0:
                    bool_matches = False
            if bool_matches:
                list_candidates.append(str_name)
        float_best_estimate = -1.0
        for str_name in list_candidates:
            float_estimate = estimate_minutes(connection_state, dict_task, dict_hosts[str_name]["resource"])
            if float_best_estimate < 0 or float_estimate < float_best_estimate:
                float_best_estimate = float_estimate
        if float_best_estimate < 0:
            float_best_estimate, int_unused_runs = base_minutes(connection_state, dict_task["project"], dict_task["kind"])
        dict_value = task_value(connection_state, dict_task, float_now)
        float_waited_minutes = (float_now - dict_task["queued_at"]) / 60
        float_score = (dict_value["value"] + dict_weights["aging"] * float_waited_minutes) / max(float_best_estimate, 1.0)
        list_entries.append({
            "task": dict_task,
            "value": dict_value,
            "waited_minutes": float_waited_minutes,
            "best_estimate_minutes": float_best_estimate,
            "score": float_score,
            "pinned": float_waited_minutes > dict_weights["max_wait_minutes"],
            "candidate_names": list_candidates,
        })
    list_entries.sort(key=lambda dict_entry: (not dict_entry["pinned"], -dict_entry["score"], dict_entry["task"]["queued_at"], dict_entry["task"]["id"]))
    int_rank = 0
    for dict_entry in list_entries:
        int_rank = int_rank + 1
        dict_entry["rank"] = int_rank
        dict_task = dict_entry["task"]
        float_cores, float_memory = task_cost(connection_state, dict_task)
        list_options = []
        for str_name in dict_entry["candidate_names"]:
            dict_host = dict_hosts[str_name]
            float_estimate = estimate_minutes(connection_state, dict_task, dict_host["resource"])
            list_blockers = []
            float_start = float_now
            if dict_task["light"] == 1:
                if dict_host["light_busy"] >= dict_host["light_lanes"]:
                    list_blockers.append("all " + str(dict_host["light_lanes"]) + " light lane(s) busy")
                    float_start = float_now + 60
            else:
                float_start = max(float_now, dict_host["lanes"][0])
                if float_start > float_now:
                    list_blockers.append("all " + str(len(dict_host["lanes"])) + " slot(s) busy or promised")
                if float_cores > dict_host["free_cores"] and dict_host["used_cores"] > 0:
                    list_blockers.append("needs " + str(round(float_cores, 1)) + " cores, " + str(round(dict_host["free_cores"], 1)) + " free")
                if float_memory > dict_host["free_memory_gb"] and dict_host["used_memory_gb"] > 0:
                    list_blockers.append("needs " + str(round(float_memory, 1)) + " GB, " + str(round(dict_host["free_memory_gb"], 1)) + " free")
                if not dict_host["disk_ok"]:
                    list_blockers.append("disk below the floor")
                if dict_host["reserved_by"] != 0:
                    list_blockers.append("held for task " + str(dict_host["reserved_by"]) + " (waited past max_wait)")
            for str_lock in store.split_list(dict_task["locks"]):
                str_resolved = resolve_lock(str_lock, str_name)
                if dict_lock_free_at.get(str_resolved, float_now) > float_now:
                    list_blockers.append("lock " + str_resolved + " held")
                    float_start = max(float_start, dict_lock_free_at[str_resolved])
            if dict_task["project"] + "|" + dict_task["worktree"] in dict_host["running_worktrees"] and dict_task["worktree"] != "":
                list_blockers.append("worktree already running here")
            for str_pool in store.split_list(dict_task["pools"]):
                dict_pool = dict_resources[str_pool]
                list_starts = dict_pool_starts.get(str_pool, [])
                if dict_pool["quota_limit"] > 0 and len(list_starts) >= dict_pool["quota_limit"]:
                    list_blockers.append("pool " + str_pool + " quota used")
                    float_start = max(float_start, list_starts[0] + dict_pool["quota_window_minutes"] * 60)
            if len(list_blockers) > 0 and float_start <= float_now:
                float_next_change = float_now + 300
                for float_lane_end in dict_host["lanes"]:
                    if float_lane_end > float_now and float_lane_end < float_next_change:
                        float_next_change = float_lane_end
                float_start = float_next_change
            list_options.append({
                "resource": str_name,
                "estimate_minutes": float_estimate,
                "start": float_start,
                "finish": float_start + float_estimate * 60,
                "fits_now": len(list_blockers) == 0,
                "blockers": list_blockers,
            })
        list_options.sort(key=lambda dict_option: (dict_option["finish"], dict_option["resource"]))
        dict_entry["options"] = list_options
        dict_entry["fits_now"] = False
        dict_entry["resource"] = ""
        dict_entry["expected_start"] = None
        dict_entry["estimate_minutes"] = dict_entry["best_estimate_minutes"]
        if len(list_options) == 0:
            dict_entry["reason"] = "no enabled resource matches its requirements"
        else:
            dict_option = list_options[0]
            dict_host = dict_hosts[dict_option["resource"]]
            dict_entry["resource"] = dict_option["resource"]
            dict_entry["expected_start"] = dict_option["start"]
            dict_entry["estimate_minutes"] = dict_option["estimate_minutes"]
            dict_entry["fits_now"] = dict_option["fits_now"]
            if dict_option["fits_now"]:
                dict_entry["reason"] = "fits now on " + dict_option["resource"]
            else:
                dict_entry["reason"] = "; ".join(dict_option["blockers"])
            if dict_task["light"] == 1:
                if dict_option["fits_now"]:
                    dict_host["light_busy"] = dict_host["light_busy"] + 1
            else:
                dict_host["lanes"][0] = dict_option["finish"]
                dict_host["lanes"].sort()
            if dict_option["fits_now"]:
                dict_host["used_cores"] = dict_host["used_cores"] + float_cores
                dict_host["used_memory_gb"] = dict_host["used_memory_gb"] + float_memory
                dict_host["free_cores"] = dict_host["free_cores"] - float_cores
                dict_host["free_memory_gb"] = dict_host["free_memory_gb"] - float_memory
                dict_host["running_worktrees"].append(dict_task["project"] + "|" + dict_task["worktree"])
                list_held = []
                for str_lock in store.split_list(dict_task["locks"]):
                    str_resolved = resolve_lock(str_lock, dict_option["resource"])
                    dict_lock_free_at[str_resolved] = dict_option["finish"]
                    list_held.append(str_resolved)
                dict_entry["held_locks"] = ",".join(list_held)
                for str_pool in store.split_list(dict_task["pools"]):
                    dict_pool_starts[str_pool].append(float_now)
                    dict_pool_starts[str_pool].sort()
            elif dict_entry["pinned"] and dict_host["reserved_by"] == 0 and dict_task["light"] == 0:
                dict_host["reserved_by"] = dict_task["id"]
    return {"entries": list_entries, "hosts": dict_hosts, "running": list_running}


def grant(connection_state, float_now):
    dict_plan = schedule(connection_state, float_now)
    list_granted = []
    for dict_entry in dict_plan["entries"]:
        if dict_entry["fits_now"] and dict_entry["task"]["source"] == "rq":
            connection_state.execute(
                "update task set state = 'running', resource = ?, started_at = ?, heartbeat_at = ?, held_locks = ? where id = ? and state = 'queued'",
                (dict_entry["resource"], float_now, float_now, dict_entry["held_locks"], dict_entry["task"]["id"]),
            )
            store.log_event(
                connection_state,
                float_now,
                dict_entry["task"]["id"],
                "grant",
                dict_entry["resource"] + " rank " + str(dict_entry["rank"]) + " score " + str(round(dict_entry["score"], 3)),
                "scheduler",
            )
            list_granted.append(dict_entry["task"]["id"])
    return list_granted
