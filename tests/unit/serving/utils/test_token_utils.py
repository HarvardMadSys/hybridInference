"""Tests for serving.utils.token_utils — cache token extraction."""

import math

import pytest

from serving.storage.utils import billable_output_tokens
from serving.utils.token_utils import (
    extract_cache_tokens,
    normalize_usage,
    optional_token_count,
    sanitize_usage,
    usage_count,
    with_completion_at_least,
)

# ---------------------------------------------------------------------------
# extract_cache_tokens
# ---------------------------------------------------------------------------


class TestExtractCacheTokens:
    """Tests for extract_cache_tokens()."""

    # --- guard clauses ---

    def test_none_input(self):
        assert extract_cache_tokens(None) == (None, None)

    def test_empty_dict(self):
        assert extract_cache_tokens({}) == (None, None)

    def test_non_dict_input(self):
        assert extract_cache_tokens("not a dict") == (None, None)  # type: ignore[arg-type]

    # --- cache read: direct fields ---

    def test_anthropic_cache_read(self):
        usage = {"cache_read_input_tokens": 50}
        assert extract_cache_tokens(usage) == (50, None)

    def test_direct_cache_read(self):
        usage = {"cache_read_tokens": 30}
        assert extract_cache_tokens(usage) == (30, None)

    def test_deepseek_cache_hit(self):
        usage = {"prompt_cache_hit_tokens": 100}
        assert extract_cache_tokens(usage) == (100, None)

    def test_sglang_cached_tokens(self):
        """SGLang returns cached_tokens as a direct field."""
        usage = {"cached_tokens": 913}
        assert extract_cache_tokens(usage) == (913, None)

    def test_zero_cache_read_is_recorded(self):
        """An explicit 0 means 'supported but no hit' — should not be None."""
        usage = {"cache_read_input_tokens": 0}
        assert extract_cache_tokens(usage) == (0, None)

    def test_anthropic_field_takes_priority(self):
        """When multiple read fields exist, first match wins."""
        usage = {"cache_read_input_tokens": 10, "cache_read_tokens": 20}
        assert extract_cache_tokens(usage) == (10, None)

    def test_sglang_field_priority_over_openai_nested(self):
        """SGLang cached_tokens should be found before nested prompt_tokens_details."""
        usage = {"cached_tokens": 913, "prompt_tokens_details": {"cached_tokens": 100}}
        assert extract_cache_tokens(usage) == (913, None)

    # --- cache read: nested (OpenAI / Azure) ---

    def test_openai_nested_cached_tokens(self):
        usage = {"prompt_tokens_details": {"cached_tokens": 80}}
        assert extract_cache_tokens(usage) == (80, None)

    def test_minimax_input_tokens_details_cached_tokens(self):
        usage = {"input_tokens_details": {"cached_tokens": 80}}
        assert extract_cache_tokens(usage) == (80, None)

    def test_minimax_input_token_details_cached_tokens(self):
        usage = {"input_token_details": {"cached_tokens": 80}}
        assert extract_cache_tokens(usage) == (80, None)

    def test_minimax_input_tokens_details_cache_read_tokens(self):
        usage = {"input_tokens_details": {"cache_read_tokens": 80}}
        assert extract_cache_tokens(usage) == (80, None)

    def test_minimax_input_tokens_details_cache_hit_tokens(self):
        usage = {"input_tokens_details": {"cache_hit_tokens": 80}}
        assert extract_cache_tokens(usage) == (80, None)

    def test_nested_cached_tokens_preferred_over_cache_read_tokens(self):
        usage = {
            "input_tokens_details": {
                "cached_tokens": 80,
                "cache_read_tokens": 60,
                "cache_hit_tokens": 40,
            }
        }
        assert extract_cache_tokens(usage) == (80, None)

    def test_nested_zero_cached_tokens(self):
        usage = {"prompt_tokens_details": {"cached_tokens": 0}}
        assert extract_cache_tokens(usage) == (0, None)

    def test_direct_field_preferred_over_nested(self):
        """Direct field should be found first, nested should not override."""
        usage = {
            "cache_read_input_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 80},
        }
        assert extract_cache_tokens(usage) == (50, None)

    def test_nested_fallback_when_no_direct(self):
        usage = {"prompt_tokens_details": {"cached_tokens": 42}}
        assert extract_cache_tokens(usage) == (42, None)

    def test_nested_non_dict_details_ignored(self):
        usage = {"prompt_tokens_details": "not a dict"}
        assert extract_cache_tokens(usage) == (None, None)

    # --- cache read: details present but null ---
    #
    # The null is ambiguous on the wire: sglang with --enable-cache-report sends
    # it for a prefix-cache miss, sglang without the flag and vLLM without
    # --enable-prompt-tokens-details send it on every request. Default is
    # "unknown"; only a route that declares it reports may read it as 0.

    def test_null_prompt_tokens_details_stays_unknown_by_default(self):
        """Unlicensed, a null details block must not become a measured 0.

        Reading it as 0 for an endpoint that never reports would replace an
        honest NULL in api_logs with a fabricated miss.
        """
        usage = {"prompt_tokens": 415, "prompt_tokens_details": None}
        assert extract_cache_tokens(usage) == (None, None)

    def test_null_input_tokens_details_stays_unknown_by_default(self):
        assert extract_cache_tokens({"input_tokens_details": None}) == (None, None)

    def test_null_input_token_details_stays_unknown_by_default(self):
        assert extract_cache_tokens({"input_token_details": None}) == (None, None)

    def test_null_prompt_tokens_details_is_a_reported_zero_when_licensed(self):
        """On a route that declares it reports, the null is a measured miss.

        Filing it as None there would make a measured miss indistinguishable
        from a provider that cannot report cache usage at all.
        """
        usage = {"prompt_tokens": 415, "prompt_tokens_details": None}
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (0, None)

    def test_null_input_tokens_details_is_a_reported_zero_when_licensed(self):
        usage = {"input_tokens_details": None}
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (0, None)

    def test_null_input_token_details_is_a_reported_zero_when_licensed(self):
        usage = {"input_token_details": None}
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (0, None)

    def test_null_details_does_not_mask_a_populated_sibling(self):
        """A null field must not short-circuit one that carries a real count."""
        usage = {"prompt_tokens_details": None, "input_tokens_details": {"cached_tokens": 64}}
        assert extract_cache_tokens(usage) == (64, None)
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (64, None)

    def test_direct_field_preferred_over_null_details(self):
        usage = {"cached_tokens": 128, "prompt_tokens_details": None}
        assert extract_cache_tokens(usage) == (128, None)
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (128, None)

    def test_no_cache_keys_at_all_stays_none(self):
        """No details key at all is unknown even on a licensed route."""
        usage = {"prompt_tokens": 415, "completion_tokens": 64, "total_tokens": 479}
        assert extract_cache_tokens(usage) == (None, None)
        assert extract_cache_tokens(usage, null_details_means_miss=True) == (None, None)

    def test_null_details_does_not_affect_cache_write(self):
        usage = {"prompt_tokens_details": None}
        assert extract_cache_tokens(usage)[1] is None
        assert extract_cache_tokens(usage, null_details_means_miss=True)[1] is None

    # --- cache write ---

    def test_anthropic_cache_write(self):
        usage = {"cache_creation_input_tokens": 25}
        assert extract_cache_tokens(usage) == (None, 25)

    def test_direct_cache_write(self):
        usage = {"cache_write_tokens": 15}
        assert extract_cache_tokens(usage) == (None, 15)

    def test_zero_cache_write_is_recorded(self):
        usage = {"cache_write_tokens": 0}
        assert extract_cache_tokens(usage) == (None, 0)

    # --- both read and write ---

    def test_both_read_and_write(self):
        usage = {"cache_read_input_tokens": 50, "cache_creation_input_tokens": 25}
        assert extract_cache_tokens(usage) == (50, 25)

    # --- invalid values ---

    def test_non_numeric_value_ignored(self):
        usage = {"cache_read_input_tokens": "not_a_number"}
        assert extract_cache_tokens(usage) == (None, None)

    def test_negative_value_ignored(self):
        usage = {"cache_read_input_tokens": -5}
        assert extract_cache_tokens(usage) == (None, None)


# ---------------------------------------------------------------------------
# normalize_usage — cache token integration
# ---------------------------------------------------------------------------


class TestNormalizeUsageCacheTokens:
    """Tests that normalize_usage() flattens cache tokens to top level."""

    def test_none_returns_none(self):
        assert normalize_usage(None) is None

    def test_empty_dict_returns_none(self):
        assert normalize_usage({}) is None

    def test_anthropic_format(self):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 10,
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 30
        assert result["cache_write_tokens"] == 10

    def test_openai_nested_format(self):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 80},
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 80

    def test_deepseek_format(self):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "prompt_cache_hit_tokens": 60,
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 60

    def test_sglang_format(self):
        """SGLang returns cached_tokens as a direct field."""
        usage = {
            "prompt_tokens": 914,
            "completion_tokens": 1,
            "cached_tokens": 913,
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 913

    def test_no_cache_fields_leaves_them_absent(self):
        usage = {"prompt_tokens": 100, "completion_tokens": 50}
        result = normalize_usage(usage)
        assert "cache_read_tokens" not in result
        assert "cache_write_tokens" not in result

    def test_does_not_modify_original(self):
        usage = {"prompt_tokens": 100, "cache_read_input_tokens": 30}
        normalize_usage(usage)
        assert "cache_read_tokens" not in usage  # original unchanged

    def test_reasoning_and_cache_both_extracted(self):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "reasoning_tokens": 20,
            "cache_read_input_tokens": 30,
        }
        result = normalize_usage(usage)
        assert result["reasoning_tokens"] == 20
        assert result["cache_read_tokens"] == 30

    def test_sglang_prefix_cache_hit_flattens_to_count(self):
        """Verbatim sglang usage for a warm prompt (h200a :8003, 2026-08-28)."""
        usage = {
            "prompt_tokens": 4817,
            "total_tokens": 4818,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 4608},
            "reasoning_tokens": 0,
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 4608

    def test_null_details_stays_absent_without_route_context(self):
        """normalize_usage has no route context, so a null block stays unknown.

        Verbatim sglang usage for a cold prompt (h200a :8003, 2026-08-28). Its
        miss is recorded as 0 by the adapter, which does hold the route's
        ``null_cache_details_means_miss``; this helper -- used on the gateway's
        own already-normalized chunks and on the storage path -- must not guess.
        """
        usage = {
            "prompt_tokens": 4817,
            "total_tokens": 4818,
            "completion_tokens": 1,
            "prompt_tokens_details": None,
            "reasoning_tokens": 0,
        }
        result = normalize_usage(usage)
        assert "cache_read_tokens" not in result

    def test_adapter_reported_zero_survives_the_storage_path(self):
        """A 0 already resolved by the adapter must stay 0, not fall back to NULL."""
        usage = {
            "prompt_tokens": 4817,
            "total_tokens": 4818,
            "completion_tokens": 1,
            "cache_read_tokens": 0,
            "cached_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 0},
        }
        result = normalize_usage(usage)
        assert result["cache_read_tokens"] == 0

    def test_invalid_direct_cache_counts_are_removed(self):
        """Invalid canonical counts must not reach cost or persistence."""
        usage = {
            "prompt_tokens": 1000,
            "cache_read_tokens": -100,
            "cache_write_tokens": 1.5,
        }

        result = normalize_usage(usage)

        assert "cache_read_tokens" not in result
        assert "cache_write_tokens" not in result
        assert usage["cache_read_tokens"] == -100  # the raw response is untouched

    def test_provider_without_cache_reporting_stays_absent(self):
        """A provider that sends no cache key at all is unknown, not a miss."""
        usage = {"prompt_tokens": 415, "completion_tokens": 64, "total_tokens": 479}
        result = normalize_usage(usage)
        assert "cache_read_tokens" not in result

    def test_invalid_alias_cache_counts_are_removed_before_sanitizing(self):
        """An invalid alias count stays unknown: sanitize must not measure it as 0.

        sanitize_usage coerces an unreadable count to a readable 0 for billing;
        run before that coercion, the removal keeps a negative alias (Anthropic
        style here) flowing to api_logs as NULL -- unknown -- instead of a
        fabricated measured miss.
        """
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 64,
            "cache_read_input_tokens": -100,
            "cache_creation_input_tokens": "lots",
        }

        result = normalize_usage(usage)

        assert "cache_read_tokens" not in result
        assert "cache_write_tokens" not in result
        assert result["prompt_tokens"] == 1000
        assert usage["cache_read_input_tokens"] == -100  # the raw response is untouched

    def test_valid_alias_cache_counts_survive_sanitizing(self):
        """A valid alias count is still extracted after the pre-sanitize filter."""
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 64,
            "cached_tokens": 256,
            "cache_creation_input_tokens": 0,
        }

        result = normalize_usage(usage)

        assert result["cache_read_tokens"] == 256
        assert result["cache_write_tokens"] == 0


# ---------------------------------------------------------------------------
# usage_count / sanitize_usage: an unreadable count is billed as 0, not raised
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "count"),
    [
        (12, 12),
        (0, 0),
        (12.0, 12),
        ("12", 12),
        (" 12.0 ", 12),
        (None, 0),
        ("lots", 0),
        ("", 0),
        (-1, 0),
        ("-3", 0),
        (math.nan, 0),
        (math.inf, 0),
        ("inf", 0),
        (True, 0),
        ([3], 0),
        ({"n": 3}, 0),
    ],
)
def test_usage_count_reads_only_non_negative_numbers(value, count):
    assert usage_count(value) == count


def test_usage_count_logs_what_it_could_not_read(caplog):
    with caplog.at_level("WARNING", logger="serving.utils.token_utils"):
        usage_count("lots", field="prompt_tokens")
        usage_count(None, field="completion_tokens")  # not reported: silent

    assert caplog.messages == ["Unreadable upstream prompt_tokens 'lots'; billed as 0"]


def test_sanitize_usage_fixes_counts_unreports_a_bad_total_and_drops_odd_details():
    raw = {
        "prompt_tokens": "lots",
        "completion_tokens": 3,
        "total_tokens": "?",
        "prompt_tokens_details": "n/a",
        "completion_tokens_details": {"reasoning_tokens": 1},
        "cache_read_input_tokens": -4,
        "model_specific": "kept",
    }

    clean = sanitize_usage(raw)

    assert clean == {
        "prompt_tokens": 0,
        "completion_tokens": 3,
        # Not derived: billing reads a reported total as evidence about reasoning.
        "total_tokens": None,
        "completion_tokens_details": {"reasoning_tokens": 1},
        "cache_read_input_tokens": 0,
        "model_specific": "kept",
    }
    assert raw["prompt_tokens"] == "lots"  # a copy, not in place


def test_sanitize_usage_keeps_not_reported_as_none_unless_completing():
    """Billing distinguishes "not reported" (None); a response body cannot."""
    usage = {"prompt_tokens": 5, "completion_tokens": None}

    assert sanitize_usage(usage) == usage
    assert sanitize_usage(usage, complete=True) == {
        "prompt_tokens": 5,
        "completion_tokens": 0,
        "total_tokens": 5,
    }


def test_normalize_usage_hands_billing_readable_counts():
    normalized = normalize_usage({"prompt_tokens": "lots", "completion_tokens": "7"})

    assert normalized is not None
    assert (normalized["prompt_tokens"], normalized["completion_tokens"]) == (0, 7)


class TestExplicitCacheReportedFlag:
    """A producer's explicit state flag outranks field presence.

    The Responses surface emits ``cache_read_reported: false`` when the
    provider reported no cache measurement, while still serializing
    ``input_tokens_details.cached_tokens: 0`` because the public schema
    requires a number there. Reading that nested 0 as a measurement would
    score a miss that was never made, poisoning RouteWise locality learning
    and the api_logs cache columns.
    """

    def test_unknown_flag_suppresses_a_nested_zero(self):
        usage = {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 0},
            "cache_read_reported": False,
        }
        read, _write = extract_cache_tokens(usage)
        assert read is None
        normalized = normalize_usage(usage)
        assert normalized is not None
        # The count is absent, not zero: a consumer reading cache_read_tokens
        # must not see a measured miss.
        assert "cache_read_tokens" not in normalized
        assert normalized.get("cache_read_reported") is False

    def test_measured_miss_with_flag_is_a_zero_count(self):
        usage = {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 0},
            "cache_read_reported": True,
        }
        read, _write = extract_cache_tokens(usage)
        assert read == 0
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert normalized.get("cache_read_tokens") == 0

    def test_measured_hit_with_flag_is_positive(self):
        usage = {
            "input_tokens": 100,
            "input_tokens_details": {"cached_tokens": 79},
            "cache_read_reported": True,
        }
        read, _write = extract_cache_tokens(usage)
        assert read == 79

    def test_absent_flag_keeps_the_legacy_field_inference(self):
        """No flag: the shared extractor still reads the provider's own
        shapes, so a provider that reports a nested 0 is a measured miss."""
        read, _write = extract_cache_tokens(
            {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}}
        )
        assert read == 0

    def test_flag_false_does_not_suppress_cache_write_accounting(self):
        usage = {
            "input_tokens": 100,
            "cache_read_reported": False,
            "cache_write_tokens": 12,
        }
        read, write = extract_cache_tokens(usage)
        assert read is None
        assert write == 12

    @pytest.mark.parametrize("bad_write", [True, float("inf"), -1, "not-a-count"])
    def test_flag_false_rejects_unreadable_cache_write_counts(self, bad_write):
        """A boolean/infinite/negative write count is not a measurement."""
        usage = {
            "input_tokens": 100,
            "cache_read_reported": False,
            "cache_write_tokens": bad_write,
        }
        read, write = extract_cache_tokens(usage)
        assert read is None
        assert write is None


class TestUnknownFlagDropsALeftoverFlatCounter:
    """A flat counter copied in from the source must not survive UNKNOWN.

    ``normalize_usage`` copies the original usage dict, so a flat
    ``cache_read_tokens: 0`` that the producer serialized alongside
    ``cache_read_reported: false`` would otherwise be published as a
    measured miss — the schema placeholder read as a real measurement.
    """

    def test_flat_zero_does_not_survive_an_unknown_flag(self):
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 5,
            "total_tokens": 105,
            "cache_read_tokens": 0,
            "cache_read_reported": False,
        }
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert "cache_read_tokens" not in normalized
        assert normalized.get("cache_read_reported") is False

    def test_nested_zero_does_not_survive_an_unknown_flag(self):
        usage = {
            "prompt_tokens": 100,
            "input_tokens_details": {"cached_tokens": 0},
            "cache_read_reported": False,
        }
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert "cache_read_tokens" not in normalized

    def test_a_measured_miss_keeps_its_zero(self):
        """The fix must not erase a real measurement."""
        usage = {
            "prompt_tokens": 100,
            "cache_read_tokens": 0,
            "cache_read_reported": True,
        }
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert normalized.get("cache_read_tokens") == 0
        assert normalized.get("cache_read_reported") is True

    def test_without_the_flag_a_flat_zero_is_still_a_measured_miss(self):
        usage = {"prompt_tokens": 100, "cache_read_tokens": 0}
        normalized = normalize_usage(usage)
        assert normalized is not None
        assert normalized.get("cache_read_tokens") == 0


# ---------------------------------------------------------------------------
# optional_token_count
# ---------------------------------------------------------------------------


class TestOptionalTokenCount:
    """The None-vs-zero contract for a reported token count.

    A provider that omits a cache field is not reporting a measured zero, and
    the two must survive to different places: None becomes a NULL api_logs
    column and an "unknown" cache state, 0 is a measured miss. This helper is
    the single coercion the cost and log call sites share.
    """

    def test_none_stays_none(self):
        assert optional_token_count(None) is None

    def test_reported_zero_stays_zero(self):
        # A real measurement: the provider said "0 cached".
        assert optional_token_count(0) == 0

    def test_positive_int_passes_through(self):
        assert optional_token_count(25344) == 25344

    def test_numeric_string_coerces(self):
        assert optional_token_count("4096") == 4096

    def test_non_numeric_is_unknown(self):
        assert optional_token_count("not-a-number") is None

    def test_negative_is_unknown(self):
        # A negative count is nonsense; treat it as unreported, not as 0.
        assert optional_token_count(-5) is None

    def test_fractional_is_unknown(self):
        # A fractional token count is not a real measurement -- reject it
        # rather than silently truncating to a plausible-looking int.
        assert optional_token_count(12.9) is None
        assert optional_token_count(0.5) is None

    def test_whole_float_is_accepted(self):
        # 12.0 is exactly 12; no information is lost.
        assert optional_token_count(12.0) == 12

    def test_positive_infinity_is_unknown(self):
        # int(float("inf")) raises OverflowError; must be caught as unknown.
        assert optional_token_count(float("inf")) is None

    def test_nan_is_unknown(self):
        assert optional_token_count(float("nan")) is None

    def test_bool_is_unknown(self):
        # bool is an int subclass; True/False are not token counts.
        assert optional_token_count(True) is None
        assert optional_token_count(False) is None


# ---------------------------------------------------------------------------
# with_completion_at_least
# ---------------------------------------------------------------------------


class TestWithCompletionAtLeast:
    """Usage reported midway through a cut-off stream, billed at least the output relayed."""

    def test_a_missing_answer_count_is_raised_with_its_total(self):
        reported = {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900}

        usage, raised = with_completion_at_least(reported, 801)

        assert raised is True
        assert usage == {"prompt_tokens": 900, "completion_tokens": 801, "total_tokens": 1701}
        assert reported["completion_tokens"] == 0  # not changed in place

    def test_reasoning_reported_apart_stays_apart(self):
        """Gemini's thoughts are not in its completion: the raised total still says so."""
        reported = {
            "prompt_tokens": 900,
            "completion_tokens": 0,
            "reasoning_tokens": 25_000,
            "total_tokens": 25_900,
        }

        usage, raised = with_completion_at_least(reported, 801)

        assert raised is True
        assert usage["total_tokens"] == 26_701
        billed = billable_output_tokens(
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            reasoning_tokens=usage["reasoning_tokens"],
            total_tokens=usage["total_tokens"],
        )
        assert billed == 25_801

    def test_reasoning_inside_the_completion_is_not_billed_twice(self):
        """A total that says the completion includes reasoning keeps saying it."""
        reported = {
            "prompt_tokens": 900,
            "completion_tokens": 10,
            "reasoning_tokens": 8,
            "total_tokens": 910,
        }

        usage, raised = with_completion_at_least(reported, 50)

        assert raised is True
        billed = billable_output_tokens(
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            reasoning_tokens=usage["reasoning_tokens"],
            total_tokens=usage["total_tokens"],
        )
        assert billed == 50

    @pytest.mark.parametrize(
        "reported",
        [
            {"prompt_tokens": 900, "completion_tokens": 0},
            {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": None},
            {"prompt_tokens": 900},
        ],
        ids=["no-total", "null-total", "no-completion"],
    )
    def test_a_missing_total_stays_missing(self, reported):
        usage, raised = with_completion_at_least(reported, 801)

        assert raised is True
        assert usage["completion_tokens"] == 801
        assert usage.get("total_tokens") is None

    @pytest.mark.parametrize("relayed", [0, 6, 9])
    def test_a_count_at_or_ahead_of_the_relayed_output_is_kept(self, relayed):
        reported = {"prompt_tokens": 900, "completion_tokens": 9, "total_tokens": 909}

        usage, raised = with_completion_at_least(reported, relayed)

        assert raised is False
        assert usage is reported
