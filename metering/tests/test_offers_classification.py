# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Usage-type classification + merge determinism (design D5, D7, contract §1).

Every dimension in the real trimmed offer fixtures must land in exactly one
bucket — grid, excluded, or unclassified — with NO silent None drop, and the
merge must be deterministic (identical duplicate silent; conflict keeps MAX
and records a rate_conflicts entry).
"""

import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # metering/ -> import pricing

from pricing import offers  # noqa: E402
from pricing.offers import (  # noqa: E402
    EXCLUDED, GRID, UNCLASSIFIED, ParseAccounting, ParsedRate, classify_usagetype,
    merge_rate,
)

_FILE_ORDER = [
    ("offer_foundation_models.json", "AmazonBedrockFoundationModels"),
    ("offer_bedrock.json", "AmazonBedrock"),
    ("offer_service.json", "AmazonBedrockService"),
]


def _fixture(name: str) -> dict:
    return json.loads((HERE / "fixtures" / name).read_text(encoding="utf-8"))


def _every_usagetype():
    for fixture_name, svc in _FILE_ORDER:
        off = _fixture(fixture_name)
        for product in off.get("products", {}).values():
            ut = product.get("attributes", {}).get("usagetype", "")
            if ut:
                yield ut, svc


# ── D5 / contract §1: every dimension classified, no silent None ────────────

def test_every_dimension_lands_in_exactly_one_bucket():
    total = grid = excluded = unclassified = 0
    for ut, svc in _every_usagetype():
        v = classify_usagetype(ut, svc)
        total += 1
        assert v.kind in (GRID, EXCLUDED, UNCLASSIFIED), (ut, v.kind)
        assert v is not None  # never a bare None (contract §1)
        if v.kind == GRID:
            grid += 1
            assert v.classified is not None
        elif v.kind == EXCLUDED:
            excluded += 1
            # non-text-modality added after the live nova-sonic regression
            # (speech-token SKUs colliding onto the text leaf, 2026-08-21)
            assert v.rule in ("custom-model", "apo-optimize-prompt",
                              "non-text-modality")
        else:
            unclassified += 1
    assert total == grid + excluded + unclassified
    assert grid > 0 and total > grid  # both priced and non-token dims present


def test_named_exclusions_are_recorded_not_dropped():
    for ut in ("USE1-anthropic.claude-custom-model-input-tokens",
               "USE1-MP:USE1_CustomModelInputTokenCount-Units"):
        v = classify_usagetype(ut, "svc")
        assert v.kind == EXCLUDED and v.rule == "custom-model", ut
    v = classify_usagetype("USE1-APO-optimizePrompt-tokens", "svc")
    assert v.kind == EXCLUDED and v.rule == "apo-optimize-prompt"


def test_unknown_qualifier_is_loud_unclassified_never_silent():
    # an unknown qualifier token must surface, not vanish
    v = classify_usagetype("USE1-MP:USE1_input_tokens_wibble-Units", "svc")
    assert v.kind == UNCLASSIFIED
    # a token dimension with a real grammar still grids
    v = classify_usagetype("USE1-MP:USE1_input_tokens_global_standard-Units", "svc")
    assert v.kind == GRID and v.classified.routing == "global"


def test_parse_offer_accounts_all_non_grid_dimensions():
    acc = ParseAccounting()
    gridded = 0
    for fixture_name, svc in _FILE_ORDER:
        rates, _ = offers.parse_offer(_fixture(fixture_name), "us-east-1", svc, acc)
        gridded += len(rates)
    # the three lists exist with the contract's exact shapes
    for e in acc.excluded:
        assert set(e) == {"usage_type", "rule"}
    for u in acc.unclassified:
        assert set(u) == {"usage_type", "service_code"}
    # zero silent drops: every fixture usage type is either gridded (a rate),
    # excluded, or unclassified — reconcile the counts.
    all_uts = list(_every_usagetype())
    grid_uts = {ut for ut, _ in all_uts} - {e["usage_type"] for e in acc.excluded} \
        - {u["usage_type"] for u in acc.unclassified}
    # every usage type that produced no rate is on one of the two lists
    accounted = ({e["usage_type"] for e in acc.excluded}
                 | {u["usage_type"] for u in acc.unclassified}
                 | grid_uts)
    assert accounted == {ut for ut, _ in all_uts}
    assert gridded > 0


# ── the `ultrafast` tier: a grid leaf of its own ────────────────────────────

# The 16 usage types each of three marketplace products carries at this tier
# (AmazonBedrockFoundationModels 20261208131252, us-east-1): four directions,
# with and without the long-context and the global marker.
_ULTRAFAST_DIRECTIONS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_read_tokens": "cache_read",
    "cache_write_tokens_30m": "cache_write_30m",
}
_ULTRAFAST_SHAPES = [
    (f"USE1-MP:USE1_{stem}{ctx}{routing}_ultrafast-Units", direction,
     "global" if routing else "in_region", "long" if ctx else "default")
    for stem, direction in _ULTRAFAST_DIRECTIONS.items()
    for ctx in ("", "_long_ctx")
    for routing in ("", "_global")
]


def test_ultrafast_is_a_tier_of_its_own_on_all_16_shapes():
    assert len(_ULTRAFAST_SHAPES) == 16
    for ut, direction, routing, context in _ULTRAFAST_SHAPES:
        v = classify_usagetype(ut, "AmazonBedrockFoundationModels")
        assert v.kind == GRID, ut
        assert v.classified == offers.Classified(direction, "ultrafast", routing, context), ut
        # the same shape at the standard tier is a different leaf
        std = classify_usagetype(ut.replace("_ultrafast-", "_standard-"),
                                 "AmazonBedrockFoundationModels")
        assert std.kind == GRID and std.classified == offers.Classified(
            direction, "standard", routing, context), ut


def _mp_offer(rows):
    """A marketplace offer file of one product: [(usage type, USD per 1M)]."""
    products, terms = {}, {}
    for i, (ut, usd) in enumerate(rows):
        sku = f"SKU{i}"
        products[sku] = {"attributes": {
            "regionCode": "us-east-1", "usagetype": ut,
            "servicename": "Vendor Model X (Amazon Bedrock Edition)"}}
        terms[sku] = {f"{sku}.T": {"effectiveDate": "2026-12-01T00:00:00Z", "priceDimensions": {
            f"{sku}.T.D": {"unit": "1M tokens", "pricePerUnit": {"USD": usd}}}}}
    return {"version": "TEST", "products": products, "terms": {"OnDemand": terms}}


def test_ultrafast_rates_grid_apart_from_standard_and_leave_it_unchanged():
    from pricing.resolver import UNIT_PER_1M, resolve_rate

    # one price per shape, so a rate on the wrong leaf is a wrong number
    price = {ut: 100.0 + i for i, (ut, *_) in enumerate(_ULTRAFAST_SHAPES)}
    rows = [(ut, str(usd)) for ut, usd in price.items()]
    rows += [("USE1-MP:USE1_input_tokens_standard-Units", "2"),
             ("USE1-MP:USE1_output_tokens_standard-Units", "8")]
    acc = ParseAccounting()
    rates, _ = offers.parse_offer(_mp_offer(rows), "us-east-1",
                                  "AmazonBedrockFoundationModels", acc)
    assert acc.unclassified == [] and acc.excluded == []
    assert len(rates) == 18
    assert sum(r.tier == "ultrafast" for r in rates) == 16
    grid: dict = {}
    for r in rates:
        merge_rate(grid, r, acc)
    # no ultrafast rate landed on a standard leaf (merge_rate would have kept
    # the higher of the two and recorded a conflict)
    assert acc.rate_conflicts == []
    assert grid["in_region"]["standard"]["default"] == {"input": 2.0, "output": 8.0}
    assert set(grid["in_region"]["ultrafast"]) == {"default", "long"}
    assert set(grid["global"]) == {"ultrafast"}
    for ut, direction, routing, context in _ULTRAFAST_SHAPES:
        assert grid[routing]["ultrafast"][context][direction] == price[ut], ut

    entry = {"published": {"rates": grid, "_UNIT": UNIT_PER_1M, "offer_version": "TEST"}}
    # a settle that names no tier is priced at standard, as before
    std = resolve_rate(entry, "input")
    assert (std.usd_per_1m, std.matched_tier, std.fallback) == (2.0, "standard", False)
    # one that names the tier reads its own leaf, with no substitution
    fast = resolve_rate(entry, "input", tier="ultrafast", context="long")
    assert (fast.usd_per_1m, fast.matched_tier, fast.matched_context, fast.fallback) == (
        price["USE1-MP:USE1_input_tokens_long_ctx_ultrafast-Units"], "ultrafast", "long", False)


# ── `cached_input_tokens`: the cache-read rate, not a second input rate ─────

def test_cached_input_tokens_is_cache_read():
    for ut, context in (
            ("USE1-MP:USE1_cached_input_tokens_standard-Units", "default"),
            ("USE1-MP:USE1_cached_input_tokens_long_ctx_standard-Units", "long")):
        v = classify_usagetype(ut, "AmazonBedrockFoundationModels")
        assert v.kind == GRID, ut
        assert v.classified == offers.Classified("cache_read", "standard", "in_region", context), ut
    # a model name that ends in "cached" is still only a name before `output`
    v = classify_usagetype("USE1-cached-output-tokens", "AmazonBedrock")
    assert v.classified.direction == "output"
    # only the token directly before `input` counts
    v = classify_usagetype("USE1-cached-foo-input-tokens", "AmazonBedrock")
    assert v.classified.direction == "input"
    # the qualifiers after it are read as on any other direction
    v = classify_usagetype("USE1-MP:USE1_cached_input_tokens_long_ctx_global_priority-Units",
                           "AmazonBedrockFoundationModels")
    assert v.classified == offers.Classified("cache_read", "priority", "global", "long")


def test_cached_input_rate_does_not_conflict_with_the_input_rate():
    acc = ParseAccounting()
    rates, _ = offers.parse_offer(_mp_offer([
        ("USE1-MP:USE1_input_tokens_standard-Units", "5.5"),
        ("USE1-MP:USE1_cached_input_tokens_standard-Units", "0.55"),
        ("USE1-MP:USE1_output_tokens_standard-Units", "33"),
    ]), "us-east-1", "AmazonBedrockFoundationModels", acc)
    grid: dict = {}
    for r in rates:
        merge_rate(grid, r, acc)
    assert acc.rate_conflicts == [] and acc.unclassified == []
    assert grid["in_region"]["standard"]["default"] == {
        "input": 5.5, "cache_read": 0.55, "output": 33.0}


# ── D7: deterministic merge ─────────────────────────────────────────────────

def _rate(direction, usd, routing="in_region", tier="standard", context="default",
          usagetype="ut"):
    from decimal import Decimal
    return ParsedRate(
        identity_kind="id", identity="vendor.m", display_name="M", provider="p",
        direction=direction, tier=tier, routing=routing, context=context,
        usd_per_1m=Decimal(str(usd)), effective_date="", usagetype=usagetype)


def test_identical_duplicate_merges_silently():
    grid, acc = {}, ParseAccounting()
    merge_rate(grid, _rate("input", 5.5), acc, "vendor.m")
    merge_rate(grid, _rate("input", 5.5, usagetype="dup"), acc, "vendor.m")
    assert grid["in_region"]["standard"]["default"]["input"] == 5.5
    assert acc.rate_conflicts == []  # identical -> silent


def test_conflict_keeps_max_and_records_signal():
    grid, acc = {}, ParseAccounting()
    merge_rate(grid, _rate("input", 5.0, usagetype="a"), acc, "vendor.m")
    merge_rate(grid, _rate("input", 5.5, usagetype="b"), acc, "vendor.m")
    # keep MAX (conservative for quota admission)
    assert grid["in_region"]["standard"]["default"]["input"] == 5.5
    assert len(acc.rate_conflicts) == 1
    c = acc.rate_conflicts[0]
    assert set(c) == {"model_id", "leaf", "kept", "dropped", "usage_type"}
    assert (c["kept"], c["dropped"]) == (5.5, 5.0)
    assert c["leaf"] == "in_region/standard/default/input"
    assert c["model_id"] == "vendor.m"


def test_conflict_max_is_order_independent():
    for first, second in ((5.0, 5.5), (5.5, 5.0)):
        grid, acc = {}, ParseAccounting()
        merge_rate(grid, _rate("input", first), acc, "vendor.m")
        merge_rate(grid, _rate("input", second), acc, "vendor.m")
        assert grid["in_region"]["standard"]["default"]["input"] == 5.5
        assert acc.rate_conflicts[0]["kept"] == 5.5
