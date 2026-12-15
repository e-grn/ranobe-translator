"""Прогноз стоимости перевода: по коэффициентам из config.toml или по замерам серии."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .store import Store

# Сборка глоссария, если замеров ещё нет: токенов на слово тома (замер пилота DM т.1).
GLOSSARY_DEFAULT = {"in_per_word": 0.39, "out_per_word": 0.24}


@dataclass
class Estimate:
    words: int
    in_tokens: int
    cache_read_tokens: int
    out_tokens: int
    usd: float
    usd_batch: float
    source: str  # "config" или "measured (N кусков)"


def estimate(words: int, cfg: Config, model: str, store: Store | None = None,
             with_glossary: bool = True) -> Estimate:
    e = cfg["estimate"]
    measured = store.measured_ratios() if store else None
    if measured and measured["chunks"] >= 3:
        r_in, r_cr, r_out = measured["in_per_word"], measured["cache_read_per_word"], measured["out_per_word"]
        src = f"measured ({measured['chunks']} кусков)"
    else:
        r_in, r_cr, r_out = e["input_tokens_per_word"], e["cache_read_tokens_per_word"], e["output_tokens_per_word"]
        src = "config"
    tin, tcr, tout = words * r_in, words * r_cr, words * r_out
    if with_glossary:
        g = (store.glossary_usage() if store else None) or GLOSSARY_DEFAULT
        tin += words * g["in_per_word"]
        tout += words * g["out_per_word"]
    p = cfg.price(model)
    usd = (tin * p["input"] + tcr * p.get("cache_read", p["input"]) + tout * p["output"]) / 1_000_000
    return Estimate(words=words, in_tokens=int(tin), cache_read_tokens=int(tcr), out_tokens=int(tout),
                    usd=usd, usd_batch=usd * p.get("batch_discount", 1.0), source=src)
