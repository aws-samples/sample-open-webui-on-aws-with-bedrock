# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Labels of the finance export, scripts/fetch-bedrock-pricing.py.

The script has a classifier of its own, apart from pricing/offers.py. It once
exported the `ultrafast` rates as a second "standard" rate and the
`cached_input` rate as a second input rate. The default "standard" is for a
token usage type that names no tier; one whose tier word the script does not
know must say so.
"""

import importlib.util
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "fetch-bedrock-pricing.py"


def _load():
    spec = importlib.util.spec_from_file_location("fetch_bedrock_pricing", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export = _load()


def _offer(usagetype: str, unit: str = "1M tokens", price: str = "1.25") -> dict:
    return {
        "version": "test",
        "publicationDate": "2026-12-10T00:00:00Z",
        "products": {
            "SKU1": {
                "attributes": {
                    "usagetype": usagetype,
                    "servicename": "GPT-6 Astra (Amazon Bedrock Edition)",
                    "regionCode": "us-east-1",
                }
            }
        },
        "terms": {
            "OnDemand": {
                "SKU1": {
                    "SKU1.T": {
                        "effectiveDate": "2026-12-01T00:00:00Z",
                        "priceDimensions": {
                            "SKU1.T.R": {"unit": unit, "pricePerUnit": {"USD": price}}
                        },
                    }
                }
            }
        },
    }


def _row(usagetype: str, service_code: str = "AmazonBedrockFoundationModels", **kw) -> dict:
    rows = export.build_rows(service_code, _offer(usagetype, **kw))
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize(
    "usagetype, direction",
    [
        ("USE1-MP:USE1_input_tokens_ultrafast-Units", "input"),
        ("USE1-MP:USE1_output_tokens_long_ctx_global_ultrafast-Units", "output"),
        ("USE1-MP:USE1_cache_read_tokens_ultrafast-Units", "cache_read"),
        ("CAN1-MP:CAN1_cache_write_tokens_30m_long_ctx_global_ultrafast-Units", "cache_write_30m"),
    ],
)
def test_ultrafast_is_a_tier_of_its_own(usagetype, direction):
    row = _row(usagetype)
    assert row["inference_tier"] == "ultrafast"
    assert row["token_direction"] == direction


@pytest.mark.parametrize(
    "usagetype, tier, context",
    [
        ("USE1-MP:USE1_cached_input_tokens_standard-Units", "standard", ""),
        ("CAN2-MP:CAN2_cached_input_tokens_long_ctx_standard-Units", "standard", "long"),
        ("USE1-MP:USE1_cached_input_tokens_global_ultrafast-Units", "ultrafast", ""),
    ],
)
def test_cached_input_is_the_cache_read_rate(usagetype, tier, context):
    row = _row(usagetype)
    assert row["token_direction"] == "cache_read"
    assert row["inference_tier"] == tier
    assert row["context_mode"] == context


@pytest.mark.parametrize(
    "usagetype, word",
    [
        ("USE1-MP:USE1_input_tokens_turbo-Units", "turbo"),
        ("USE1-MP:USE1_output_tokens_long_ctx_global_turbo-Units", "turbo"),
        ("USE1-MP:USE1_cache_write_tokens_1h_hyperfast-Units", "hyperfast"),
        # a tier word is not always the last one (Nova: ...-flex-cross-region-global)
        ("USE1-Nova9-input-tokens-turbo-cross-region-global", "turbo"),
        ("USE1-openai.gpt-9-mantle-output-tokens-economy", "economy"),
        # the camel shape: the marker is the end of a longer word
        ("USE1-MP:USE1_OutputTokenCount_Global_Turbo-Units", "turbo"),
        ("USE1-Nova9-input-image-token-count-turbo", "turbo"),
    ],
)
def test_a_tier_word_the_script_does_not_know_is_not_standard(usagetype, word):
    service = "AmazonBedrockFoundationModels" if "MP:" in usagetype else "AmazonBedrock"
    unit = "1M tokens" if "MP:" in usagetype else "1K tokens"
    row = _row(usagetype, service, unit=unit)
    assert row["inference_tier"] == f"unrecognized:{word}"
    assert row["dimension_class"] == "token"


@pytest.mark.parametrize(
    "service, usagetype, unit",
    [
        # the legacy and Nova shapes of the script's docstring: no tier word at all
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_InputTokenCount-Units", "1M tokens"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_OutputTokenCount_Global-Units", "1M tokens"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_CacheWrite1hInputTokenCount-Units", "1M tokens"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_CustomizationTokenCount-Units", "1M tokens"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_output_tokens_geo-Units", "1M tokens"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_cache_write_tokens_1h_long_ctx-Units", "1M tokens"),
        ("AmazonBedrock", "USE1-TitanEmbeddingsG1-Text-input-tokens", "1K tokens"),
        ("AmazonBedrock", "USE1-Nova2.0Omni-input-image-token-count", "1K tokens"),
        ("AmazonBedrock", "USE1-Nova2.0Pro-text-output-tokens-cross-region-global", "1K tokens"),
        ("AmazonBedrock", "USE1-Nova2.0Lite-cache-read-input-token-count-custom-model", "1K tokens"),
        ("AmazonBedrock", "USE1-TitanTextG1-Express-Customization-Training", "1K tokens"),
        ("AmazonBedrock", "USE1-APO-v1-optimizePrompt", "1K tokens"),
        (
            "AmazonBedrockService",
            "USE1-Claude4Sonnet-cache-read-input-token-count-long-context-cross-region-global",
            "1K tokens",
        ),
    ],
)
def test_a_usage_type_that_names_no_tier_is_standard(service, usagetype, unit):
    assert _row(usagetype, service, unit=unit)["inference_tier"] == "standard"


@pytest.mark.parametrize(
    "usagetype, tier",
    [
        ("USE1-MP:USE1_cache_read_tokens_standard-Units", "standard"),
        ("USE1-MP:USE1_InputTokenCount_Batch-Units", "batch"),
        ("USE1-MP:USE1_CacheWriteInputTokenCount_LatencyOptimized-Units", "latency_optimized"),
        ("USE1-MP:USE1_output_tokens_global_priority-Units", "priority"),
        ("USE1-MP:USE1_output_tokens_geo_flex-Units", "flex"),
    ],
)
def test_known_tiers_keep_their_labels(usagetype, tier):
    assert _row(usagetype)["inference_tier"] == tier


def test_a_throughput_commitment_gets_no_tier_label():
    # "tokens-per-minute" follows the token marker but the row is no token
    # rate: the unrecognized label is for on-demand token rows only.
    row = _row(
        "APS6-Claude4.5Sonnet-reserved-1-month-output-tokens-per-minute-cross-region-geo",
        "AmazonBedrockService",
        unit="1K TPM Hour",
    )
    assert row["dimension_class"] == "throughput_commitment"
    assert row["inference_tier"] == ""


@pytest.mark.parametrize(
    "service, usagetype, unit, context",
    [
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_input_tokens_long_ctx_standard-Units", "1M tokens", "long"),
        ("AmazonBedrockFoundationModels", "USE1-MP:USE1_input_tokens_standard-Units", "1M tokens", ""),
        ("AmazonBedrock", "UGW1-openai.gpt-5.6-luna-mantle-input-tokens-long-ctx-standard", "1K tokens", "long"),
        ("AmazonBedrockService", "APN1-Claude4Sonnet-input-tokens-long-context-cross-region-global", "1K tokens", "long"),
    ],
)
def test_long_context_is_labelled_in_every_shape(service, usagetype, unit, context):
    assert _row(usagetype, service, unit=unit)["context_mode"] == context


def test_a_token_row_under_a_commitment_gets_no_tier_label():
    # A commitment is no on-demand tier: neither "standard" nor "unrecognized:".
    for usagetype in (
        "USE1-MP:USE1_Reserved_1Month_input_tokens-Units",
        "USE1-MP:USE1_Reserved_1Month_input_tokens_turbo-Units",
    ):
        row = _row(usagetype)
        assert row["dimension_class"] == "token"
        assert row["commitment"] == "1_month"
        assert row["inference_tier"] == ""
