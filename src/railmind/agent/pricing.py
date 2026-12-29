"""Estimated cost from verified list prices. Unknown model -> cost UNKNOWN (never guessed)."""
from __future__ import annotations

SOURCE = "https://console.groq.com/docs/models"
RETRIEVED = "2026-12-28"

# USD per 1M tokens, read from SOURCE on RETRIEVED. Llama models are listed as "Contact Sales" -> absent.
PRICES = {
    "openai/gpt-oss-120b": (0.33, 0.71),
    "openai/gpt-oss-20b": (0.17, 0.36),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> dict:
    if model not in PRICES:
        return {"usd": None, "status": "UNKNOWN", "reason": f"no verified price for {model}"}
    pin, pout = PRICES[model]
    usd = (input_tokens * pin + output_tokens * pout) / 1_000_000
    return {"usd": round(usd, 6), "status": "ESTIMATED", "source": SOURCE, "retrieved": RETRIEVED,
            "note": "list price; caching/discounts ignored"}
