# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/seed.py and pipe/metering_seed.py: a second run changes nothing an
administrator set, and what each writes the first time. For pipe/seed.py
that is the Claude pipe, the two connections, and `store: false` in Open
WebUI's two sets of default request parameters.

The seeders write Open WebUI's `function` and `config` tables through
psycopg2. The double below is that database: it answers exactly the
statements the seeders send and refuses any other, so a statement changed
in a seeder fails here until the double is taught what it does. It knows a
transaction, the advisory lock the seeders take for the connection lists,
and refuses a write to `config` by a connection that does not hold it."""

import importlib.util
import json
import logging
import pathlib
import random
import sys
import threading
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GATEWAY = "https://gateway.example.com/inference"
# Open WebUI's two sets of default request parameters, as pipe/seed.py leaves
# them where they were empty: for chats, and for Open WebUI's own requests.
STORE_DEFAULTS = {key: {"custom_params": {"store": False}} for key in ("models.default_params", "system_model.params")}


def _load(name, monkeypatch, **env):
    for key in ("METERING_ENABLED", "GATEWAY_INFERENCE_URL", "SEED_TIMEOUT", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "pipe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UniqueViolation(Exception):
    """psycopg2.errors.UniqueViolation: a second row with a primary key."""


class Database:
    """Open WebUI's tables as the seeders see them.

    `config` and `functions` hold what is committed. A connection inside a
    transaction keeps its writes to `config` to itself until COMMIT, and
    reads them back before what is committed (READ COMMITTED). An advisory
    lock is held by one connection at a time for each key, to the end of
    its transaction.
    """

    def __init__(self, tables=("function", "config", "user")):
        self.tables = set(tables)
        self.functions = {}  # id -> row
        self.config = {}  # key -> value (parsed JSON, as psycopg2 returns a JSON column)
        self.admins = []  # ids, oldest first
        self.connections = 0
        self.fail_connects = 0
        self.locks = {}  # an advisory lock's key -> the connection that holds it
        self.lock_keys = set()  # every key a lock was asked for with
        self.config_writes = []  # (thread name, key) of each write to the config table
        self.refused = []  # what the double refused: a seeder's main() catches every exception
        self.schedule = None  # a Schedule, where seeders run as threads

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
        self.pending = None  # inside a transaction: the config rows it wrote, not yet committed
        self.lock_timeout = False  # SET LOCAL: for the transaction it is set in

    def cursor(self):
        assert self.autocommit, "the seeders rely on autocommit: nothing commits"
        return Cursor(self)

    def end(self, commit):
        """The end of a transaction, if one is open: its rows are kept or dropped, its lock is given up."""
        if commit and self.pending:
            self.db.config.update(self.pending)
        self.pending = None
        self.lock_timeout = False
        for key in [key for key, holder in self.db.locks.items() if holder is self]:
            del self.db.locks[key]

    def lost(self):
        """The server's side of a connection that went away: an open transaction is rolled back."""
        self.end(commit=False)
        self.closed = True

    def close(self):
        self.lost()


class Schedule:
    """Seeders as threads that take turns: one statement, then the next
    thread named in `order` (one letter for each turn; once it is used up,
    whoever has had the fewest turns). A thread whose turn it is not waits
    at its next statement, so a run is the same every time. A thread that
    asks for a lock while another connection holds it gets no turn until
    that lock is free."""

    def __init__(self, db, order):
        self.db = db
        self.order = list(order)
        self.changed = threading.Condition()
        self.waiting = {}  # thread name -> "turn", or the key of the lock it waits for
        self.live = set()
        self.current = None
        self.turns = {}
        self.errors = []
        self.stuck = False
        self.waited_for_the_lock = 0  # times a thread asked for the lock while another connection held it
        db.schedule = self

    def run(self, seeders):
        """`seeders`: thread name -> the function it runs. Returns once all have ended."""
        self.live = set(seeders)
        self.turns = dict.fromkeys(seeders, 0)
        threads = [threading.Thread(target=self._thread, args=(name, run), name=name, daemon=True) for name, run in seeders.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in threads), "a seeder did not end"
        assert not self.stuck, "every seeder waited for a lock"

    def _thread(self, name, run):
        try:
            run()
        except BaseException as error:  # noqa: BLE001
            self.errors.append((name, error))
        finally:
            with self.changed:
                self.live.discard(name)
                if self.current == name:
                    self.current = None
                self._pick()

    def _pick(self):
        if self.current is not None or not self.live or not self.live <= set(self.waiting):
            return
        able = sorted(n for n in self.live if self.waiting[n] == "turn" or self.waiting[n] not in self.db.locks)
        if not able:
            self.stuck = True
        else:
            while self.order and self.order[0] not in able:
                self.order.pop(0)
            self.current = self.order.pop(0) if self.order else min(able, key=lambda n: self.turns[n])
            self.turns[self.current] += 1
        self.changed.notify_all()

    def turn(self, state="turn"):
        """Called by a seeder's thread before each statement: the turn it had is over, wait for the next."""
        name = threading.current_thread().name
        with self.changed:
            if self.current == name:
                self.current = None
            self.waiting[name] = state
            self._pick()
            if not self.changed.wait_for(lambda: self.current == name or self.stuck, timeout=30) or self.stuck:
                raise RuntimeError("the schedule stopped")
            del self.waiting[name]


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.db = conn.db
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def execute(self, sql, params=()):
        if self.db.schedule and threading.current_thread().name in self.db.schedule.live:
            self.db.schedule.turn()
        if self.conn.closed:
            raise ConnectionError("the connection is closed")
        try:
            self._execute(" ".join(sql.split()), params)
        except AssertionError as refused:
            self.db.refused.append(str(refused))
            raise

    def _execute(self, text, params):
        db, conn = self.db, self.conn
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
            if function_id in db.functions:
                raise UniqueViolation("function_pkey")
            db.functions[function_id] = dict(
                user_id=owner, name=name, type=kind, content=content, meta=json.loads(meta),
                created_at=created, updated_at=updated, valves=json.loads(valves), is_active=True, is_global=True,
            )  # fmt: skip
        elif text == "BEGIN ISOLATION LEVEL READ COMMITTED":
            assert conn.pending is None, "a transaction inside a transaction"
            conn.pending = {}
        elif text == "SET LOCAL lock_timeout = '30s'":
            assert conn.pending is not None, "SET LOCAL outside a transaction sets nothing"
            conn.lock_timeout = True
        elif text == "SELECT pg_advisory_xact_lock(%s)":
            assert conn.pending is not None, "outside a transaction the lock ends with its own statement"
            assert conn.lock_timeout, "a wait for the lock with no end"
            db.lock_keys.add(params[0])
            key = params[0]
            if db.locks.get(key, conn) is not conn:
                assert db.schedule, "another connection holds the lock and nothing here would end its transaction"
                db.schedule.waited_for_the_lock += 1
                while key in db.locks:
                    db.schedule.turn(key)
            db.locks[key] = conn
        elif text == "COMMIT":
            assert conn.pending is not None, "nothing to commit"
            conn.end(commit=True)
        elif text == "ROLLBACK":
            conn.end(commit=False)
        elif text == "SELECT value FROM config WHERE key = %s":
            assert conn in db.locks.values(), f"{params[0]} read by a connection that holds no lock"
            rows = {**db.config, **(conn.pending or {})}
            self.rows = [(json.loads(json.dumps(rows[params[0]])),)] if params[0] in rows else []
        elif text == (
            "INSERT INTO config (key, value, updated_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at"
        ):
            assert conn in db.locks.values(), f"{params[0]} written by a connection that holds no lock"
            db.config_writes.append((threading.current_thread().name, params[0]))
            conn.pending[params[0]] = json.loads(params[1])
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


# `store: false` in the default request parameters: Amazon Bedrock keeps a
# Responses request for 30 days without it, and `gwr` is a Responses connection.


def test_the_seeder_writes_store_false_into_the_two_sets_of_default_request_parameters(monkeypatch, tmp_path, caplog):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    with caplog.at_level(logging.INFO):
        module.main()
    assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS
    # No other key of the configuration than these two and the four of the connections.
    assert set(db.config) == {"openai.enable", "openai.api_base_urls", "openai.api_keys", "openai.api_configs", *STORE_DEFAULTS}
    assert "store: false set as a default request parameter (models.default_params, system_model.params)" in caplog.text
    # Written under the lock the connection lists are written under, in the same transaction.
    assert db.lock_keys == {module.CONNECTIONS_LOCK} and db.locks == {} and db.refused == []

    writes = len(db.config_writes)
    module.main()
    assert len(db.config_writes) == writes


def test_the_store_default_is_added_to_the_defaults_an_administrator_has_and_put_back_where_it_was_taken_out(monkeypatch, tmp_path):
    db = Database()
    db.config["models.default_params"] = {"temperature": 0.2, "function_calling": "native", "custom_params": {"reasoning_effort": "low"}}
    db.config["system_model.params"] = {"max_tokens": 200}
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert db.config["models.default_params"] == {
        "temperature": 0.2,
        "function_calling": "native",
        "custom_params": {"reasoning_effort": "low", "store": False},
    }
    assert db.config["system_model.params"] == {"max_tokens": 200, "custom_params": {"store": False}}

    # Taken out since (the form saved without it): the next start puts it back, there alone.
    del db.config["models.default_params"]["custom_params"]["store"]
    writes = len(db.config_writes)
    module.main()
    assert db.config["models.default_params"]["custom_params"] == {"reasoning_effort": "low", "store": False}
    assert [key for _, key in db.config_writes[writes:]] == ["models.default_params"]


THEIR_DEFAULTS = [
    {"custom_params": {"store": True}},
    {"custom_params": {"store": "true"}},
    {"custom_params": {"store": None}},
    {"store": True},
    {"custom_params": "store=true"},
    {"custom_params": "temperature=1"},
    {"custom_params": [1]},
    ["store"],
    "store",
    [],
    "",
    0,
    False,
]


@pytest.mark.parametrize("theirs", THEIR_DEFAULTS)
def test_a_store_an_administrator_named_and_defaults_that_are_no_set_are_left_as_they_are(monkeypatch, tmp_path, theirs, caplog):
    """`true` is how an administrator keeps the stored responses: the seeder
    adds `store` only where nothing names it. Defaults in a form the seeder
    does not know are not rewritten into one it does."""
    db = Database()
    for key in STORE_DEFAULTS:
        db.config[key] = json.loads(json.dumps(theirs))
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    with caplog.at_level(logging.INFO):
        module.main()
    assert {key: db.config[key] for key in STORE_DEFAULTS} == {key: theirs for key in STORE_DEFAULTS}
    assert [conf["prefix_id"] for _, conf in _gateway_connections(db)] == ["gw", "gwr"]
    assert "store: the default request parameters name it already" in caplog.text
    assert "store: false set" not in caplog.text


@pytest.mark.parametrize("theirs", [None, {}, {"custom_params": None}, {"custom_params": {}}])
def test_a_set_of_defaults_that_holds_nothing_yet_gets_the_store_default(monkeypatch, tmp_path, theirs):
    """A row that holds null, an empty set, and a set whose custom parameters
    are null or empty: none names `store`, so each gets it."""
    db = Database()
    for key in STORE_DEFAULTS:
        db.config[key] = json.loads(json.dumps(theirs))
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS


def test_one_set_of_defaults_that_names_store_does_not_keep_it_from_the_other(monkeypatch, tmp_path):
    db = Database()
    db.config["system_model.params"] = {"custom_params": {"store": True}}
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert db.config["models.default_params"] == {"custom_params": {"store": False}}
    assert db.config["system_model.params"] == {"custom_params": {"store": True}}


def test_the_store_default_is_written_at_a_start_that_finds_the_connections_there(monkeypatch, tmp_path):
    """A deployment from before this default: `gw` and `gwr` are there, the
    two sets of defaults are not. The next start writes the two and no
    connection row."""
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    for key in STORE_DEFAULTS:
        del db.config[key]
    before = json.loads(json.dumps(db.config))
    writes = len(db.config_writes)
    module.main()
    assert db.config == {**before, **STORE_DEFAULTS}
    assert [key for _, key in db.config_writes[writes:]] == list(STORE_DEFAULTS)


class ResponsesGateway:
    """The gateway's /inference/v1/responses as Amazon Bedrock's Responses API
    answers behind it: a request is kept for 30 days unless it says
    `store: false` (`store` is true by default)."""

    def __init__(self):
        self.requests = []  # (path, headers, body)
        self.kept = []

    def post(self, path, headers, body):
        self.requests.append((path, headers, json.loads(json.dumps(body))))
        assert path == "/responses" and isinstance(body.get("input"), list) and "messages" not in body
        if body.get("store", True) is not False:
            self.kept.append(json.loads(json.dumps(body)))
        output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}]
        return 200, {"object": "response", "model": body["model"], "status": "completed", "output": output}


def _open_webui_request(db, gateway, model, own_request=False, token="token-of-a"):
    """A chat on a model of a native connection, as open_webui/routers/openai.py
    sends it at v0.14.0 (generate_chat_completion): the connection is the one
    whose prefix the model's name carries, and its `api_type` "responses"
    sends the chat, converted, to <address>/responses. `system_oauth` is the
    person's token as the bearer.

    The default request parameters go into the body as
    apply_params_to_form_data of utils/payload.py puts them: each key, and
    each key of `custom_params` over it, where the request has no such key
    and the value is not None. A chat takes `models.default_params`
    (main.py); a request Open WebUI makes itself (`own_request`: a title,
    tags, follow-ups) takes `system_model.params` (routers/system_model.py).
    Returns the text of the reply."""
    prefix, _, name = model.partition(".")
    [(idx, conf)] = [(idx, conf) for idx, conf in db.config["openai.api_configs"].items() if conf.get("prefix_id") == prefix]
    assert db.config["openai.api_base_urls"][int(idx)] == f"{GATEWAY}/v1" and conf["enable"]
    assert conf["auth_type"] == "system_oauth" and db.config["openai.api_keys"][int(idx)] == "" and conf["api_type"] == "responses"
    payload = {"model": name, "messages": [{"role": "user", "content": "What time is it?"}], "stream": False}
    params = json.loads(json.dumps(db.config.get("system_model.params" if own_request else "models.default_params") or {}))
    custom = params.pop("custom_params", None) or {}
    for key, value in {**params, **custom}.items():
        if value is not None and key not in payload:
            payload[key] = value
    # convert_to_responses_payload, for a first message.
    messages = payload.pop("messages")
    payload["input"] = [{"type": "message", "role": m["role"], "content": [{"type": "input_text", "text": m["content"]}]} for m in messages]
    status, answer = gateway.post("/responses", {"Authorization": f"Bearer {token}"}, payload)
    assert status == 200
    # convert_responses_result
    return "".join(part["text"] for o in answer["output"] if o["type"] == "message" for part in o["content"])


def test_a_chat_and_open_webui_s_own_request_on_gwr_over_the_seeded_database_say_store_false_and_none_is_kept(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    gateway = ResponsesGateway()
    assert _open_webui_request(db, gateway, "gwr.example-model-a") == "hi"
    assert _open_webui_request(db, gateway, "gwr.example-model-a", own_request=True) == "hi"
    assert [(path, body["store"]) for path, _, body in gateway.requests] == [("/responses", False)] * 2 and gateway.kept == []

    # The same connection where the defaults do not say it, as before this default: no `store`, and the request is kept.
    for key in STORE_DEFAULTS:
        del db.config[key]
    assert _open_webui_request(db, gateway, "gwr.example-model-a") == "hi"
    assert "store" not in gateway.requests[-1][2] and len(gateway.kept) == 1

    # The value an administrator gave goes as given: `true` keeps, `null` sends no `store`.
    db.config["models.default_params"] = {"custom_params": {"store": True}}
    db.config["system_model.params"] = {"custom_params": {"store": None}}
    module.main()
    assert _open_webui_request(db, gateway, "gwr.example-model-a") == "hi"
    assert _open_webui_request(db, gateway, "gwr.example-model-a", own_request=True) == "hi"
    assert gateway.requests[-2][2]["store"] is True and "store" not in gateway.requests[-1][2] and len(gateway.kept) == 3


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


# ── seeders of tasks that start together ────────────────────────────────────


def _orders(names, count=120):
    """Orders of turns, the same at every run: a seeder gets one to six
    statements, then another does."""
    rng = random.Random(239)
    for _ in range(count):
        order = []
        while len(order) < 150:
            order += [rng.choice(names)] * rng.randint(1, 6)
        yield order


def _run_together(monkeypatch, tmp_path, count, order):
    db = Database()
    names = "ABCD"[:count]
    modules = [_seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)[0] for _ in names]
    schedule = Schedule(db, order)
    schedule.run({name: module.main for name, module in zip(names, modules)})
    return db, schedule


def _fail_a_config_write(monkeypatch, module, db, after):
    """The module's next write to the config table after `after` of them
    fails, once, on a connection that stays. `then` gets each statement that
    connection is sent afterwards, with whether it still held the lock."""
    state = {"writes": 0, "failed": [], "then": [], "opened": []}
    real_connect = db.connect

    def connect():
        conn = real_connect()
        state["opened"].append(conn)
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_execute = cur.execute

            def execute(sql, params=()):
                if state["failed"] and conn is state["failed"][0]:
                    state["then"].append((" ".join(sql.split()), conn in db.locks.values()))
                if sql.lstrip().startswith("INSERT INTO config"):
                    if not state["failed"] and state["writes"] >= after:
                        state["failed"].append(conn)
                        raise ValueError("the statement failed")
                    state["writes"] += 1
                return real_execute(sql, params)

            cur.execute = execute
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(module, "connect", connect)
    return state


@pytest.mark.parametrize("count", [2, 3, 4])
def test_seeders_that_start_together_with_their_reads_and_writes_interleaved_add_each_connection_once(monkeypatch, tmp_path, count):
    waited = 0
    for number, order in enumerate(_orders("ABCD"[:count])):
        db, schedule = _run_together(monkeypatch, tmp_path, count, list(order))
        where = f"order {number}: {''.join(order[:60])}"
        assert schedule.errors == [] and db.refused == [], where
        # Each connection once, each address with its own settings and its own key.
        assert db.config["openai.api_base_urls"] == [f"{GATEWAY}/v1"] * 2, where
        assert [conf["prefix_id"] for _, conf in _gateway_connections(db)] == ["gw", "gwr"], where
        assert sorted(db.config["openai.api_configs"]) == ["0", "1"], where
        assert db.config["openai.api_keys"] == ["", ""], where
        assert db.config["openai.enable"] is True and db.locks == {}, where
        assert set(db.functions) == {"gateway_anthropic"}, where
        # One seeder wrote the six rows (four for the connections, the two sets of defaults); the others found them there.
        assert {key: db.config[key] for key in STORE_DEFAULTS} == STORE_DEFAULTS, where
        assert len(db.config_writes) == 6 and len({name for name, _ in db.config_writes}) == 1, where
        waited += schedule.waited_for_the_lock
    # The orders are not all one seeder after another: in some, a seeder asked for the lock while another held it.
    assert waited > 0


def test_a_seeder_that_asks_for_the_lock_while_another_holds_it_reads_what_that_one_wrote(monkeypatch, tmp_path):
    """One order by hand: A reads the three lists and stops before its
    writes; B gets as far as it can; then each in turn."""
    # A's first eleven statements: the function table, the function (three), the config table, BEGIN, the timeout, the lock, three reads.
    db, schedule = _run_together(monkeypatch, tmp_path, 2, ["A"] * 11 + ["B"] * 40)
    assert schedule.errors == [] and db.refused == []
    assert schedule.waited_for_the_lock == 1
    assert [conf["prefix_id"] for _, conf in _gateway_connections(db)] == ["gw", "gwr"]
    assert db.config["openai.api_keys"] == ["", ""]
    assert [name for name, _ in db.config_writes] == ["A"] * 6


def test_the_seeder_takes_the_lock_before_it_reads_the_lists_and_gives_it_up(monkeypatch, tmp_path):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    module.main()
    assert module.CONNECTIONS_LOCK == int.from_bytes(b"owuiconn", "big")
    assert db.lock_keys == {module.CONNECTIONS_LOCK} and db.locks == {} and db.refused == []


@pytest.mark.parametrize("written", [0, 1, 2, 3, 4, 5])
def test_a_statement_that_fails_inside_the_transaction_is_followed_by_a_rollback_and_the_next_look_writes_all(monkeypatch, tmp_path, written):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY)
    state = _fail_a_config_write(monkeypatch, module, db, after=written)
    module.main()
    # The first statement after the one that failed, sent while the lock was still held; nothing after it under the lock.
    assert state["then"] == [("ROLLBACK", True)]
    assert len(state["opened"]) == 2 and all(conn.closed for conn in state["opened"])
    # The rows are the second look's: all six, none from the first.
    assert len(db.config_writes) == written + 6 and len(db.config) == 6
    assert [conf["prefix_id"] for _, conf in _gateway_connections(db)] == ["gw", "gwr"]
    assert db.refused == [] and db.locks == {}


@pytest.mark.parametrize("written", [1, 2, 3, 4, 5])
def test_a_seeder_whose_connection_goes_between_two_of_its_writes_has_written_none(monkeypatch, tmp_path, written):
    db = Database()
    module, _, _ = _seeder("seed", monkeypatch, tmp_path, db, GATEWAY_INFERENCE_URL=GATEWAY, SEED_TIMEOUT="5")
    real_connect = db.connect

    def connect():
        conn = real_connect()
        real_cursor = conn.cursor

        def cursor():
            cur = real_cursor()
            real_execute = cur.execute

            def execute(sql, params=()):
                if sql.lstrip().startswith("INSERT INTO config") and len(db.config_writes) >= written:
                    conn.lost()
                    raise ConnectionError("the database went away")
                return real_execute(sql, params)

            cur.execute = execute
            return cur

        conn.cursor = cursor
        return conn

    monkeypatch.setattr(module, "connect", connect)
    module.main()
    assert len(db.config_writes) == written and db.config == {} and db.locks == {}


def test_the_double_refuses_a_statement_it_does_not_know():
    with pytest.raises(AssertionError):
        Cursor(Connection(Database())).execute("DELETE FROM function")
