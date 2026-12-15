"""Языковые пакеты исходного языка: тексты промптов, стиль по умолчанию, размеры кусков, прогноз.

Английский — встроенные тексты (ими переведены первые серии; менять их — менять уже принятый перевод).
Другие языки — файлы в rules/<код>/, правятся без пересборки:
  translate.md      системный промпт перевода ({style} — правила стиля серии, {transcription} — транскрипция)
  glossary.md       промпт сборки глоссария ({transcription})
  addressing.md     промпт черновика реестра обращений ты/вы
  style.md          стиль по умолчанию для новой серии (копируется в data/series/<серия>/style.md)
  transcription-<система>.md — правила транскрипции; система выбирается в config.toml
Настройки языка — в config.toml, раздел [languages.<код>]."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .addressing import DRAFT_RULES
from .config import Config
from .glossary import GLOSSARY_RULES
from .translate import DEFAULT_STYLE, RULES


@dataclass
class LangPack:
    code: str
    translate_rules: str   # шаблон: {style}
    glossary_rules: str
    addressing_rules: str
    default_style: str
    glossary_label: str    # подпись глоссария в промпте перевода
    task_line: str = "Переведи {n} абзацев:"  # строка задания перед абзацами ({n} — их число)


def lang_settings(cfg: Config, code: str) -> dict:
    s = cfg["languages"].get(code)
    return s if isinstance(s, dict) else {}


def load_lang(cfg: Config, code: str) -> LangPack:
    if code == "en":
        return LangPack("en", RULES, GLOSSARY_RULES, DRAFT_RULES, DEFAULT_STYLE, "английский → русский")
    s = lang_settings(cfg, code)
    if "rules_dir" not in s:
        raise ValueError(f"Для языка {code} нет правил: добавьте [languages.{code}] rules_dir в config.toml")
    d = cfg.root / s["rules_dir"]
    trans = (d / f"transcription-{s.get('transcription', 'default')}.md").read_text(encoding="utf-8").strip()

    def read(name: str) -> str:
        return (d / name).read_text(encoding="utf-8").strip().replace("{transcription}", trans)

    return LangPack(code=code, translate_rules=read("translate.md"), glossary_rules=read("glossary.md"),
                    addressing_rules=read("addressing.md"), default_style=read("style.md"),
                    glossary_label=s.get("glossary_label", "оригинал → русский"),
                    task_line=s.get("task_line", "Переведи на русский язык {n} абзацев:"))


def chunking_for(cfg: Config, code: str) -> dict:
    """Размеры кусков: общие [chunking] + переопределения языка (для японского счёт в знаках)."""
    return {**cfg["chunking"], **lang_settings(cfg, code).get("chunking", {})}


def estimate_for(cfg: Config, code: str) -> dict:
    """Коэффициенты прогноза: общие [estimate] + переопределения языка (на знак для японского)."""
    return {**cfg["estimate"], **lang_settings(cfg, code).get("estimate", {})}


def translate_thinking(cfg: Config, code: str, series_dir: Path | None = None) -> str:
    """Обдумывание модели при переводе: translate_thinking из series.toml серии, иначе из
    [languages.<код>], иначе из [models]. "default" — включено, "off" — выключено."""
    if series_dir is not None and (series_dir / "series.toml").exists():
        with open(series_dir / "series.toml", "rb") as f:
            v = tomllib.load(f).get("translate_thinking")
        if v:
            return v
    return lang_settings(cfg, code).get("translate_thinking") or cfg["models"].get("translate_thinking", "default")


def unit_name(cfg: Config, code: str) -> str:
    """Единица объёма текста: «слов» или «знаков»."""
    return lang_settings(cfg, code).get("unit", "слов")
