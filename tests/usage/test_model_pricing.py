from apowerb.helpers.model_pricing import estimate_cost_eur, load_pricing


def test_claude_cache_writes_cost_125_percent_of_input_rate():
    model = "anthropic/claude-sonnet-5-5"
    rates = load_pricing()[model]

    assert round(rates["cache_write_input"] / rates["input"], 6) == 1.25

    result = estimate_cost_eur(
        model=model,
        input_tokens=1_000_000,
        cached_tokens=100_000,
        cache_write_tokens=200_000,
        output_tokens=50_000,
    )

    expected = round(
        (
            700_000 * rates["input"]
            + 100_000 * rates["cached_input"]
            + 200_000 * rates["cache_write_input"]
            + 50_000 * rates["output"]
        )
        / 1_000_000,
        6,
    )

    assert result == expected


def test_gemini_cost_is_unchanged_without_cache_writes():
    result = estimate_cost_eur(
        model="gemini/gemini-2.5-flash",
        input_tokens=100_000,
        cached_tokens=20_000,
        output_tokens=10_000,
        thoughts_tokens=5_000,
    )

    assert result == 0.05429


def test_openai_model_without_pricing_remains_unpriced():
    model = "openai/gpt-4o"

    assert model not in load_pricing()
    assert estimate_cost_eur(model=model, input_tokens=10_000) is None