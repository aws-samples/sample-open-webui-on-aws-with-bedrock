# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for the metering Lambdas' pure logic (no AWS calls).

Run: uv run --no-project --with pytest --with boto3 pytest metering/tests/ -q
"""

import importlib.util
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # metering/ → import pricing


def _load(name: str, env: dict):
    os.environ.update(env)
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    spec = importlib.util.spec_from_file_location(name, HERE.parent / name / "index.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


debit = _load("debit", {"TABLE": "t", "SNS_TOPIC": ""})


class _FakePricingDdb:
    """batch_get_item double returning seeded PRICING# rows."""

    def __init__(self, rows):
        self.rows = rows  # list of DDB-typed items

    def batch_get_item(self, RequestItems):
        keys = {(k["pk"]["S"], k["sk"]["S"]) for k in RequestItems["t"]["Keys"]}
        hits = [r for r in self.rows if (r["pk"]["S"], r["sk"]["S"]) in keys]
        return {"Responses": {"t": hits}}


def _grid_row(model: str, rates: dict) -> dict:
    def to_attr(v):
        if isinstance(v, dict):
            return {"M": {k: to_attr(x) for k, x in v.items()}}
        return {"N": str(v)}

    return {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"},
            "model_id": {"S": model}, "_UNIT": {"S": "USD/1M-tokens"},
            "offer_version": {"S": "20260728133434"}, "rates": to_attr(rates)}


SONNET5_ROW = _grid_row("anthropic.claude-sonnet-5", {
    "in_region": {"standard": {"default": {"input": 2.2, "output": 11.0}}},
    "global": {"standard": {"default": {"input": 2.0, "output": 10.0}}},
})


def test_catalog_entry_resolves_published_rates(monkeypatch):
    """Replaces the old claude-sonnet-5-is-unpriced assertion (Req 12.10):
    the model is published — $2.20/$11.00 per 1M in-region."""
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([SONNET5_ROW]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("anthropic.claude-sonnet-5")
    rin = debit.resolve_rate(entry, "input")
    rout = debit.resolve_rate(entry, "output")
    assert (rin.per_token(), rin.source) == (2.2e-06, "aws-published")
    assert (rout.per_token(), rout.source) == (1.1e-05, "aws-published")
    # tier falls back to standard, flagged
    flex = debit.resolve_rate(entry, "input", tier="flex")
    assert flex.per_token() == 2.2e-06 and flex.tier_fallback
    # routing follows the request (Req 7.3)
    glb = debit.resolve_rate(entry, "input", routing="global")
    assert glb.usd_per_1m == 2.0 and glb.matched_routing == "global"


def test_absent_model_is_unpriced_never_a_guess(monkeypatch):
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("vendor.never-published")
    r = debit.resolve_rate(entry, "input")
    assert (r.usd_per_1m, r.source) == (None, "unpriced")


def test_override_row_beats_published(monkeypatch):
    override = {"pk": {"S": "PRICING#anthropic.claude-sonnet-5"}, "sk": {"S": "OVERRIDE"},
                "_UNIT": {"S": "USD/1M-tokens"}, "scope": {"S": "ALL"},
                "rates": {"M": {"input": {"N": "1.5"}}}, "updated_at": {"N": "1785000000"}}
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([SONNET5_ROW, override]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("anthropic.claude-sonnet-5")
    r = debit.resolve_rate(entry, "input")
    assert (r.usd_per_1m, r.source) == (1.5, "override")
    # direction the override does not carry falls through to published
    assert debit.resolve_rate(entry, "output").source == "aws-published"


def test_idempotency_key_preference():
    assert debit._idempotency_key({"response_id": "chatcmpl-abc"}) == "resp#chatcmpl-abc"
    assert debit._idempotency_key({"chat_id": "c1", "message_id": "m1"}) == "msg#c1#m1"
    assert debit._idempotency_key({"estimate_key": "h123"}) == "est#h123"
    # response id wins over message ids
    assert debit._idempotency_key({"response_id": "r", "chat_id": "c", "message_id": "m"}) == "resp#r"


def test_month_window():
    # 2026-07-15T00:00:00Z
    assert debit._month_window(1784073600) == "2026-07"


def test_model_normalization_and_routing_derivation():
    """_settle's model cleanup is parse_model_ref: gateway/pipe prefixes strip,
    inference-profile scopes derive routing and share one key (Req 2.9, 12.6)."""
    for raw, want_key, want_routing in [
        ("bedrock/qwen.qwen3-32b", "qwen.qwen3-32b", "in_region"),
        ("gateway_anthropic.anthropic.claude-haiku-4-5", "anthropic.claude-haiku-4-5", "in_region"),
        ("qwen.qwen3-32b", "qwen.qwen3-32b", "in_region"),
        ("global.anthropic.claude-opus-5", "anthropic.claude-opus-5", "global"),
        ("us.anthropic.claude-opus-5", "anthropic.claude-opus-5", "geo"),
        ("bedrock/us.anthropic.claude-opus-5", "anthropic.claude-opus-5", "geo"),
    ]:
        ref = debit.parse_model_ref(raw)
        assert (ref.key, ref.routing) == (want_key, want_routing), raw


# ── Settlement against an in-memory table ────────────────────────────────────
# The double keeps rows by (pk, sk) and applies the few expressions _settle
# sends, so the tests read what a settle leaves behind: rows and the counter.

import copy  # noqa: E402
import re  # noqa: E402

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

MODEL = "anthropic.claude-sonnet-5"
TS = 1784073600  # 2026-07-15T00:00:00Z
COUNTER = ("USE#alice#2026-07", "COUNTER")


class _FakeTable:
    PAGE = 50  # rows one query page reads before the filter, as a 1 MB page does

    def __init__(self, pricing=(SONNET5_ROW,)):
        self.rows = {}
        self.queries = 0
        self.catalog_reads = 0
        self.catalog_error = None
        self.unprocessed = False
        self.conflicts = 0  # transactions to cancel for a concurrent write
        for r in pricing:
            self.put(r)

    def put(self, item):
        self.rows[(item["pk"]["S"], item["sk"]["S"])] = copy.deepcopy(item)

    def open_estimate(self, key, sub, created_at, usd="0.01", model=MODEL):
        self.put({"pk": {"S": f"EST#{key}"}, "sk": {"S": "EST"}, "state": {"S": "OPEN"},
                  "sub": {"S": sub}, "model": {"S": model}, "usd": {"N": usd},
                  "created_at": {"N": str(created_at)}})

    def counter(self):
        return {k: float(v["N"]) for k, v in self.rows.get(COUNTER, {}).items() if "N" in v}

    def ledger(self):
        return sorted(k for k in self.rows if k[0].startswith("LEDGER#"))

    # reads
    def batch_get_item(self, RequestItems):
        self.catalog_reads += 1
        if self.catalog_error:
            raise self.catalog_error
        keys = RequestItems["t"]["Keys"]
        if self.unprocessed:
            return {"Responses": {"t": []}, "UnprocessedKeys": {"t": {"Keys": keys}}}
        hits = [self.rows[k] for k in ((x["pk"]["S"], x["sk"]["S"]) for x in keys) if k in self.rows]
        return {"Responses": {"t": copy.deepcopy(hits)}}

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.rows.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, **kw):
        assert kw["IndexName"] == "estimates"
        self.queries += 1
        v = kw["ExpressionAttributeValues"]
        part = sorted((r for r in self.rows.values() if r.get("state") == v[":open"]),
                      key=lambda r: int(r["created_at"]["N"]))
        start = 0
        if kw.get("ExclusiveStartKey"):
            start = 1 + [r["pk"] for r in part].index(kw["ExclusiveStartKey"]["pk"])
        size = min(self.PAGE, kw.get("Limit", self.PAGE))  # Limit counts rows read, not matches
        page = part[start:start + size]
        out = {"Items": copy.deepcopy(
            [r for r in page if r["sub"] == v[":sub"] and r["model"] == v[":model"]])}
        if start + size < len(part):
            out["LastEvaluatedKey"] = {"pk": page[-1]["pk"], "sk": page[-1]["sk"]}
        return out

    # writes
    def _check(self, key, op):
        cond, row = op.get("ConditionExpression"), self.rows.get(key)
        if cond == "attribute_not_exists(pk)":
            return row is None
        if cond == "#s = :open":
            return bool(row) and row.get("state") == op["ExpressionAttributeValues"][":open"]
        assert cond is None, cond
        return True

    def _update(self, key, op):
        row = self.rows.setdefault(key, {"pk": {"S": key[0]}, "sk": {"S": key[1]}})
        vals, names = op["ExpressionAttributeValues"], op.get("ExpressionAttributeNames", {})
        add, sets = re.fullmatch(r"(?:ADD (.*?))?\s*(?:SET (.*))?", op["UpdateExpression"]).groups()
        for clause in filter(None, (add or "").split(", ")):
            attr, ref = clause.split(" ")
            row[attr] = {"N": repr(float(row.get(attr, {"N": "0"})["N"]) + float(vals[ref]["N"]))}
        for clause in filter(None, re.split(r", (?=#?\w+ = )", sets or "")):
            attr, expr = clause.split(" = ", 1)
            attr = names.get(attr, attr)
            m = re.fullmatch(r"if_not_exists\((\w+), (:\w+)\) - (:\w+)", expr)
            if m:
                base = float(row.get(m.group(1), vals[m.group(2)])["N"])
                row[attr] = {"N": repr(base - float(vals[m.group(3)]["N"]))}
            else:
                row[attr] = vals[expr]

    def update_item(self, TableName, Key, **op):
        self._update((Key["pk"]["S"], Key["sk"]["S"]), op)

    @staticmethod
    def _cancel(codes):
        raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                     "Message": f"Transaction cancelled [{', '.join(codes)}]"},
                           "CancellationReasons": [{"Code": c} for c in codes]}, "TransactWriteItems")

    def transact_write_items(self, TransactItems):
        ops = []
        for t in TransactItems:
            (kind, op), = t.items()
            src = op["Item"] if kind == "Put" else op["Key"]
            ops.append((kind, (src["pk"]["S"], src["sk"]["S"]), op))
        if not all(self._check(key, op) for _, key, op in ops):
            self._cancel(["None" if self._check(key, op) else "ConditionalCheckFailed" for _, key, op in ops])
        if self.conflicts:
            self.conflicts -= 1
            self._cancel(["TransactionConflict"] + ["None"] * (len(ops) - 1))
        for kind, key, op in ops:
            if kind == "Put":
                self.put(op["Item"])
            else:
                self._update(key, op)


@pytest.fixture
def table(monkeypatch):
    t = _FakeTable()
    metrics = []
    monkeypatch.setattr(debit, "ddb", t)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: metrics.append(name))
    debit._catalog_cache.clear()
    t.metrics = metrics
    return t


def _usage(**over):
    d = {"sub": "alice", "ts": TS, "model": f"bedrock/{MODEL}", "response_id": "resp-1",
         "input_tokens": 1000, "output_tokens": 100}
    d.update(over)
    return {"detail": d}


USD = round(1000 * 2.2e-06 + 100 * 1.1e-05, 8)


def test_estimate_behind_more_than_50_of_other_users_is_found(table):
    for i in range(120):
        table.open_estimate(f"other-{i}", f"user-{i}", created_at=TS - 500 + i)
    table.open_estimate("mine", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    debit.handler(_usage(), None)

    assert table.queries == 3  # two pages with no match, then the page that holds it
    assert table.rows[("EST#mine", "EST")]["state"] == {"S": "SETTLED"}
    c = table.counter()
    assert c["est_usd"] == pytest.approx(0.0) and c["used_usd"] == pytest.approx(USD)
    assert sum(1 for r in table.rows.values() if r.get("state") == {"S": "OPEN"}) == 120
    assert "EstimateLookupTruncated" not in table.metrics


def test_estimate_lookup_stops_at_the_page_bound_with_a_metric(table, monkeypatch):
    monkeypatch.setattr(debit, "_ESTIMATE_MAX_PAGES", 2)
    for i in range(120):
        table.open_estimate(f"other-{i}", f"user-{i}", created_at=TS - 500 + i)
    table.open_estimate("mine", "alice", created_at=TS - 10)

    debit.handler(_usage(), None)

    assert table.queries == 2
    assert table.metrics.count("EstimateLookupTruncated") == 1
    # the usage still lands; the reservation is left to the sweeper
    assert table.rows[("EST#mine", "EST")]["state"] == {"S": "OPEN"}
    assert table.counter()["used_usd"] == pytest.approx(USD) and len(table.ledger()) == 1


def test_redelivery_with_another_ts_is_one_debit(table):
    table.open_estimate("first", "alice", created_at=TS - 10)
    debit.handler(_usage(), None)
    # a later request of the same user and model holds its own reservation
    table.open_estimate("second", "alice", created_at=TS + 5)
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(ts=TS + 90000), None)  # same response id, the next day

    assert table.rows == before
    assert len(table.ledger()) == 1 and table.counter()["req_count"] == 1
    assert table.rows[("EST#second", "EST")]["state"] == {"S": "OPEN"}
    assert table.metrics.count("DuplicateSettles") == 1


def test_idempotency_row_of_a_response_id_is_the_key_alone_and_is_in_no_index(table):
    debit.handler(_usage(), None)
    row = table.rows[("IDEM#resp#resp-1", "IDEM")]
    (ledger_key,) = table.ledger()
    assert (row["ledger_pk"]["S"], row["ledger_sk"]["S"]) == ledger_key == ("LEDGER#2026-07-15", f"{TS}#resp#resp-1")
    assert row["ttl"] == table.rows[ledger_key]["ttl"]
    # no index key attribute (estimates: state; by-window: w; by-sub: sub)
    assert set(row) == {"pk", "sk", "ledger_pk", "ledger_sk", "ttl"}


@pytest.mark.parametrize("ids, idem_pk", [
    ({"chat_id": "c1", "message_id": "m1"}, "IDEM#msg#c1#m1#1000#100"),
    ({"estimate_key": "h1"}, "IDEM#est#h1#1000#100"),
    ({}, f"IDEM#ts#alice#{TS}#1000#100"),
])
def test_idempotency_row_of_any_other_key_holds_the_token_counts(table, ids, idem_pk):
    debit.handler(_usage(response_id="", **ids), None)
    assert [k for k in table.rows if k[0].startswith("IDEM#")] == [(idem_pk, "IDEM")]
    # the ledger row keeps the key it had
    assert table.rows[table.ledger()[0]]["idem"]["S"] == idem_pk.removeprefix("IDEM#").removesuffix("#1000#100")


def test_redelivery_of_a_message_keyed_event_with_another_ts_is_one_debit(table):
    msg = {"chat_id": "c1", "message_id": "m1", "response_id": ""}
    debit.handler(_usage(**msg), None)
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(ts=TS + 90000, **msg), None)

    assert table.rows == before and table.metrics.count("DuplicateSettles") == 1
    assert "DuplicateSettleMismatch" not in table.metrics


def test_continued_reply_on_the_same_message_is_a_debit_of_its_own(table):
    """Same chat and message id, no response id, other counts: a second model
    call. It is charged, and it consumes its own estimate."""
    msg = {"chat_id": "c1", "message_id": "m1", "response_id": ""}
    table.open_estimate("first", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.05"}}
    debit.handler(_usage(**msg), None)
    table.open_estimate("continuation", "alice", created_at=TS + 50, usd="0.03")

    debit.handler(_usage(ts=TS + 60, input_tokens=1100, output_tokens=900, **msg), None)

    assert len(table.ledger()) == 2
    c = table.counter()
    assert c["req_count"] == 2 and c["est_usd"] == pytest.approx(0.0)
    assert c["used_usd"] == pytest.approx(USD + 1100 * 2.2e-06 + 900 * 1.1e-05)
    assert table.rows[("EST#continuation", "EST")]["state"] == {"S": "SETTLED"}
    assert "DuplicateSettles" not in table.metrics

    before = copy.deepcopy(table.rows)  # and each of the two, delivered again, is still one debit
    debit.handler(_usage(ts=TS + 300, **msg), None)
    debit.handler(_usage(ts=TS + 301, input_tokens=1100, output_tokens=900, **msg), None)
    assert table.rows == before and table.metrics.count("DuplicateSettles") == 2


def test_ledger_row_written_before_the_idempotency_row_still_refuses_its_redelivery(table):
    debit.handler(_usage(), None)
    del table.rows[("IDEM#resp#resp-1", "IDEM")]  # as a debit settled by the earlier code
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(), None)

    assert table.rows == before and table.metrics.count("DuplicateSettles") == 1


def test_estimate_settled_by_another_writer_between_lookup_and_write(table, monkeypatch):
    table.open_estimate("mine", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0"}}
    real = debit._find_open_estimate

    def raced(sub, model):
        est = real(sub, model)
        table.rows[("EST#mine", "EST")]["state"] = {"S": "REFUNDED"}  # the sweeper got there first
        return est

    monkeypatch.setattr(debit, "_find_open_estimate", raced)
    debit.handler(_usage(), None)

    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and c["est_usd"] == 0.0 and c["req_count"] == 1
    assert len(table.ledger()) == 1 and ("IDEM#resp#resp-1", "IDEM") in table.rows
    assert table.rows[("EST#mine", "EST")]["state"] == {"S": "REFUNDED"}


def test_failed_catalog_read_raises_and_the_next_call_reads_again(table):
    table.catalog_error = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "BatchGetItem")
    with pytest.raises(ClientError):
        debit.handler(_usage(), None)
    assert table.ledger() == [] and COUNTER not in table.rows and debit._catalog_cache == {}

    table.catalog_error = None
    debit.handler(_usage(), None)  # the retry of the same event

    assert table.catalog_reads == 2
    (ledger_key,) = table.ledger()
    assert table.rows[ledger_key]["unpriced"] == {"BOOL": False}
    assert float(table.rows[ledger_key]["usd"]["N"]) == pytest.approx(USD)


def test_catalog_read_with_unprocessed_keys_raises_and_is_not_cached(table):
    table.unprocessed = True
    with pytest.raises(RuntimeError):
        debit.handler(_usage(), None)
    assert table.ledger() == [] and debit._catalog_cache == {}


def test_model_with_no_price_row_settles_at_zero_flagged_unpriced(table):
    debit.handler(_usage(model="vendor.never-published"), None)
    (ledger_key,) = table.ledger()
    row = table.rows[ledger_key]
    assert row["unpriced"] == {"BOOL": True} and row["price_source"] == {"S": "unpriced"}
    assert float(row["usd"]["N"]) == 0.0 and table.counter()["used_usd"] == 0.0
    assert "UnpricedModel" in table.metrics
    # "no row" is an answer, so it is cached
    debit.handler(_usage(model="vendor.never-published", response_id="resp-2"), None)
    assert table.catalog_reads == 1


def test_oldest_of_two_open_estimates_of_the_user_and_model_is_consumed(table):
    table.open_estimate("newer", "alice", created_at=TS - 5)
    table.open_estimate("older", "alice", created_at=TS - 50)
    debit.handler(_usage(), None)
    assert table.rows[("EST#older", "EST")]["state"] == {"S": "SETTLED"}
    assert table.rows[("EST#newer", "EST")]["state"] == {"S": "OPEN"}


def test_transaction_cancelled_by_a_concurrent_write_raises_and_the_retry_settles_whole(table):
    table.open_estimate("mine", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}
    before = copy.deepcopy(table.rows)
    table.conflicts = 1

    with pytest.raises(ClientError):
        debit.handler(_usage(), None)
    assert table.rows == before  # not settled without its estimate

    debit.handler(_usage(), None)
    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and c["est_usd"] == pytest.approx(0.0)
    assert table.rows[("EST#mine", "EST")]["state"] == {"S": "SETTLED"}


def test_same_response_id_with_other_token_counts_keeps_the_first_debit_and_is_counted(table):
    debit.handler(_usage(), None)
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(ts=TS + 60, output_tokens=900), None)

    assert table.rows == before
    assert table.metrics.count("DuplicateSettles") == 1 and table.metrics.count("DuplicateSettleMismatch") == 1


def test_redrive_after_settlement_changes_nothing(table):
    """A pricing outage fails the event; a later delivery settles it; the
    operator then redrives the queue, which still holds a copy."""
    table.catalog_error = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "BatchGetItem")
    with pytest.raises(ClientError):
        debit.handler(_usage(), None)
    table.catalog_error = None
    debit.handler(_usage(), None)
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(), None)  # redriven from the queue

    assert table.rows == before
    assert table.metrics.count("DuplicateSettles") == 1 and table.metrics.count("SettledCalls") == 1
    assert "DuplicateSettleMismatch" not in table.metrics
