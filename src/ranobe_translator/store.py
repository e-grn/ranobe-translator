"""Кэш переводов и учёт токенов серии (SQLite в data/series/<slug>/cache.sqlite, вне git)."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    volume TEXT NOT NULL,
    chunk_no INTEGER NOT NULL,
    src_hash TEXT NOT NULL,
    src_words INTEGER NOT NULL,
    result TEXT NOT NULL,
    model TEXT NOT NULL,
    in_tokens INTEGER NOT NULL,
    out_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (volume, chunk_no, src_hash)
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    in_tokens INTEGER NOT NULL,
    out_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    src_words INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def get_chunk(self, volume: str, chunk_no: int, src_hash: str) -> str | None:
        row = self.db.execute(
            "SELECT result FROM chunks WHERE volume=? AND chunk_no=? AND src_hash=?",
            (volume, chunk_no, src_hash),
        ).fetchone()
        return row[0] if row else None

    def put_chunk(self, volume, chunk_no, src_hash, src_words, result, model, usage) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO chunks(volume, chunk_no, src_hash, src_words, result, model,"
            " in_tokens, out_tokens, cache_read_tokens) VALUES (?,?,?,?,?,?,?,?,?)",
            (volume, chunk_no, src_hash, src_words, result, model,
             usage["in"], usage["out"], usage.get("cache_read", 0)),
        )
        self.db.commit()

    def log_usage(self, purpose: str, model: str, usage: dict, src_words: int = 0) -> None:
        self.db.execute(
            "INSERT INTO usage(purpose, model, in_tokens, out_tokens, cache_read_tokens, src_words)"
            " VALUES (?,?,?,?,?,?)",
            (purpose, model, usage["in"], usage["out"], usage.get("cache_read", 0), src_words),
        )
        self.db.commit()

    def measured_ratios(self) -> dict | None:
        """Фактические токены на английское слово по переведённым кускам этой серии."""
        row = self.db.execute(
            "SELECT SUM(src_words), SUM(in_tokens), SUM(cache_read_tokens), SUM(out_tokens), COUNT(*)"
            " FROM chunks"
        ).fetchone()
        if not row or not row[0]:
            return None
        words, tin, tcr, tout, n = row
        return {"in_per_word": tin / words, "cache_read_per_word": tcr / words,
                "out_per_word": tout / words, "chunks": n, "words": words}

    def glossary_usage(self) -> dict | None:
        """Токены сборки глоссария на слово тома."""
        row = self.db.execute(
            "SELECT SUM(in_tokens), SUM(out_tokens), SUM(src_words) FROM usage WHERE purpose='glossary'"
        ).fetchone()
        if not row or not row[2]:
            return None
        return {"in_per_word": row[0] / row[2], "out_per_word": row[1] / row[2]}
