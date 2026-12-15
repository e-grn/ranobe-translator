"""Кэш переводов и учёт токенов серии (SQLite в data/series/<slug>/cache.sqlite, вне git)."""

from __future__ import annotations

import functools
import hashlib
import sqlite3
import threading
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
CREATE TABLE IF NOT EXISTS raw (
    src_hash TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    in_tokens INTEGER NOT NULL,
    out_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    stop TEXT,
    batch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    status TEXT NOT NULL DEFAULT 'submitted'   -- submitted | collected
);
CREATE TABLE IF NOT EXISTS batch_items (
    batch_id TEXT NOT NULL,
    custom_id TEXT NOT NULL,
    src_hash TEXT NOT NULL,
    PRIMARY KEY (batch_id, custom_id)
);
CREATE TABLE IF NOT EXISTS prepass (
    volume TEXT PRIMARY KEY,
    created TEXT NOT NULL DEFAULT (datetime('now'))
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


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper


class _LockedMeta(type):
    """Оборачивает все публичные методы Store в блокировку."""
    def __new__(mcs, name, bases, ns):
        for k, v in list(ns.items()):
            if callable(v) and not k.startswith("_"):
                ns[k] = _locked(v)
        return super().__new__(mcs, name, bases, ns)


class Store(metaclass=_LockedMeta):
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Потоки внутри тома пишут в один кэш: одно соединение + блокировка на каждый метод.
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(chunks)")}
        if "batch" not in cols:  # миграция: куски, переведённые через Batch API (цена −50 %)
            self.db.execute("ALTER TABLE chunks ADD COLUMN batch INTEGER NOT NULL DEFAULT 0")
            self.db.commit()
        if "thinking" not in cols:  # миграция: режим обдумывания модели; старые куски — с обдумыванием
            self.db.execute("ALTER TABLE chunks ADD COLUMN thinking TEXT NOT NULL DEFAULT 'default'")
            self.db.commit()

    def get_chunk(self, volume: str, chunk_no: int, src_hash: str) -> str | None:
        row = self.db.execute(
            "SELECT result FROM chunks WHERE volume=? AND chunk_no=? AND src_hash=?",
            (volume, chunk_no, src_hash),
        ).fetchone()
        return row[0] if row else None

    def put_chunk(self, volume, chunk_no, src_hash, src_words, result, model, usage) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO chunks(volume, chunk_no, src_hash, src_words, result, model,"
            " in_tokens, out_tokens, cache_read_tokens, batch, thinking) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (volume, chunk_no, src_hash, src_words, result, model,
             usage["in"], usage["out"], usage.get("cache_read", 0), int(bool(usage.get("batch"))),
             usage.get("thinking_mode", "default")),
        )
        self.db.commit()

    def latest_chunk(self, volume: str, chunk_no: int) -> str | None:
        """Последний сохранённый перевод куска, независимо от ключа (для пересборки без перевода)."""
        row = self.db.execute(
            "SELECT result FROM chunks WHERE volume=? AND chunk_no=? ORDER BY created DESC, rowid DESC LIMIT 1",
            (volume, chunk_no),
        ).fetchone()
        return row[0] if row else None

    # --- сырые ответы (Batch API или прерванный разбор) и сами батчи ---
    def put_raw(self, src_hash: str, text: str, usage: dict, batch: bool) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO raw(src_hash, text, in_tokens, out_tokens, cache_read_tokens, stop, batch)"
            " VALUES (?,?,?,?,?,?,?)",
            (src_hash, text, usage["in"], usage["out"], usage.get("cache_read", 0), usage.get("stop"), int(batch)),
        )
        self.db.commit()

    def get_raw(self, src_hash: str) -> tuple[str, dict] | None:
        row = self.db.execute(
            "SELECT text, in_tokens, out_tokens, cache_read_tokens, stop, batch FROM raw WHERE src_hash=?",
            (src_hash,),
        ).fetchone()
        if not row:
            return None
        return row[0], {"in": row[1], "out": row[2], "cache_read": row[3], "stop": row[4], "batch": bool(row[5])}

    def add_batch(self, batch_id: str, items: list[tuple[str, str]]) -> None:
        self.db.execute("INSERT INTO batches(id) VALUES (?)", (batch_id,))
        self.db.executemany("INSERT INTO batch_items(batch_id, custom_id, src_hash) VALUES (?,?,?)",
                            [(batch_id, c, h) for c, h in items])
        self.db.commit()

    def pending_batches(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT id FROM batches WHERE status='submitted' ORDER BY created")]

    def recent_pending(self, minutes: int) -> list[str]:
        """Несобранные батчи, отправленные за последние N минут (признак, что их ждёт другой запуск)."""
        return [r[0] for r in self.db.execute(
            "SELECT id FROM batches WHERE status='submitted' AND created >= datetime('now', ?)", (f"-{minutes} minutes",))]

    def batch_map(self, batch_id: str) -> dict[str, str]:
        return dict(self.db.execute("SELECT custom_id, src_hash FROM batch_items WHERE batch_id=?", (batch_id,)))

    def mark_collected(self, batch_id: str) -> None:
        self.db.execute("UPDATE batches SET status='collected' WHERE id=?", (batch_id,))
        self.db.commit()

    def prepass_done(self, volume: str) -> bool:
        return self.db.execute("SELECT 1 FROM prepass WHERE volume=?", (volume,)).fetchone() is not None

    def mark_prepass(self, volume: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO prepass(volume) VALUES (?)", (volume,))
        self.db.commit()

    def log_usage(self, purpose: str, model: str, usage: dict, src_words: int = 0) -> None:
        self.db.execute(
            "INSERT INTO usage(purpose, model, in_tokens, out_tokens, cache_read_tokens, src_words)"
            " VALUES (?,?,?,?,?,?)",
            (purpose, model, usage["in"], usage["out"], usage.get("cache_read", 0), src_words),
        )
        self.db.commit()

    def measured_ratios(self, batch: bool | None = None, thinking: str | None = None) -> dict | None:
        """Фактические токены на английское слово по переведённым кускам этой серии
        (batch / thinking — только куски этого режима: обдумывание и батч сильно меняют расход)."""
        conds, args = [], []
        if batch is not None:
            conds.append("batch=?")
            args.append(int(batch))
        if thinking is not None:
            conds.append("thinking=?")
            args.append(thinking)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        row = self.db.execute(
            "SELECT SUM(src_words), SUM(in_tokens), SUM(cache_read_tokens), SUM(out_tokens), COUNT(*)"
            " FROM chunks" + where, args
        ).fetchone()
        if not row or not row[0]:
            return None
        words, tin, tcr, tout, n = row
        return {"in_per_word": tin / words, "cache_read_per_word": tcr / words,
                "out_per_word": tout / words, "chunks": n, "words": words}

    def spent_since(self, since: str) -> list[tuple[str, int, int, int, int]]:
        """Токены с момента since (UTC, 'YYYY-MM-DD HH:MM:SS'): (модель, батч, вход, выход, кэш).
        Переводы кусков и служебные вызовы (глоссарий, обращения — обычные запросы)."""
        rows = list(self.db.execute(
            "SELECT model, batch, SUM(in_tokens), SUM(out_tokens), SUM(cache_read_tokens) FROM chunks"
            " WHERE created >= ? GROUP BY model, batch", (since,)))
        rows += [(m, 0, a, b, c) for m, a, b, c in self.db.execute(
            "SELECT model, SUM(in_tokens), SUM(out_tokens), SUM(cache_read_tokens) FROM usage"
            " WHERE created >= ? GROUP BY model", (since,))]
        return rows

    def glossary_usage(self) -> dict | None:
        """Токены сборки глоссария на слово тома."""
        row = self.db.execute(
            "SELECT SUM(in_tokens), SUM(out_tokens), SUM(src_words) FROM usage WHERE purpose='glossary'"
        ).fetchone()
        if not row or not row[2]:
            return None
        return {"in_per_word": row[0] / row[2], "out_per_word": row[1] / row[2]}
