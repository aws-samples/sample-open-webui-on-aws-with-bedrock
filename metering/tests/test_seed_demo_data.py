# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""scripts/seed-demo-metering-data.py: a run never overwrites a row, two runs
never share one, and cleanup deletes the rows of its own run only. DynamoDB
is an in-memory double that evaluates the two conditions the script sends."""

import importlib.util
import json
import os
import pathlib
import stat

import pytest
from botocore.exceptions import ClientError

ROOT = pathlib.Path(__file__).resolve().parents[2]
TABLE = "demo-table"
ARN = "arn:aws:dynamodb:us-east-1:123456789012:table/demo-table"


def _load():
    spec = importlib.util.spec_from_file_location("seed_demo_under_test", ROOT / "scripts" / "seed-demo-metering-data.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


demo = _load()


class Table:
    def __init__(self, arn=ARN):
        self.arn = arn
        self.items = {}  # (pk, sk) -> item
        self.fail_put_at = None  # the nth put_item raises a throttle

    def describe_table(self, TableName):
        assert TableName == TABLE
        return {"Table": {"TableArn": self.arn}}

    @staticmethod
    def _refused():
        return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "op")

    def put_item(self, TableName, Item, ConditionExpression):
        assert TableName == TABLE
        assert ConditionExpression == "attribute_not_exists(pk) AND attribute_not_exists(sk)"
        if self.fail_put_at is not None:
            self.fail_put_at -= 1
            if self.fail_put_at < 0:
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")
        key = (Item["pk"]["S"], Item["sk"]["S"])
        if key in self.items:
            raise self._refused()
        self.items[key] = Item

    def delete_item(self, TableName, Key, ConditionExpression, ExpressionAttributeValues):
        assert TableName == TABLE
        assert ConditionExpression == "attribute_not_exists(pk) OR demo_run = :run"
        key = (Key["pk"]["S"], Key["sk"]["S"])
        item = self.items.get(key)
        if item is not None and item.get("demo_run") != ExpressionAttributeValues[":run"]:
            raise self._refused()
        self.items.pop(key, None)


def _manifest(path):
    return json.loads(pathlib.Path(path).read_text())


def _keys(manifest):
    return {(k["pk"], k["sk"]) for k in manifest["keys"]}


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "run" / "manifest.json")


def test_a_seed_marks_every_row_and_lists_each_in_the_manifest(path):
    table = Table()
    demo.seed(table, TABLE, path)
    manifest = _manifest(path)
    assert (manifest["version"], manifest["table"], manifest["table_arn"]) == (3, TABLE, ARN)
    run = manifest["run_id"]
    assert len(table.items) == len(manifest["keys"]) > 20
    assert _keys(manifest) == set(table.items)
    for (pk, sk), item in table.items.items():
        assert item["demo"] == {"S": "1"} and item["demo_run"] == {"S": run}
        assert run in pk or run in sk  # no key another run or real traffic could hold
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    kinds = {pk.split("#", 1)[0] for pk, _ in table.items}
    assert kinds == {"USE", "LEDGER", "GROUP", "POLICY", "AUDIT"}
    assert sum(1 for pk, _ in table.items if pk.startswith("USE#")) == len(demo.DEMO_USERS)


def test_a_second_seed_is_refused_while_the_manifest_exists_and_writes_nothing(path):
    table = Table()
    demo.seed(table, TABLE, path)
    before = dict(table.items)
    manifest_before = _manifest(path)
    with pytest.raises(RuntimeError, match="manifest already exists"):
        demo.seed(table, TABLE, path)
    assert table.items == before and _manifest(path) == manifest_before


def test_two_runs_share_no_row_and_each_cleanup_takes_its_own(tmp_path):
    table = Table()
    first, second = str(tmp_path / "a.json"), str(tmp_path / "b.json")
    demo.seed(table, TABLE, first)
    demo.seed(table, TABLE, second)
    keys_first, keys_second = _keys(_manifest(first)), _keys(_manifest(second))
    assert keys_first and keys_second and not keys_first & keys_second
    assert set(table.items) == keys_first | keys_second
    real = ("USE#real-sub#2026-01", "COUNTER")
    table.items[real] = {"pk": {"S": real[0]}, "sk": {"S": real[1]}}

    demo.cleanup(table, TABLE, first)
    assert set(table.items) == keys_second | {real}
    assert not os.path.exists(first) and os.path.exists(second)
    demo.cleanup(table, TABLE, second)
    assert set(table.items) == {real}


def test_a_seed_that_fails_part_way_keeps_a_manifest_that_cleans_up_what_it_wrote(path):
    table = Table()
    table.fail_put_at = 7
    with pytest.raises(ClientError):
        demo.seed(table, TABLE, path)
    manifest = _manifest(path)
    assert len(table.items) == 7 and _keys(manifest) == set(table.items)
    demo.cleanup(table, TABLE, path)
    assert table.items == {} and not os.path.exists(path)


def test_a_row_that_exists_is_never_overwritten(path, monkeypatch):
    table = Table()
    monkeypatch.setattr(demo.uuid, "uuid4", lambda: type("U", (), {"hex": "0123456789abcdef"})())
    taken = (f"USE#demo-0123456789-aria#{demo.WINDOW}", "COUNTER")
    existing = {"pk": {"S": taken[0]}, "sk": {"S": taken[1]}, "used_usd": {"N": "1"}}
    table.items[taken] = existing
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        demo.seed(table, TABLE, path)
    assert table.items == {taken: existing}
    assert _manifest(path)["keys"] == []


def test_cleanup_twice_over_rows_already_gone_is_safe(path):
    table = Table()
    demo.seed(table, TABLE, path)
    saved = pathlib.Path(path).read_text()
    demo.cleanup(table, TABLE, path)
    pathlib.Path(path).write_text(saved)  # an operator kept a copy of the manifest
    demo.cleanup(table, TABLE, path)
    assert table.items == {}


def test_cleanup_leaves_a_row_whose_marker_changed_and_keeps_the_manifest(path):
    table = Table()
    demo.seed(table, TABLE, path)
    victim = next(iter(table.items))
    table.items[victim] = {**table.items[victim], "demo_run": {"S": "someone-else"}}
    with pytest.raises(RuntimeError, match="refused to delete 1 rows"):
        demo.cleanup(table, TABLE, path)
    assert set(table.items) == {victim} and os.path.exists(path)


@pytest.mark.parametrize(
    "change, table_name, arn, message",
    [
        ({}, "another-table", ARN, "does not match --table"),
        ({}, TABLE, ARN.replace("us-east-1", "eu-west-1"), "table ARN does not match"),
        ({"version": 2}, TABLE, ARN, "refusing unsafe cleanup"),
        ({"run_id": ""}, TABLE, ARN, "refusing unsafe cleanup"),
        ({"table_arn": ""}, TABLE, ARN, "refusing unsafe cleanup"),
    ],
)
def test_cleanup_refuses_another_table_account_region_or_an_old_manifest(path, change, table_name, arn, message):
    table = Table()
    demo.seed(table, TABLE, path)
    before = dict(table.items)
    pathlib.Path(path).write_text(json.dumps({**_manifest(path), **change}))
    table.arn = arn
    table.describe_table = lambda TableName: {"Table": {"TableArn": arn}}
    with pytest.raises(RuntimeError, match=message):
        demo.cleanup(table, table_name, path)
    assert table.items == before and os.path.exists(path)
