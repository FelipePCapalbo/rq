import json
import os
import socket
import sqlite3
import subprocess
import tomllib

str_repository_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

dict_default_weights = {
    "class_weights": {
        "release-blocker": 100.0,
        "landing-ci": 80.0,
        "critical-path": 40.0,
        "normal": 10.0,
        "background": 1.0,
    },
    "unblock_weight": 15.0,
    "aging": 0.2,
    "max_wait_minutes": 90.0,
    "review_after_minutes": 60.0,
    "review_queue_length": 8,
    "deadline_weight": 50.0,
    "deadline_horizon_minutes": 240.0,
    "default_minutes": 10.0,
    "default_cores": 2.0,
    "default_memory_gb": 2.0,
    "lease_timeout_seconds": 300.0,
    "probe_max_age_seconds": 1800.0,
    "light_share": 0.25,
}

str_schema = """
create table if not exists resource (
    name text primary key,
    kind text not null default 'host',
    project text not null default '',
    tags text not null default '',
    ssh text not null default '',
    os text not null default '',
    probe text not null default '',
    cores real not null default 0,
    memory_gb real not null default 0,
    disk_floor_gb real not null default 0,
    slots integer not null default 1,
    speed real not null default 1.0,
    enabled integer not null default 1,
    quota_limit integer not null default 0,
    quota_window_minutes real not null default 0,
    measured_busy_cores real,
    measured_free_memory_gb real,
    measured_free_disk_gb real,
    probed_at real
);
create table if not exists task (
    id integer primary key autoincrement,
    project text not null,
    kind text not null,
    command text not null default '',
    worktree text not null default '',
    branch text not null default '',
    commit_sha text not null default '',
    own_commits integer not null default 0,
    owner_name text not null default '',
    owner_pid integer not null default 0,
    owner_start text not null default '',
    holder_pid integer not null default 0,
    holder_start text not null default '',
    machine text not null default '',
    pane text not null default '',
    class text not null default 'normal',
    requires text not null default '',
    locks text not null default '',
    pools text not null default '',
    pin_resource text not null default '',
    cores real,
    memory_gb real,
    unblocks integer not null default 0,
    unblock_ids text not null default '',
    deadline real,
    bump real not null default 0,
    light integer not null default 0,
    state text not null default 'queued',
    resource text not null default '',
    held_locks text not null default '',
    queued_at real not null,
    started_at real,
    ended_at real,
    heartbeat_at real,
    exit_code integer,
    reason text not null default '',
    source text not null default 'rq',
    external_id text not null default '',
    external_queue text not null default '',
    flag text not null default ''
);
create index if not exists task_state on task(state);
create table if not exists history (
    id integer primary key autoincrement,
    task_id integer,
    project text not null,
    kind text not null,
    resource text not null,
    source text not null default 'rq',
    queued_at real not null,
    started_at real not null,
    ended_at real not null,
    wall_minutes real not null,
    normalized_minutes real not null,
    peak_cores real,
    peak_memory_gb real,
    exit_code integer,
    learned integer not null default 1
);
create table if not exists cost (
    project text not null,
    kind text not null,
    cores real not null,
    memory_gb real not null,
    primary key (project, kind)
);
create table if not exists event (
    id integer primary key autoincrement,
    at real not null,
    task_id integer,
    action text not null,
    detail text not null default '',
    actor text not null default ''
);
create table if not exists plan_item (
    project text not null,
    id text not null,
    title text not null default '',
    depends_on text not null default '',
    done integer not null default 0,
    primary key (project, id)
);
create table if not exists prediction (
    id integer primary key autoincrement,
    task_id integer not null,
    at real not null,
    predicted_start real not null,
    rank integer not null,
    fifo_position integer not null,
    kind_runs integer not null
);
"""

dict_project_cache = {}


def home_directory():
    str_home = os.environ.get("RQ_HOME", "")
    if str_home == "":
        str_home = os.path.expanduser("~/.rq")
    os.makedirs(str_home, exist_ok=True)
    return str_home


def machine_name():
    str_machine = os.environ.get("RQ_MACHINE", "")
    if str_machine == "":
        str_machine = socket.gethostname()
    return str_machine


def open_state():
    str_database_path = os.path.join(home_directory(), "state.db")
    connection_state = sqlite3.connect(str_database_path, timeout=30, isolation_level=None)
    connection_state.row_factory = sqlite3.Row
    connection_state.execute("pragma journal_mode=wal")
    connection_state.execute("pragma busy_timeout=30000")
    connection_state.executescript(str_schema)
    list_task_columns = []
    for row_column in connection_state.execute("pragma table_info(task)"):
        list_task_columns.append(row_column["name"])
    if "own_commits" not in list_task_columns:
        connection_state.execute("alter table task add column own_commits integer not null default 0")
    return connection_state


def log_event(connection_state, float_now, int_task_id, str_action, str_detail, str_actor):
    connection_state.execute(
        "insert into event (at, task_id, action, detail, actor) values (?, ?, ?, ?, ?)",
        (float_now, int_task_id, str_action, str_detail, str_actor),
    )


def load_project(str_project):
    if str_project not in dict_project_cache:
        dict_project = {}
        list_candidates = [
            os.path.join(home_directory(), "projects", str_project + ".toml"),
            os.path.join(str_repository_root, "projects", str_project + ".toml"),
        ]
        for str_candidate in list_candidates:
            if len(dict_project) == 0 and os.path.exists(str_candidate):
                handle_project = open(str_candidate, "rb")
                dict_project = tomllib.load(handle_project)
                handle_project.close()
                dict_project["path"] = str_candidate
        dict_weights = json.loads(json.dumps(dict_default_weights))
        dict_declared_weights = dict_project.get("weights", {})
        for str_key in dict_declared_weights:
            if str_key == "class_weights":
                for str_class in dict_declared_weights["class_weights"]:
                    dict_weights["class_weights"][str_class] = float(dict_declared_weights["class_weights"][str_class])
            else:
                dict_weights[str_key] = dict_declared_weights[str_key]
        dict_project["weights"] = dict_weights
        dict_project["name"] = str_project
        if "kinds" not in dict_project:
            dict_project["kinds"] = []
        dict_project_cache[str_project] = dict_project
    return dict_project_cache[str_project]


def split_list(str_value):
    list_items = []
    for str_item in str_value.split(","):
        if str_item.strip() != "":
            list_items.append(str_item.strip())
    return list_items


def own_commit_count(str_worktree, str_base):
    int_count = 0
    if str_base != "" and os.path.isdir(str_worktree):
        process_git = subprocess.run(["git", "-C", str_worktree, "rev-list", "--count", str_base + "..HEAD"], capture_output=True, text=True)
        if process_git.returncode == 0:
            int_count = int(process_git.stdout.strip())
    return int_count
