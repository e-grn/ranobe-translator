"""Загрузка config.toml и .env. Всё настраиваемое живёт в config.toml в корне репо."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Config:
    raw: dict
    root: Path

    def __getitem__(self, key: str):
        return self.raw[key]

    @property
    def data_dir(self) -> Path:
        return (self.root / self.raw["paths"]["data_dir"]).resolve()

    def price(self, model: str) -> dict:
        p = self.raw.get("pricing", {}).get(model)
        if p is None:
            raise KeyError(f"Нет цены для модели {model} в config.toml [pricing]")
        return p


def load_config(root: Path | None = None) -> Config:
    root = root or REPO_ROOT
    load_dotenv(root / ".env")
    with open(root / "config.toml", "rb") as f:
        raw = tomllib.load(f)
    return Config(raw=raw, root=root)


def api_key_present() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))
