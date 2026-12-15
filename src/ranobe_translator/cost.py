"""Прогноз стоимости перевода: по коэффициентам из config.toml или по замерам серии.

Обычный режим и Batch API замеряются отдельно: в батче модель тратит на обдумывание заметно
больше выходных токенов (замер Death March: 7,0 против 4,2 токена на слово)."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .lang import estimate_for, translate_thinking
from .store import Store

# Сборка глоссария и реестра, если замеров ещё нет: токенов на слово тома (замер пилота DM т.1).
GLOSSARY_DEFAULT = {"in_per_word": 0.39, "out_per_word": 0.24}
MIN_CHUNKS = 3


@dataclass
class Estimate:
    words: int
    in_tokens: int
    cache_read_tokens: int
    out_tokens: int
    usd: float
    usd_batch: float
    source: str  # "config" или "measured (…)"


def _ratios(store: Store | None, batch: bool | None, cfg: Config,
            lang: str = "en", thinking: str = "default") -> tuple[tuple[float, float, float], str]:
    m = store.measured_ratios(batch, thinking) if store else None
    if m and m["chunks"] >= MIN_CHUNKS:
        return (m["in_per_word"], m["cache_read_per_word"], m["out_per_word"]), f"{m['chunks']} кусков"
    e = estimate_for(cfg, lang)
    return (e["input_tokens_per_word"], e["cache_read_tokens_per_word"], e["output_tokens_per_word"]), "config"


def _usd(words: int, r: tuple[float, float, float], g: dict, p: dict) -> tuple[float, float, float, float]:
    tin, tcr, tout = words * r[0] + words * g["in_per_word"], words * r[1], words * r[2] + words * g["out_per_word"]
    return (tin * p["input"] + tcr * p.get("cache_read", p["input"]) + tout * p["output"]) / 1_000_000, tin, tcr, tout


def estimate(words: int, cfg: Config, model: str, store: Store | None = None,
             with_glossary: bool = True, lang: str = "en", thinking: str | None = None) -> Estimate:
    """words — объём в единицах языка: слова (английский) или знаки (японский);
    thinking — режим обдумывания серии (по умолчанию — по языку из config.toml)."""
    thinking = thinking or translate_thinking(cfg, lang)
    p = cfg.price(model)
    g = ((store.glossary_usage() if store else None) or GLOSSARY_DEFAULT) if with_glossary else \
        {"in_per_word": 0.0, "out_per_word": 0.0}
    r_sync, src_sync = _ratios(store, False, cfg, lang, thinking)
    r_batch, src_batch = _ratios(store, True, cfg, lang, thinking)
    if src_batch == "config":  # батч ещё не замерен — берём обычный режим
        r_batch, src_batch = r_sync, src_sync
    usd, tin, tcr, tout = _usd(words, r_sync, g, p)
    usd_b, *_ = _usd(words, r_batch, g, p)
    src = "config" if src_sync == src_batch == "config" else f"measured (обычный: {src_sync}, batch: {src_batch})"
    return Estimate(words=words, in_tokens=int(tin), cache_read_tokens=int(tcr), out_tokens=int(tout),
                    usd=usd, usd_batch=usd_b * p.get("batch_discount", 1.0), source=src)


def spent_usd(rows: list[tuple[str, int, int, int, int]], cfg: Config) -> float:
    """Цена фактического расхода (строки Store.spent_since); модель без цены в config — не считается."""
    total = 0.0
    for model, batch, tin, tout, tcr in rows:
        try:
            p = cfg.price(model)
        except KeyError:
            continue
        usd = ((tin or 0) * p["input"] + (tcr or 0) * p.get("cache_read", p["input"]) + (tout or 0) * p["output"]) / 1e6
        total += usd * (p.get("batch_discount", 1.0) if batch else 1.0)
    return total
