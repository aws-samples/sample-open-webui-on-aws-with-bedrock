# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/seed.py and pipe/metering_seed.py: a second run changes nothing an
administrator set, and what each writes the first time.

The seeders write Open WebUI's `function` and `config` tables through
psycopg2. The double below is that database: it answers exactly the
statements the two files send and refuses any other, so a statement changed
in a seeder fails here until the double is taught what it does."""

import importlib.util
import json
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GATEWAY = "https://gateway.example.com/inference"


def _load(name, monkeypatch, **env):
    for key in ("METERING_ENABLED", "GATEWAY_INFERENCE_URL", "SEED_TIMEOUT", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "pipe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Database:
    """Open WebUI's tables as the seeders see them."""

    def __init__(self, tables=("function", "config", "user")):
        self.tables = set(tables)
        self.functions = {}  # id -> row
        self.config = {}  # key -> value (parsed JSON, as psycopg2 returns a JSON column)
        self.admins = []  # ids, oldest first
        self.connections = 0
        self.fail_connects = 0

    def connect(self):
        if self.fail_connects:
            self.fail_connects -= 1
            raise ConnectionError("database not up")
        self.connections += 1
        return Connection(self)


class Connection:
    def __init__(self, db):
        self.db = db
        self.autocommit = False
        self.closed = False

    def cursor(self):
        assert self.autocommit, "the seeders rely on autocommit: nothing commits"
        return Cursor(self.db)

    def close(self):
        self.closed = True


class Cursor:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def execute(self, sql, params=()):
        db = self.db
        text = " ".join(sql.split())
        if text == "SELECT to_regclass(%s)":
            name = params[0].removeprefix("public.")
            self.rows = [(name if name in db.tables else None,)]
        elif text == "SELECT 1 FROM function WHERE id = %s":
            self.rows = [(1,)] if params[0] in db.functions else []
        elif text == "UPDATE function SET content = %s, updated_at = %s WHERE id = %s":
            content, now, function_id = params
            db.functions[function_id].update(content=content, updated_at=now)
        elif text == "SELECT id FROM \"user\" WHERE role = 'admin' ORDER BY created_at LIMIT 1":
            self.rows = [(db.admins[0],)] if db.admins else []
        elif text.startswith(
            "INSERT INTO function (id, user_id, name, type, content, meta, created_at, updated_at, valves, is_active, is_global) VALUES (%s, %s, %s, '"
        ):
            kind = text.split("VALUES (%s, %s, %s, '", 1)[1].split("'", 1)[0]
            assert text.endswith(", %s, %s, %s, %s, %s, true, true)")
            function_id, owner, name, content, meta, created, updated, valves = params
            assert function_id not in db.functions, "primary key"
            db.functions[function_id] = dict(
                user_id=owner, name=name, type=kind, content=content, meta=json.loads(meta),
                created_at=created, updated_at=updated, valves=json.loads(valves), is_active=True, is_global=True,
            )  # fmt: skip
        elif text == "SELECT value FROM config WHERE key = %s":
            self.rows = [(json.loads(json.dumps(db.config[params[0]])),)] if params[0] in db.config else []
        elif text == (
            "INSERT INTO config (key, value, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at"
        ):
            db.config[params[0]] = json.loads(params[1])
        else:
            raise AssertionError(f"a statement the double does not know: {text}")


def _seeder(name, monkeypatch, tmp_path, db, content="# first version\n", **env):
    """The module with its file, its database and its clock replaced."""
    module = _load(name, monkeypatch, DATABASE_URL="postgresql://u:p@db.example.com:5432/owui", **env)
    source = tmp_path / f"{name}.txt"
    source.write_text(content)
    monkeypatch.setattr(module, "PIPE_PATH" if name == "seed" else "FILTER_PATH", str(source))
    monkeypatch.setattr(module, "connect", db.connect)
    clock = {"now": 1000.0, "slept": []}

    def sleep(seconds):
        clock["slept"].append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    return module, source, clock


# ── pipe/metering_seed.py ───────────────────────────────────────────────────


def test_the_metering_seeder_does_nothing_unless_metering_is_on(monkeypatch, tmp_path):
    for value in (None, "false", ""):
        db = Database()
        env = {} if value is None else {"METERING_ENABLED": value}
        module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, **env)
        module.main()
        assert db.connections == 0 and db.functions == {}


def test_the_metering_seeder_installs_a_global_active_filter(monkeypatch, tmp_path):
    db = Database()
    db.admins = ["admin-1", "admin-2"]
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    assert set(db.functions) == {"metering"}
    row = db.functions["metering"]
    assert (row["type"], row["is_active"], row["is_global"]) == ("filter", True, True)
    assert (row["user_id"], row["name"], row["content"], row["valves"]) == ("admin-1", "Usage Metering", "# first version\n", {})


def test_the_metering_seeder_owner_is_system_before_any_admin_exists(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="True")
    module.main()
    assert db.functions["metering"]["user_id"] == "system"


def test_a_second_metering_seed_changes_the_content_and_nothing_an_admin_set(monkeypatch, tmp_path):
    db = Database()
    module, source, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    row = db.functions["metering"]
    # what an administrator did since
    row.update(valves={"WARN_SNOOZE_SECONDS": 60}, is_active=False, name="Renamed", user_id="admin-7")
    before = dict(row)

    clock["now"] += 500
    module.main()  # the same file again: only the row's time moves
    assert db.functions == {"metering": {**before, "updated_at": before["updated_at"] + 500}}

    source.write_text("# second version\n")
    clock["now"] += 500
    module.main()
    assert db.functions == {
        "metering": {**before, "content": "# second version\n", "updated_at": before["updated_at"] + 1000}
    }


def test_the_metering_seeder_logs_the_hash_of_what_it_installs(monkeypatch, tmp_path, caplog):
    import hashlib
    import logging

    db = Database()
    module, _, _ = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    with caplog.at_level(logging.INFO):
        module.main()
    digest = hashlib.sha256(db.functions["metering"]["content"].encode()).hexdigest()
    assert f"filter content sha256={digest}" in [r.getMessage() for r in caplog.records]


def test_the_metering_seeder_waits_for_the_database_and_the_migrations(monkeypatch, tmp_path):
    db = Database(tables=())
    db.fail_connects = 2
    module, _, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    real_sleep = module.time.sleep

    def sleep(seconds):
        real_sleep(seconds)
        if len(clock["slept"]) == 4:
            db.tables.add("function")
            db.tables.add("user")

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert clock["slept"] == [10, 10, 10, 10]  # two refused connections, two looks at a database with no table
    assert set(db.functions) == {"metering"}


def test_the_metering_seeder_gives_up_without_raising(monkeypatch, tmp_path):
    db = Database()
    db.fail_connects = 10**6
    module, _, clock = _seeder("metering_seed", monkeypatch, tmp_path, db, METERING_ENABLED="true")
    module.main()
    assert db.functions == {}
    assert sum(clock["slept"]) == module.WAIT_SECONDS == 600


# ── pipe/seed.py ────────────────────────────────────────────────────────────


def _gateway_connections(db):
    urls = db.config["openai.api_base_urls"]
    configs = db.config["openai.api_configs"]
    return [(i, configs[str(i)]) for i, url in enumerate(urls) if url == f"{GATEWAY}/v1"]


def test_the_seeder_installs_the_pipe_and_the_two_connections(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY + "/")
    module.main()
    row = db.functions["gateway_anthropic"]
    assert (row["type"], row["is_active"], row["is_global"], row["user_id"]) == ("pipe", True, True, "system")
    assert row["content"] == "# first version\n"
    assert db.config["openai.enable"] is True
    assert db.config["openai.api_base_urls"] == [f"{GATEWAY}/v1"] * 2
    assert db.config["openai.api_keys"] == ["", ""]
    chat, responses = (conf for _, conf in _gateway_connections(db))
    assert (chat["prefix_id"], chat["auth_type"], chat["headers"]) == ("gw", "system_oauth", {"x-models-flavor": "chat_completions"})
    assert "api_type" not in chat
    assert (responses["prefix_id"], responses["auth_type"], responses["api_type"], responses["headers"]) == (
        "gwr", "system_oauth", "responses", {"x-models-flavor": "responses"},
    )  # fmt: skip


def test_a_second_seed_adds_no_connection_and_keeps_what_an_admin_set(monkeypatch, tmp_path):
    db = Database()
    module, source, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    # what an administrator did since: a model list on one connection, a valve, the pipe switched off
    db.config["openai.api_configs"]["0"]["model_ids"] = ["only-this"]
    db.functions["gateway_anthropic"].update(valves={"MODEL_FILTER": "x"}, is_active=False)
    config_before = json.loads(json.dumps(db.config))
    function_before = dict(db.functions["gateway_anthropic"])

    clock["now"] += 500
    module.main()  # the same file again: only the row's time moves
    assert db.config == config_before
    assert db.functions == {"gateway_anthropic": {**function_before, "updated_at": function_before["updated_at"] + 500}}

    source.write_text("# second version\n")
    module.main()
    assert db.config == config_before
    assert db.functions["gateway_anthropic"] == {
        **function_before, "content": "# second version\n", "updated_at": function_before["updated_at"] + 500,
    }  # fmt: skip


def test_the_seeder_adds_its_connections_after_the_admins_own(monkeypatch, tmp_path):
    db = Database()
    db.config = {
        "openai.api_base_urls": ["https://other.example.com/v1"],
        "openai.api_keys": ["k"],
        "openai.api_configs": {"0": {"enable": True, "prefix_id": "other"}},
    }
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    module.main()
    assert db.config["openai.api_base_urls"] == ["https://other.example.com/v1", f"{GATEWAY}/v1", f"{GATEWAY}/v1"]
    assert db.config["openai.api_keys"] == ["k", "", ""]
    assert db.config["openai.api_configs"]["0"] == {"enable": True, "prefix_id": "other"}
    assert [(i, conf["prefix_id"]) for i, conf in _gateway_connections(db)] == [(1, "gw"), (2, "gwr")]


def test_the_seeder_puts_back_only_the_connection_that_is_missing(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    # an administrator removed the Responses connection
    db.config["openai.api_base_urls"].pop()
    db.config["openai.api_keys"].pop()
    del db.config["openai.api_configs"]["1"]
    module.main()
    assert [(i, conf["prefix_id"]) for i, conf in _gateway_connections(db)] == [(0, "gw"), (1, "gwr")]


def test_without_a_gateway_url_the_seeder_installs_the_pipe_alone(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db)
    module.main()
    assert set(db.functions) == {"gateway_anthropic"} and db.config == {}


def test_the_seeder_waits_for_the_config_table_without_writing_the_pipe_twice(monkeypatch, tmp_path):
    db = Database(tables=("function", "user"))
    module, _, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    real_sleep = module.time.sleep
    updated = []

    def sleep(seconds):
        updated.append(db.functions["gateway_anthropic"]["updated_at"])
        real_sleep(seconds)
        if len(clock["slept"]) == 3:
            db.tables.add("config")

    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert clock["slept"] == [10, 10, 10]
    assert db.functions["gateway_anthropic"]["updated_at"] == updated[0] == 1000  # written once, on the first look
    assert len(_gateway_connections(db)) == 2


def test_the_seeder_gives_up_without_raising(monkeypatch, tmp_path):
    db = Database(tables=())
    module, _, clock = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert db.functions == {} and db.config == {}
    assert sum(clock["slept"]) == 600


@pytest.mark.parametrize("name", ["seed", "metering_seed"])
def test_each_seeder_closes_every_connection_it_opens(name, monkeypatch, tmp_path):
    db = Database(tables=("user",))
    opened = []
    module, _, clock = _seeder(name, monkeypatch, tmp_path, db, METERING_ENABLED="true")
    real_sleep = module.time.sleep

    def connect():
        opened.append(db.connect())
        return opened[-1]

    def sleep(seconds):
        real_sleep(seconds)
        db.tables.update({"function", "config"})

    monkeypatch.setattr(module, "connect", connect)
    monkeypatch.setattr(module.time, "sleep", sleep)
    module.main()
    assert len(opened) == 2 and all(connection.closed for connection in opened)


@pytest.mark.parametrize("name", ["seed", "metering_seed"])
@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "postgresql://owui:p%40ss%2Fw%3Ard@db.example.com:6432/openwebui",
            dict(host="db.example.com", port=6432, user="owui", password="p@ss/w:rd", dbname="openwebui"),
        ),
        (
            "postgresql://us%20er:pw@db.example.com/owui",
            dict(host="db.example.com", port=5432, user="us er", password="pw", dbname="owui"),
        ),
    ],
)
def test_each_seeder_connects_with_what_the_database_url_says(name, url, expected, monkeypatch):
    asked = []
    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.connect = lambda **kwargs: asked.append(kwargs) or "connection"
    monkeypatch.setitem(sys.modules, "psycopg2", psycopg2)
    module = _load(name, monkeypatch, DATABASE_URL=url)
    assert module.connect() == "connection"
    assert asked == [expected]


def test_the_double_refuses_a_statement_it_does_not_know():
    with pytest.raises(AssertionError):
        Cursor(Database()).execute("DELETE FROM function")
