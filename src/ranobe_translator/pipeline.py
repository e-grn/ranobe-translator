"""Полный перевод томов серии: предпроход (глоссарий + реестр обращений по порядку томов),
перевод (синхронно или Batch API волнами), сборка книги в папку [RU], проверки и отчёты.

Волны Batch API: в волне N уходит кусок N каждого ещё не готового тома. Так каждый кусок
получает хвост предыдущего перевода своего тома (как в синхронном режиме), а цена −50 %.
Всё состояние в cache.sqlite: прерванный прогон продолжается с того же места.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .addressing import Register, update_register
from .book import Book, read_book
from .build import build_epub, build_fb2, verify
from .config import Config
from .glossary import Glossary, update_glossary
from .library import Series, Volume
from .llm import LLM, message_text_usage
from .store import Store
from .translate import Chunk, Translator, check_terms, make_chunks, style_text

Log = Callable[[str], None]


def series_paths(cfg: Config, s: Series) -> dict[str, Path]:
    d = cfg.data_dir / s.slug
    return {"dir": d, "glossary": d / "glossary.yaml", "style": d / "style.md",
            "addressing": d / "addressing.yaml", "cache": d / "cache.sqlite", "reports": d / "reports"}


def vol_label(v: Volume) -> str:
    kind, n = v.key or ("main", 0)
    return f"vol{n:02d}" if kind == "main" else f"{kind}{n:02d}"


@dataclass
class Stream:
    """Поток — непрерывная часть тома (от начала главы); куски внутри идут по порядку с контекстом."""
    label: str
    chunks: list[Chunk]
    lead: str = ""  # конец предыдущей части тома в оригинале — контекст для первого куска потока
    pos: int = 0
    out: list[str] = field(default_factory=list)
    fails: dict[int, int] = field(default_factory=dict)

    @property
    def done(self) -> bool:
        return self.pos >= len(self.chunks)


@dataclass
class Job:
    volume: Volume
    label: str
    book: Book
    streams: list[Stream]

    @property
    def chunks(self) -> list[Chunk]:
        return [c for s in self.streams for c in s.chunks]

    @property
    def out(self) -> list[str]:
        return [t for s in self.streams for t in s.out]

    @property
    def done(self) -> bool:
        return all(s.done for s in self.streams)


def split_streams(chunks: list[Chunk], n: int) -> list[list[Chunk]]:
    """Делит куски тома на n потоков примерно поровну, разрезая по началу главы (нового файла)."""
    n = min(n, len(chunks) // 2)  # не меньше двух кусков на поток
    if n <= 1:
        return [chunks]
    starts = [i for i in range(1, len(chunks)) if chunks[i].blocks[0].file != chunks[i - 1].blocks[-1].file]
    tolerance = max(1, len(chunks) // (4 * n))  # насколько можно отойти от ровной точки ради начала главы
    cuts: list[int] = []
    for k in range(1, n):
        target = round(len(chunks) * k / n)
        lo = cuts[-1] + 1 if cuts else 1
        near = [i for i in starts if lo <= i < len(chunks) and abs(i - target) <= tolerance]
        cut = min(near, key=lambda i: abs(i - target)) if near else max(lo, min(target, len(chunks) - 1))
        if cut not in cuts and lo <= cut < len(chunks):
            cuts.append(cut)
    bounds = [0, *cuts, len(chunks)]
    return [chunks[a:b] for a, b in zip(bounds, bounds[1:], strict=False) if b > a]


class Pipeline:
    def __init__(self, cfg: Config, series: Series, log: Log = print):
        self.cfg, self.s, self.log = cfg, series, log
        self.p = series_paths(cfg, series)
        self.store = Store(self.p["cache"])
        self.glossary = Glossary.load(self.p["glossary"])
        self.register = Register.load(self.p["addressing"])
        m = cfg["models"]
        self.llm_tr = LLM(m["translate"], m["max_output_tokens"])
        self.llm_aux = LLM(m["glossary"], m["max_output_tokens"])
        ch = cfg["chunking"]
        self.tr = Translator(llm=self.llm_tr, store=self.store, glossary=self.glossary,
                             style=style_text(self.p["style"]), context_paragraphs=ch["context_paragraphs"],
                             register=self.register)
        self._log_lock = threading.Lock()

    # ---------- предпроход ----------
    def prepass(self, volumes: list[Volume]) -> None:
        """Глоссарий и реестр обращений — строго по порядку томов, до начала перевода."""
        for v in sorted(volumes, key=lambda v: (v.key or ("main", 0))[::-1]):
            label = vol_label(v)
            if self.store.prepass_done(label) or any(e.first_seen == label for e in self.glossary.entries.values()):
                self.store.mark_prepass(label)
                continue
            book = read_book(v.source)
            added = update_glossary(self.glossary, book, label, self.llm_aux, self.cfg["glossary"],
                                    on_usage=lambda u, w=book.words: self.store.log_usage("glossary", self.llm_aux.model, u, w))
            self.glossary.save()
            n = update_register(self.register, book, self.glossary, label, self.llm_aux,
                                on_usage=lambda u, w=book.words: self.store.log_usage("addressing", self.llm_aux.model, u, w))
            self.register.save()
            self.store.mark_prepass(label)
            self.log(f"предпроход {label}: +{len(added)} терминов, +{n} пар обращений")

    # ---------- перевод ----------
    def make_job(self, v: Volume, max_chunks: int | None = None) -> Job:
        book = read_book(v.source)
        ch = self.cfg["chunking"]
        chunks = make_chunks(book.blocks, ch["target_words"], ch["max_words"])
        if max_chunks:
            chunks = chunks[:max_chunks]
        label = vol_label(v)
        # Готовое начало тома (кэш после прерванного прогона) — отдельный уже законченный поток;
        # на потоки делится только непереведённый остаток, чтобы параллельность не простаивала.
        k = 0
        while k < len(chunks) and self.tr.cached(label, chunks[k], self.tr.key(label, chunks[k])) is not None:
            k += 1
        parts = ([chunks[:k]] if k else []) + (split_streams(chunks[k:], ch.get("streams_per_volume", 1))
                                               if k < len(chunks) else [])
        streams, prev_blocks = [], []
        for p in parts:
            lead = "\n\n".join(b.text for b in prev_blocks[-ch["context_paragraphs"]:])
            streams.append(Stream(label, p, lead=lead))
            prev_blocks = [b for c in p for b in c.blocks]
        return Job(volume=v, label=label, book=book, streams=streams)

    def _advance(self, s: Stream) -> None:
        """Забирает готовое (кэш или сырой ответ батча) и двигает поток до первого непереведённого куска."""
        while not s.done:
            chunk = s.chunks[s.pos]
            h = self.tr.key(s.label, chunk)
            res = self.tr.cached(s.label, chunk, h)
            if res is None:
                raw = self.store.get_raw(h)
                if raw is None:
                    return
                res = self.tr.finish(s.label, chunk, h, raw[0], raw[1], s.out)
            s.out.extend(res)
            s.pos += 1

    def _run_stream(self, s: Stream, total: int, siblings: list[Stream]) -> None:
        while True:
            self._advance(s)
            if s.done:
                return
            s.out.extend(self.tr.translate_chunk(s.label, s.chunks[s.pos], s.out, s.lead))
            s.pos += 1
            self._advance(s)  # забрать идущие следом готовые куски, чтобы счётчик был честным
            with self._log_lock:
                self.log(f"{s.label}: готово кусков {sum(x.pos for x in siblings)}/{total}")

    def translate_sync(self, jobs: list[Job]) -> None:
        """Тома по очереди; внутри тома потоки параллельно (streams_per_volume в config.toml)."""
        for job in jobs:
            for s in job.streams:
                self._advance(s)
            total = len(job.chunks)
            done = sum(s.pos for s in job.streams)
            todo = sum(1 for s in job.streams if not s.done)
            self.log(f"{job.label}: кусков {total}, уже готово {done}, работающих потоков {todo}")
            with ThreadPoolExecutor(max_workers=max(1, len(job.streams))) as ex:
                for f in [ex.submit(self._run_stream, s, total, job.streams) for s in job.streams]:
                    f.result()

    def translate_batch(self, jobs: list[Job]) -> None:
        """Волна = по куску из каждого незаконченного потока всех томов (потоков больше — волн меньше)."""
        bcfg = self.cfg["batch"]
        self._collect_pending(bcfg["poll_seconds"])
        streams = [s for j in jobs for s in j.streams]
        wave = 0
        while True:
            for s in streams:
                self._advance(s)
            active = [s for s in streams if not s.done]
            if not active:
                return
            wave += 1
            if len(active) < bcfg["min_requests"]:
                self.log(f"волна {wave}: потоков {len(active)} — без батча, обычными запросами")
                for s in active:
                    s.out.extend(self.tr.translate_chunk(s.label, s.chunks[s.pos], s.out, s.lead))
                    s.pos += 1
                continue
            reqs, items = [], []
            for i, j in enumerate(active):
                chunk = j.chunks[j.pos]
                if j.fails.get(j.pos, 0) >= bcfg["max_failures"]:
                    self.log(f"{j.label}: кусок {j.pos + 1} не прошёл в батче {bcfg['max_failures']} раз — обычный запрос")
                    j.out.extend(self.tr.translate_chunk(j.label, chunk, j.out, j.lead))
                    j.pos += 1
                    continue
                cid = f"{j.label}-c{chunk.no}"[:64]
                reqs.append({"custom_id": cid, "params": self.tr.params(j.label, chunk, j.out, j.lead)})
                items.append((cid, self.tr.key(j.label, chunk), j, j.pos))
            if not reqs:
                continue
            batch = self.llm_tr.client.messages.batches.create(requests=reqs)
            self.store.add_batch(batch.id, [(c, h) for c, h, _, _ in items])
            self.log(f"волна {wave}: батч {batch.id}, запросов {len(reqs)}")
            self._wait_collect(batch.id, bcfg["poll_seconds"])
            for _cid, h, j, pos in items:
                if self.store.get_raw(h) is None:
                    j.fails[pos] = j.fails.get(pos, 0) + 1

    def _collect_pending(self, poll: int) -> None:
        for bid in self.store.pending_batches():
            self.log(f"дожидаюсь батча прошлого запуска {bid}")
            self._wait_collect(bid, poll)

    def _wait_collect(self, batch_id: str, poll: int) -> None:
        client = self.llm_tr.client
        while True:
            b = client.messages.batches.retrieve(batch_id)
            if b.processing_status == "ended":
                break
            time.sleep(poll)
        mapping = self.store.batch_map(batch_id)
        ok = 0
        for r in client.messages.batches.results(batch_id):
            h = mapping.get(r.custom_id)
            if h and r.result.type == "succeeded":
                text, usage = message_text_usage(r.result.message)
                self.store.put_raw(h, text, usage, batch=True)
                ok += 1
        self.store.mark_collected(batch_id)
        self.log(f"батч {batch_id}: готово {ok}/{len(mapping)}")

    # ---------- метаданные, сборка, отчёты ----------
    def translate_extra(self, job: Job) -> list[str]:
        if not job.book.extra:
            return []
        chunk = Chunk(no=0, blocks=job.book.extra)
        return self.tr.translate_chunk(job.label + "/meta", chunk, [])

    def build(self, job: Job, extra_ru: list[str]) -> Path:
        tr = {b.uid: ru for b, ru in zip(job.book.blocks, job.out, strict=False)}
        tr.update({b.uid: ru for b, ru in zip(job.book.extra, extra_ru, strict=False)})
        fmt = job.book.fmt
        dst = self.s.target_dir / f"{job.volume.stem}.{fmt}"
        (build_epub if fmt == "epub" else build_fb2)(job.volume.source, dst, tr, self.cfg["languages"]["target_lang"])
        problems = verify(dst, len(job.book.blocks))
        reports = self.p["reports"]
        reports.mkdir(parents=True, exist_ok=True)
        issues = check_terms(job.book.blocks, job.out, self.glossary)
        (reports / f"{job.label}-terms.json").write_text(json.dumps(issues, ensure_ascii=False, indent=1), encoding="utf-8")
        (reports / f"{job.label}-build.json").write_text(json.dumps(problems, ensure_ascii=False, indent=1), encoding="utf-8")
        self.log(f"{job.label}: собрано {dst.name}; проверка сборки: {'ок' if not problems else '; '.join(problems)};"
                 f" подозрительных терминов: {len(issues)}")
        if self.cfg["output"]["remove_pilot"] and not problems:
            for f in job.volume.existing:
                if self.cfg["formats"]["pilot_marker"].lower() in f.name.lower() and f.exists():
                    f.unlink()
                    self.log(f"{job.label}: удалён пилотный файл {f.name}")
        return dst

    def run(self, volumes: list[Volume], mode: str, max_chunks: int | None = None, build: bool = True) -> None:
        self.prepass(volumes)
        jobs = [self.make_job(v, max_chunks) for v in volumes]
        (self.translate_batch if mode == "batch" else self.translate_sync)(jobs)
        if self.tr.events:
            rep = self.p["reports"] / "addressing-events.json"
            rep.parent.mkdir(parents=True, exist_ok=True)
            old = json.loads(rep.read_text(encoding="utf-8")) if rep.exists() else []
            rep.write_text(json.dumps(old + self.tr.events, ensure_ascii=False, indent=1), encoding="utf-8")
            changes = [e for e in self.tr.events if e["event"] in ("change", "mismatch", "conflict_locked")]
            self.log(f"обращения: новых пар {sum(e['event'] == 'new' for e in self.tr.events)},"
                     f" смен и расхождений {len(changes)} → {rep.name}")
        for job in jobs:
            if not build or max_chunks:
                continue
            build_path = self.build(job, self.translate_extra(job))
            self.log(f"готово: {build_path}")
