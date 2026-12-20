import getpass
import json
import os
import subprocess

from rq import score
from rq import store


def process_start(int_pid):
    str_start = ""
    if int_pid > 0:
        process_ps = subprocess.run(["ps", "-o", "lstart=", "-p", str(int_pid)], capture_output=True, text=True)
        if process_ps.returncode == 0:
            str_start = process_ps.stdout.strip()
    return str_start


def process_alive(int_pid, str_start):
    str_current_start = process_start(int_pid)
    return str_current_start != "" and str_current_start == str_start


def owner_name(int_pid):
    str_owner = os.environ.get("RQ_OWNER", "")
    str_registry = os.path.expanduser("~/.claude/sessions")
    str_ancestor = str(int_pid)
    while str_owner == "" and str_ancestor not in ("", "0", "1"):
        str_session_path = os.path.join(str_registry, str_ancestor + ".json")
        if os.path.exists(str_session_path):
            handle_session = open(str_session_path)
            dict_session = json.load(handle_session)
            handle_session.close()
            str_owner = dict_session.get("name", "")
            if str_owner == "":
                str_owner = "session-" + str_ancestor
        else:
            str_ancestor = subprocess.run(["ps", "-o", "ppid=", "-p", str_ancestor], capture_output=True, text=True).stdout.strip()
    if str_owner == "":
        str_owner = getpass.getuser() + "@" + store.machine_name()
    return str_owner


def finish_task(connection_state, int_task_id, float_now, int_exit_code, float_peak_cores, float_peak_memory_gb, str_state, str_reason, str_actor):
    dict_task = dict(connection_state.execute("select * from task where id = ?", (int_task_id,)).fetchone())
    connection_state.execute(
        "update task set state = ?, ended_at = ?, exit_code = ?, reason = ? where id = ?",
        (str_state, float_now, int_exit_code, str_reason, int_task_id),
    )
    store.log_event(connection_state, float_now, int_task_id, str_state, str_reason, str_actor)
    if dict_task["started_at"] is not None and dict_task["state"] == "running":
        row_resource = connection_state.execute("select * from resource where name = ?", (dict_task["resource"],)).fetchone()
        float_speed = 1.0
        if row_resource is not None:
            float_speed = row_resource["speed"]
        float_wall_minutes = (float_now - dict_task["started_at"]) / 60
        bool_learn = str_state == "done" and int_exit_code not in (124, 130, 137, 143)
        float_base_before, int_runs_before = score.base_minutes(connection_state, dict_task["project"], dict_task["kind"])
        int_learned = 0
        if bool_learn:
            int_learned = 1
        connection_state.execute(
            "insert into history (task_id, project, kind, resource, source, queued_at, started_at, ended_at, wall_minutes, normalized_minutes, peak_cores, peak_memory_gb, exit_code, learned) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int_task_id,
                dict_task["project"],
                dict_task["kind"],
                dict_task["resource"],
                dict_task["source"],
                dict_task["queued_at"],
                dict_task["started_at"],
                float_now,
                float_wall_minutes,
                float_wall_minutes / float_speed,
                float_peak_cores,
                float_peak_memory_gb,
                int_exit_code,
                int_learned,
            ),
        )
        if bool_learn and row_resource is not None and int_runs_before >= 3 and float_base_before > 0:
            float_ratio = float_wall_minutes / float_base_before
            float_new_speed = 0.7 * float_speed + 0.3 * float_ratio
            if float_new_speed < 0.2:
                float_new_speed = 0.2
            if float_new_speed > 5.0:
                float_new_speed = 5.0
            connection_state.execute("update resource set speed = ? where name = ?", (round(float_new_speed, 4), dict_task["resource"]))
        if bool_learn and float_peak_cores is not None and float_peak_memory_gb is not None:
            float_old_cores, float_old_memory = score.task_cost(connection_state, dict(dict_task, cores=None, memory_gb=None))
            connection_state.execute(
                "insert or replace into cost (project, kind, cores, memory_gb) values (?, ?, ?, ?)",
                (
                    dict_task["project"],
                    dict_task["kind"],
                    round(0.7 * float_old_cores + 0.3 * float_peak_cores, 3),
                    round(0.7 * float_old_memory + 0.3 * float_peak_memory_gb, 3),
                ),
            )
