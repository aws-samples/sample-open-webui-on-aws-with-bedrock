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
        self.conflict_at = []  # each key: one transaction cancelled for a concurrent write to that row
        self.transactions = []  # every transaction sent, written or not
        self.between = []  # each is called once, after a settle's reads and before its write
        for r in pricing:
            self.put(r)

    def put(self, item):
        self.rows[(item["pk"]["S"], item["sk"]["S"])] = copy.deepcopy(item)

    def open_estimate(self, key, sub, created_at, usd="0.01", model=MODEL, window=None):
        self.put({"pk": {"S": f"EST#{key}"}, "sk": {"S": "EST"}, "state": {"S": "OPEN"},
                  "sub": {"S": sub}, "model": {"S": model}, "usd": {"N": usd},
                  "created_at": {"N": str(created_at)},
                  **({"window": {"S": window}} if window else {})})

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
        if cond == "tokens_in = :s0 AND tokens_out = :s1 AND tokens_cached = :s2":
            v = op["ExpressionAttributeValues"]
            return bool(row) and all(
                int(row[a]["N"]) == int(v[f":s{i}"]["N"])
                for i, a in enumerate(("tokens_in", "tokens_out", "tokens_cached")))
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
        self.transactions.append(copy.deepcopy(TransactItems))
        if self.between:
            self.between.pop(0)()
        ops = []
        for t in TransactItems:
            (kind, op), = t.items()
            src = op["Item"] if kind == "Put" else op["Key"]
            ops.append((kind, (src["pk"]["S"], src["sk"]["S"]), op))
        # as DynamoDB: "Transaction request cannot include multiple operations on one item"
        assert len({key for _, key, _ in ops}) == len(ops), [key for _, key, _ in ops]
        if not all(self._check(key, op) for _, key, op in ops):
            self._cancel(["None" if self._check(key, op) else "ConditionalCheckFailed" for _, key, op in ops])
        if self.conflicts:
            self.conflicts -= 1
            self._cancel(["TransactionConflict"] + ["None"] * (len(ops) - 1))
        if self.conflict_at:
            held = self.conflict_at.pop(0)
            assert held in [key for _, key, _ in ops], held
            self._cancel(["TransactionConflict" if key == held else "None" for _, key, _ in ops])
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

    with pytest.raises(ClientError) as cancelled:
        debit.handler(_usage(), None)
    # no reason is a failed condition: the invocation fails, Lambda sends the event again
    assert {r["Code"] for r in cancelled.value.response["CancellationReasons"]} == {"TransactionConflict", "None"}
    assert table.rows == before  # not settled without its estimate

    debit.handler(_usage(), None)
    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and c["est_usd"] == pytest.approx(0.0)
    assert table.rows[("EST#mine", "EST")]["state"] == {"S": "SETTLED"}


def _hold_stamp(table, monkeypatch, times, code="TransactionConflictException"):
    """Refuse the first `times` plain writes to the counter the way DynamoDB
    refuses one to an item that a transaction holds. Returns the tries and
    the waits between them."""
    real, tries, waits = table.update_item, [], []

    def update_item(**kw):
        tries.append(kw)
        if len(tries) <= times:
            raise ClientError({"Error": {"Code": code, "Message": "Transaction is ongoing for the item"}},
                              "UpdateItem")
        return real(**kw)

    monkeypatch.setattr(table, "update_item", update_item)
    monkeypatch.setattr(debit.time, "sleep", waits.append)
    monkeypatch.setattr(debit.random, "uniform", lambda low, high: (low, high))
    return tries, waits


def test_threshold_stamp_refused_for_a_transactions_hold_is_tried_again(table, monkeypatch):
    tries, waits = _hold_stamp(table, monkeypatch, 2)

    debit.handler(_usage(), None)

    assert len(tries) == 3
    assert all(t["Key"] == {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}} for t in tries)
    c = table.counter()
    assert c["hard_limit_usd"] == 5.0 and c["soft_limit_usd"] == 4.0  # stamped by the third try
    assert c["used_usd"] == pytest.approx(USD)
    # a random wait before each further try, its ceiling doubled each time
    assert waits == [(0, 0.02), (0, 0.04)]


def test_threshold_stamp_held_through_every_try_is_left_to_the_next_settlement(table, monkeypatch, caplog):
    tries, waits = _hold_stamp(table, monkeypatch, 99)

    with caplog.at_level("WARNING"):
        debit.handler(_usage(), None)  # the settlement stands and the invocation does not fail

    assert len(tries) == debit.STAMP_ATTEMPTS == 5
    assert waits == [(0, 0.02), (0, 0.04), (0, 0.08), (0, 0.16)]  # none after the last try
    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and "hard_limit_usd" not in c
    assert "threshold check found the counter busy for alice" in caplog.text

    monkeypatch.undo()
    monkeypatch.setattr(debit, "ddb", table)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: None)
    debit.handler(_usage(response_id="resp-2"), None)
    assert table.counter()["hard_limit_usd"] == 5.0


def test_threshold_stamp_refused_for_any_other_cause_is_not_tried_again(table, monkeypatch, caplog):
    tries, waits = _hold_stamp(table, monkeypatch, 99, code="ProvisionedThroughputExceededException")

    with caplog.at_level("WARNING"):
        debit.handler(_usage(), None)

    assert len(tries) == 1 and waits == []
    assert table.counter()["used_usd"] == pytest.approx(USD)
    assert "threshold check failed for alice" in caplog.text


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


# ── Message sums: Open WebUI 0.12.5 and later ────────────────────────────────
# The event holds the sum of every model call made under its message id. The
# charge is that sum less what the record of the message says is charged.
SUM = {"chat_id": "c1", "message_id": "m1", "response_id": "", "usage_scope": "message"}
FIRST = {"input_tokens": 1000, "output_tokens": 400}
BOTH = {"input_tokens": 2450, "output_tokens": 650}


# ── An estimate of one month settled by a usage event of the next ───────────
# The interceptor adds an estimate to the counter of the month of its
# admission; the settlement takes it off that counter, not the event's.

JUNE = ("USE#alice#2026-06", "COUNTER")
JULY_1 = TS - 14 * 86400  # 2026-07-01T00:00:00Z
ADMITTED = JULY_1 - 10  # 2026-06-30T23:59:50Z
ENDED = JULY_1 + 20
JULY = ("USE#alice#2026-07", "COUNTER")


def _numbers(table, key):
    return {k: float(v["N"]) for k, v in table.rows.get(key, {}).items() if "N" in v}


def _june_holds(table, usd="0.02", **estimate):
    """June's counter as the interceptor left it: one open estimate on it."""
    table.open_estimate("late", "alice", created_at=ADMITTED, usd=usd, **estimate)
    table.rows[JUNE] = {"pk": {"S": JUNE[0]}, "sk": {"S": "COUNTER"}, "w": {"S": "2026-06"},
                        "used_usd": {"N": "1.5"}, "est_usd": {"N": usd}, "req_count": {"N": "7"}}


def _counter_updates(tx):
    return [t["Update"] for t in tx if "Update" in t and t["Update"]["Key"]["sk"] == {"S": "COUNTER"}]


def test_estimate_of_the_month_before_comes_off_that_months_counter(table):
    _june_holds(table, window="2026-06")

    debit.handler(_usage(ts=ENDED), None)

    june, july = _numbers(table, JUNE), _numbers(table, JULY)
    assert june["est_usd"] == pytest.approx(0.0)
    assert june["used_usd"] == 1.5 and june["req_count"] == 7  # nothing of the charge
    assert table.rows[JUNE]["w"] == {"S": "2026-06"}
    assert "est_usd" not in table.rows[JULY]  # never held the estimate: not written, not below 0
    assert july["used_usd"] == pytest.approx(USD) and july["req_count"] == 1
    assert july["used_in"] == 1000 and july["used_out"] == 100
    assert table.rows[JULY]["w"] == {"S": "2026-07"}
    assert [k[0] for k in table.ledger()] == ["LEDGER#2026-07-01"]
    assert table.rows[("EST#late", "EST")]["state"] == {"S": "SETTLED"}
    (tx,) = table.transactions  # one transaction: both counters, or neither
    assert [u["Key"]["pk"]["S"] for u in _counter_updates(tx)] == [JULY[0], JUNE[0]]
    assert "est_usd" not in _counter_updates(tx)[0]["UpdateExpression"]
    assert "used_usd" not in _counter_updates(tx)[1]["UpdateExpression"]


def test_estimate_of_the_events_month_is_one_counter_update(table):
    """A transaction refuses two operations on one item."""
    table.open_estimate("mine", "alice", created_at=TS - 10, usd="0.02", window="2026-07")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    debit.handler(_usage(), None)

    (tx,) = table.transactions
    (update,) = _counter_updates(tx)
    assert update["Key"]["pk"] == {"S": COUNTER[0]} and "est_usd" in update["UpdateExpression"]
    keys = [(op.get("Item") or op["Key"])["pk"]["S"] for t in tx for op in t.values()]
    assert len(keys) == len(set(keys)) == 4
    c = table.counter()
    assert c["est_usd"] == pytest.approx(0.0) and c["used_usd"] == pytest.approx(USD)


def test_estimate_without_a_window_comes_off_the_month_it_was_made_in(table):
    _june_holds(table)  # a row of a version that wrote no window

    debit.handler(_usage(ts=ENDED), None)

    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0)
    assert "est_usd" not in table.rows[JULY] and _numbers(table, JULY)["used_usd"] == pytest.approx(USD)


def test_estimates_window_is_read_before_its_time(table):
    """The interceptor writes both from one clock; where a row's differ, the
    counter that was written is the one its window names."""
    _june_holds(table, window="2026-06")
    table.rows[("EST#late", "EST")]["created_at"] = {"N": str(JULY_1 + 5)}

    debit.handler(_usage(ts=ENDED), None)

    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0) and "est_usd" not in table.rows[JULY]


def test_estimates_counter_that_held_only_estimates_is_stamped_with_its_own_month(table):
    """The admission writes no w: the settlement's stamp is the estimate's
    month, not the event's, so the row is listed under June."""
    _june_holds(table, window="2026-06")
    del table.rows[JUNE]["w"]

    debit.handler(_usage(ts=ENDED), None)

    assert table.rows[JUNE]["w"] == {"S": "2026-06"} and table.rows[JUNE]["updated_at"] == {"N": str(ENDED)}


def test_estimate_of_a_later_month_than_its_event_comes_off_its_own_counter(table):
    """An event sent again late (a redrive) with its first time, matched to an
    estimate admitted since."""
    table.open_estimate("next", "alice", created_at=TS, usd="0.02", window="2026-07")
    table.rows[JULY] = {"pk": {"S": JULY[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    debit.handler(_usage(ts=ADMITTED), None)

    assert _numbers(table, JULY) == pytest.approx({"est_usd": 0.0, "updated_at": ADMITTED})
    assert "est_usd" not in table.rows[JUNE] and _numbers(table, JUNE)["used_usd"] == pytest.approx(USD)
    assert [k[0] for k in table.ledger()] == ["LEDGER#2026-06-30"]


def test_estimate_with_neither_window_nor_time_comes_off_the_events_month():
    assert debit._estimate_window({"pk": {"S": "EST#x"}}, "2026-07") == "2026-07"
    assert debit._estimate_window({"created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-06"
    assert debit._estimate_window({"created_at": {"N": f"{ADMITTED}.5"}}, "2026-07") == "2026-06"
    assert debit._estimate_window(
        {"window": {"S": "2026-05"}, "created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-05"


def test_estimate_of_the_month_before_swept_first_touches_neither_counters_estimates(table):
    _june_holds(table, window="2026-06")

    def swept():  # the sweeper's refund: the estimate closed and taken off June, in one write
        table.rows[("EST#late", "EST")]["state"] = {"S": "REFUNDED"}
        table.rows[JUNE]["est_usd"] = {"N": "0.0"}

    table.between.append(swept)

    debit.handler(_usage(ts=ENDED), None)

    # as the sweeper left it: the retry does not write June's counter at all
    assert _numbers(table, JUNE) == {"used_usd": 1.5, "est_usd": 0.0, "req_count": 7}
    assert "est_usd" not in table.rows[JULY] and _numbers(table, JULY)["used_usd"] == pytest.approx(USD)
    first, retry = table.transactions
    assert len(_counter_updates(first)) == 2
    (update,) = _counter_updates(retry)
    assert update["Key"]["pk"] == {"S": JULY[0]} and "est_usd" not in update["UpdateExpression"]
    assert len(table.ledger()) == 1 and table.rows[("EST#late", "EST")]["state"] == {"S": "REFUNDED"}


def test_a_hold_on_the_estimates_counter_raises_and_the_retry_settles_whole(table):
    """An admission or the sweeper holds June's counter: no condition failed,
    so the charge is not written without its estimate."""
    _june_holds(table, window="2026-06")
    before = copy.deepcopy(table.rows)
    table.conflict_at.append(JUNE)

    with pytest.raises(ClientError) as cancelled:
        debit.handler(_usage(ts=ENDED), None)
    reasons = [r["Code"] for r in cancelled.value.response["CancellationReasons"]]
    assert reasons == ["None", "None", "None", "TransactionConflict", "None"]
    assert table.rows == before and len(table.transactions) == 1  # no retry without the estimate

    debit.handler(_usage(ts=ENDED), None)
    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0)
    assert _numbers(table, JULY)["used_usd"] == pytest.approx(USD) and "est_usd" not in table.rows[JULY]
    assert table.rows[("EST#late", "EST")]["state"] == {"S": "SETTLED"}


def test_threshold_check_reads_the_events_month(table, monkeypatch):
    _june_holds(table, window="2026-06")
    checked = []
    monkeypatch.setattr(debit, "_threshold_check", lambda sub, window: checked.append((sub, window)))

    debit.handler(_usage(ts=ENDED), None)

    assert checked == [("alice", "2026-07")]


def _usd(tin, tout):
    return tin * 2.2e-06 + tout * 1.1e-05


def _records(table):
    return {k[0]: {a: int(r[a]["N"]) for a in ("tokens_in", "tokens_out", "tokens_cached")}
            for k, r in table.rows.items() if k[1] == "DEBITED"}


def _charged(table):
    """(tokens_in, tokens_out) of each ledger row, in the order of their keys."""
    return [(int(table.rows[k]["tokens_in"]["N"]), int(table.rows[k]["tokens_out"]["N"])) for k in table.ledger()]


def test_continued_reply_is_charged_for_what_its_sum_adds(table):
    """1000/400, then the same message continued by a call of 1450/250: the
    second event says 2450/650 and is charged 1450/250, with its own estimate."""
    table.open_estimate("first", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.05"}}
    debit.handler(_usage(**SUM, **FIRST), None)
    table.open_estimate("continuation", "alice", created_at=TS + 50, usd="0.03")

    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH, cached_tokens=700), None)

    assert _charged(table) == [(1000, 400), (1450, 250)]
    c = table.counter()
    assert (c["used_in"], c["used_out"], c["req_count"]) == (2450, 650, 2)
    assert c["used_usd"] == pytest.approx(_usd(2450, 650)) and c["est_usd"] == pytest.approx(0.0)
    assert table.rows[("EST#continuation", "EST")]["state"] == {"S": "SETTLED"}
    assert list(_records(table).values()) == [{"tokens_in": 2450, "tokens_out": 650, "tokens_cached": 700}]
    second = table.rows[table.ledger()[1]]
    assert second["usd"] == {"N": str(round(_usd(1450, 250), 8))} and second["tokens_cached"] == {"N": "700"}
    assert (second["sum_in"], second["sum_out"]) == ({"N": "2450"}, {"N": "650"})
    assert "chat_id" not in second and "message_id" not in second  # they are on the record
    (record,) = [r for k, r in table.rows.items() if k[1] == "DEBITED"]
    assert (record["chat_id"], record["message_id"]) == ({"S": "c1"}, {"S": "m1"})
    assert record["ttl"] == second["ttl"] and not {"sub", "state", "w"} & set(record)
    assert not [k for k in table.rows if k[0].startswith("IDEM#")]
    assert "DuplicateSettles" not in table.metrics


def test_redelivery_of_either_event_of_a_message_sum_changes_nothing(table):
    debit.handler(_usage(**SUM, **FIRST), None)
    after_first = copy.deepcopy(table.rows)
    debit.handler(_usage(ts=TS + 90000, **SUM, **FIRST), None)  # before the continuation
    assert table.rows == after_first

    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH), None)
    before = copy.deepcopy(table.rows)
    table.open_estimate("of another call", "alice", created_at=TS + 100)
    for again in (FIRST, BOTH):
        debit.handler(_usage(ts=TS + 90000, **SUM, **again), None)

    # nothing to charge looks for no estimate and consumes none
    assert table.rows.pop(("EST#of another call", "EST"))["state"] == {"S": "OPEN"}
    assert table.rows == before and table.queries == 2
    assert table.metrics.count("DuplicateSettles") == 3 and "DuplicateSettleMismatch" not in table.metrics


def test_message_sums_out_of_order_charge_the_larger_sum_once(table):
    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH), None)
    before = copy.deepcopy(table.rows)

    debit.handler(_usage(**SUM, **FIRST), None)

    assert table.rows == before and _charged(table) == [(2450, 650)]
    assert table.counter()["used_usd"] == pytest.approx(_usd(2450, 650))


def test_a_count_below_its_record_is_charged_nothing_and_the_record_keeps_the_larger(table):
    debit.handler(_usage(**SUM, input_tokens=1000, output_tokens=400, cached_tokens=300), None)

    debit.handler(_usage(ts=TS + 60, **SUM, input_tokens=900, output_tokens=650, cached_tokens=0), None)

    assert _charged(table) == [(1000, 400), (0, 250)]
    assert list(_records(table).values()) == [{"tokens_in": 1000, "tokens_out": 650, "tokens_cached": 300}]
    assert table.counter()["used_usd"] == pytest.approx(_usd(1000, 650))


def test_two_events_of_a_message_settled_at_once_charge_the_larger_sum_once(table):
    """The second event's settle reads the record, then the first's lands
    before its write: it is refused, reads again and charges what is left.
    Not a duplicate, and its estimate is consumed once."""
    debit.handler(_usage(**SUM, **FIRST), None)
    table.open_estimate("continuation", "alice", created_at=TS + 50)
    table.between.append(lambda: debit.handler(_usage(ts=TS + 60, **SUM, input_tokens=2000, output_tokens=500), None))

    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH), None)

    assert sorted(_charged(table)) == [(450, 150), (1000, 100), (1000, 400)]
    c = table.counter()
    assert (c["used_in"], c["used_out"]) == (2450, 650) and c["used_usd"] == pytest.approx(_usd(2450, 650))
    assert list(_records(table).values()) == [{"tokens_in": 2450, "tokens_out": 650, "tokens_cached": 0}]
    assert table.metrics.count("MessageSumRaces") == 1 and "DuplicateSettles" not in table.metrics
    assert table.rows[("EST#continuation", "EST")]["state"] == {"S": "SETTLED"}
    assert c["est_usd"] == pytest.approx(-0.01) and c["req_count"] == 3  # one estimate, taken once


def test_an_older_event_sent_again_does_not_bring_the_records_expiry_forward(table):
    debit.handler(_usage(**SUM, **FIRST), None)
    (record,) = [k for k in table.rows if k[1] == "DEBITED"]
    expiry = table.rows[record]["ttl"]

    debit.handler(_usage(ts=TS - 90000, **SUM, input_tokens=900, output_tokens=650), None)

    assert _charged(table) == [(0, 250), (1000, 400)] and table.rows[record]["ttl"] == expiry


def test_first_events_of_a_message_settled_at_once_are_one_charge(table):
    """No record yet when both read: the same event twice at once."""
    table.between.append(lambda: debit.handler(_usage(**SUM, **FIRST), None))

    debit.handler(_usage(**SUM, **FIRST), None)

    assert _charged(table) == [(1000, 400)] and table.counter()["req_count"] == 1
    assert table.metrics.count("MessageSumRaces") == 1 and table.metrics.count("DuplicateSettles") == 1


def test_a_record_that_moves_under_every_round_fails_the_invocation(table):
    debit.handler(_usage(**SUM, input_tokens=1, output_tokens=1), None)
    (record,) = [k for k in table.rows if k[1] == "DEBITED"]

    def moved():  # as another event of the message, settled since the read
        table.rows[record]["tokens_in"] = {"N": str(int(table.rows[record]["tokens_in"]["N"]) + 1)}
    table.between.extend([moved] * 5)
    before = table.ledger()

    with pytest.raises(RuntimeError, match="retried"):
        debit.handler(_usage(**SUM, **BOTH), None)

    assert table.ledger() == before and table.metrics.count("MessageSumRaces") == 5


def test_estimate_of_a_message_sum_settled_by_another_writer_still_lands_the_charge(table):
    table.open_estimate("e", "alice", created_at=TS - 10, usd="0.02")
    table.between.append(lambda: table.rows[("EST#e", "EST")].update(state={"S": "SWEPT"}))

    debit.handler(_usage(**SUM, **FIRST), None)

    assert _charged(table) == [(1000, 400)]
    c = table.counter()
    assert c["used_usd"] == pytest.approx(_usd(1000, 400)) and "est_usd" not in c
    assert table.rows[("EST#e", "EST")]["state"] == {"S": "SWEPT"}


def test_estimate_and_record_of_a_message_sum_both_taken_by_other_writers(table):
    """The estimate is swept before the write; the record moves before the
    write without the estimate. The settle reads again and charges the rest."""
    debit.handler(_usage(**SUM, input_tokens=1, output_tokens=1), None)
    (record,) = [k for k in table.rows if k[1] == "DEBITED"]
    table.open_estimate("e", "alice", created_at=TS - 10, usd="0.02")
    table.between.append(lambda: table.rows[("EST#e", "EST")].update(state={"S": "SWEPT"}))
    table.between.append(lambda: table.rows[record].update(tokens_in={"N": "1000"}, tokens_out={"N": "400"}))

    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH), None)

    assert _charged(table) == [(1, 1), (1450, 250)]
    assert table.metrics.count("MessageSumRaces") == 1 and table.rows[("EST#e", "EST")]["state"] == {"S": "SWEPT"}


def test_a_ledger_row_without_its_record_fails_the_invocation_and_charges_nothing(table):
    """Not a state the debit leaves: the record and its ledger rows are written
    together. The event fails to the queue instead of being charged twice."""
    debit.handler(_usage(**SUM, **FIRST), None)
    (record,) = [k for k in table.rows if k[1] == "DEBITED"]
    del table.rows[record]
    before = copy.deepcopy(table.rows)

    for estimate in (False, True):
        if estimate:
            table.open_estimate("e", "alice", created_at=TS - 10)
            before = copy.deepcopy(table.rows)
        with pytest.raises(ClientError):
            debit.handler(_usage(**SUM, **FIRST), None)
        assert table.rows == before


def test_message_sum_cancelled_by_a_concurrent_write_raises_and_the_retry_settles_whole(table):
    table.conflicts = 1
    with pytest.raises(ClientError):
        debit.handler(_usage(**SUM, **FIRST), None)
    assert not table.ledger() and not _records(table)

    debit.handler(_usage(**SUM, **FIRST), None)

    assert _charged(table) == [(1000, 400)]


@pytest.mark.parametrize("other", [
    {"sub": "mallory"},
    {"model": "bedrock/cheap.model-v1"},
    {"model": f"bedrock/global.{MODEL}"},
])
def test_an_event_of_another_subject_or_model_does_not_stand_in_for_a_message_sum(table, other):
    """`POST /api/chat/completed` runs the filter on a body the client wrote,
    and the client can know its next message id: an event sent first with
    large counts, under an unpriced model or by another user, is a record of
    its own. The real reply is charged in full."""
    debit.handler(_usage(**{**SUM, "input_tokens": 10 ** 9, "output_tokens": 10 ** 9, **other}), None)
    mine_before = table.counter().get("used_usd", 0.0) if "sub" not in other else 0.0

    debit.handler(_usage(ts=TS + 60, **SUM, **BOTH), None)

    assert len(_records(table)) == 2 and len(table.ledger()) == 2
    assert (2450, 650) in _charged(table)
    assert table.counter()["used_usd"] - mine_before == pytest.approx(_usd(2450, 650))


def test_two_messages_with_the_same_sums_in_the_same_second_are_two_ledger_rows(table):
    debit.handler(_usage(**SUM, **FIRST), None)
    debit.handler(_usage(**{**SUM, "message_id": "m2"}, **FIRST), None)
    debit.handler(_usage(**{**SUM, "sub": "bob"}, **FIRST), None)

    assert len(table.ledger()) == 3 and len({table.rows[k]["idem"]["S"] for k in table.ledger()}) == 3


def test_message_sum_keys_hold_no_text_of_the_client(table):
    """Chat and message ids are the client's to choose; the keys are a digest."""
    debit.handler(_usage(**{**SUM, "chat_id": "c#1" * 400, "message_id": "m#" * 900}, **FIRST), None)

    (record,), (ledger,) = _records(table), table.ledger()
    assert re.fullmatch(r"DEBITED#[0-9a-f]{64}", record)
    assert re.fullmatch(rf"{TS}#sum#[0-9a-f]{{64}}#1000#400", ledger[1])


@pytest.mark.parametrize("event", [
    {"chat_id": "c1", "message_id": "m1", "response_id": ""},                              # an older filter
    {"chat_id": "c1", "message_id": "m1", "response_id": "", "usage_scope": "turn"},      # before 0.12.5
    {"chat_id": "c1", "message_id": "", "response_id": "", "usage_scope": "message", "estimate_key": "k"},  # no message
    {"chat_id": "", "message_id": "m1", "response_id": "", "usage_scope": "message", "estimate_key": "k"},  # no chat
])
def test_an_event_that_is_not_a_message_sum_settles_whole_and_once(table, event):
    """The canary's event, a dropped event of an older filter sent again, a
    turn of an Open WebUI that sums per turn: the counts are the charge."""
    debit.handler(_usage(**event, **FIRST), None)
    debit.handler(_usage(ts=TS + 60, **event, **BOTH), None)
    debit.handler(_usage(ts=TS + 90, **event, **BOTH), None)

    assert _charged(table) == [(1000, 400), (2450, 650)] and not _records(table)
    assert table.counter()["used_usd"] == pytest.approx(_usd(3450, 1050))
    assert table.metrics.count("DuplicateSettles") == 1


def test_message_sums_estimate_of_the_month_before_comes_off_that_months_counter(table):
    _june_holds(table, window="2026-06")

    debit.handler(_usage(ts=ENDED, **SUM, **FIRST), None)

    assert _numbers(table, JUNE) == pytest.approx({"used_usd": 1.5, "est_usd": 0.0, "req_count": 7,
                                                   "updated_at": ENDED})
    july = _numbers(table, JULY)
    assert "est_usd" not in table.rows[JULY]
    assert july["used_usd"] == pytest.approx(_usd(1000, 400)) and july["req_count"] == 1
    assert _charged(table) == [(1000, 400)] and table.ledger()[0][0] == "LEDGER#2026-07-01"
    assert table.rows[("EST#late", "EST")]["state"] == {"S": "SETTLED"}
    (tx,) = table.transactions
    assert [u["Key"]["pk"]["S"] for u in _counter_updates(tx)] == [JULY[0], JUNE[0]]


def test_message_sums_estimate_of_the_month_before_swept_first_touches_neither_counters_estimates(table):
    _june_holds(table, window="2026-06")
    table.between.append(lambda: table.rows[("EST#late", "EST")].update(state={"S": "REFUNDED"}))
    june = copy.deepcopy(table.rows[JUNE])

    debit.handler(_usage(ts=ENDED, **SUM, **FIRST), None)

    assert table.rows[JUNE] == june and "est_usd" not in table.rows[JULY]
    assert _charged(table) == [(1000, 400)]
    (update,) = _counter_updates(table.transactions[-1])
    assert update["Key"]["pk"] == {"S": JULY[0]} and "est_usd" not in update["UpdateExpression"]


def test_message_sum_with_a_hold_on_the_estimates_counter_raises(table):
    _june_holds(table, window="2026-06")
    before = copy.deepcopy(table.rows)
    table.conflict_at.append(JUNE)

    with pytest.raises(ClientError) as cancelled:
        debit.handler(_usage(ts=ENDED, **SUM, **FIRST), None)

    reasons = [r["Code"] for r in cancelled.value.response["CancellationReasons"]]
    assert reasons == ["None", "None", "None", "TransactionConflict", "None"]
    assert table.rows == before and len(table.transactions) == 1

    debit.handler(_usage(ts=ENDED, **SUM, **FIRST), None)
    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0) and "est_usd" not in table.rows[JULY]
    assert _charged(table) == [(1000, 400)] and table.rows[("EST#late", "EST")]["state"] == {"S": "SETTLED"}


def test_message_sums_estimate_of_the_events_month_is_one_counter_update(table):
    table.open_estimate("mine", "alice", created_at=TS - 10, usd="0.02", window="2026-07")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    debit.handler(_usage(**SUM, **FIRST), None)

    (tx,) = table.transactions
    (update,) = _counter_updates(tx)
    assert "est_usd" in update["UpdateExpression"] and table.counter()["est_usd"] == pytest.approx(0.0)
