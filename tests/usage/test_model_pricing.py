import pytest

from apowerb.helpers.model_pricing import estimate_cost_eur

SONNET = "anthropic/claude-sonnet-5-5"


def test_cache_writes_replace_standard_input_without_double_counting():
    cost = estimate_cost_eur(
        SONNET, input_tokens=10000, cached_tokens=3000, cache_write_tokens=2000
    )
    assert cost == round((5000 * 2 + 3000 * 0.1 + 2000 * 2.5) * 0.8742 / 1e6, 6)


@pytest.mark.parametrize("model", ["opus-5-5", "sonnet-5-5", "haiku-5-5", "fable-5-1"])
def test_five_minute_write_rate(model):
    name = f"anthropic/claude-{model}"
    assert estimate_cost_eur(name, 100000, cache_write_tokens=100000) == round(
        estimate_cost_eur(name, 100000) * 1.25, 6
    )


def test_haiku_tier_counts_all_prompt_tokens():
    model = "anthropic/claude-haiku-5-5"
    for size, rate in [(100000, 0.125), (100001, 0.625)]:
        assert estimate_cost_eur(model, size, cache_write_tokens=size) == round(
            size * rate * 0.8742 / 1e6, 6
        )


def test_missing_write_rate_preserves_input_price():
    model = "gemini/gemini-2.5-flash"
    cost = estimate_cost_eur(model, 10000, 1000, 500, 2000)
    assert cost == round((8000 * 0.2623 + 1500 * 2.1855 + 2000 * 0.0262) / 1e6, 6)
    assert estimate_cost_eur(model, 10000, 1000, 500, 2000, 4000) == cost
    assert estimate_cost_eur("openai/gpt-4o", 10000, cache_write_tokens=4000) is None
