"""Vision model prices: USD per 1M tokens from settings.vision_price_per_mtok,
matched by model-name prefix (longest wins).

Costs are computed from stored token counts when read, so correcting the
price table re-prices history; a model with no entry is reported as
unpriced instead of silently costing $0.
"""
from app.config import settings


def price_for(model: str) -> tuple[float, float] | None:
    prices = settings.vision_price_per_mtok or {}
    match = max((p for p in prices if model.startswith(p)), key=len, default=None)
    if match is None:
        return None
    in_price, out_price = (list(prices[match]) + [0.0, 0.0])[:2]
    return float(in_price), float(out_price)


def vision_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    price = price_for(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000
