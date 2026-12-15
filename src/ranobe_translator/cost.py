"""Прогноз стоимости перевода: по стартовым коэффициентам из config.toml или по замерам серии."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .config import Config
from .store import Store


@dataclass
class Estimate:
    words: int
    in_tokens: int
    out_tokens: int
    usd: float
    usd_batch: float
    source: str  # "config" или "measured (N кусков)"


def estimate(words: int, cfg: Config, model: str, store: Store | None = None) -> Estimate:
    e = cfg["estimate"]
    chunks = max(1, math.ceil(words / cfg["chunking"]["target_words"]))
    measured = store.measured_ratios() if store else None
    if measured and measured["chunks"] >= 3:
        tin = words * measured["in_per_word"]
        tout = words * measured["out_per_word"]
        src = f"measured ({measured['chunks']} кусков)"
    else:
        tin = words * e["input_tokens_per_word"] + chunks * e["overhead_tokens_per_chunk"]
        tout = words * e["output_tokens_per_word"]
        src = "config"
    p = cfg.price(model)
    usd = (tin * p["input"] + tout * p["output"]) / 1_000_000
    return Estimate(words=words, in_tokens=int(tin), out_tokens=int(tout), usd=usd,
                    usd_batch=usd * p.get("batch_discount", 1.0), source=src)
