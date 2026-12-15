"""Полный перевод томов серии: предпроход (глоссарий + реестр обращений по порядку томов),
перевод (синхронно или Batch API волнами), сборка книги в папку [RU], проверки и отчёты.

Волны Batch API: в волне N уходит кусок N каждого ещё не готового тома. Так каждый кусок
получает хвост предыдущего перевода своего тома (как в синхронном режиме), а цена −50 %.
Всё состояние в cache.sqlite: прерванный прогон продолжается с того же места.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .addressing import Register, update_register
from .book import META_FILE, Book, read_book
from .build import build_epub, build_fb2, plain, verify
from .config import Config
from .glossary import Glossary, update_glossary
from .lang import chunking_for, load_lang, translate_thinking
from .library import Series, Volume
from .llm import LLM, message_text_usage
from .store import Store
from .translate import Chunk, Translator, check_terms, make_chunks, parse_marked, style_text

Log = Callable[[str], None]
# Прогресс для GUI: {'volume': метка, 'done': n, 'total': m} или {'state': текст}.
Progress = Callable[[dict], None]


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


def series_busy(cfg: Config, s: Series) -> str:
    """Почему серию сейчас нельзя запускать (идёт другой прогон — свежая метка run.lock). Пусто — можно."""
    lock = series_paths(cfg, s)["dir"] / "run.lock"
    stale = cfg["batch"].get("lock_stale_minutes", 15) * 60
    if lock.exists() and time.time() - lock.stat().st_mtime < stale:
        return "по серии уже идёт перевод (другое окно или командная строка)"
    return ""


def series_pending_warning(cfg: Config, s: Series) -> str:
    """Недавно отправленный и не собранный батч без метки «занято»: его может ждать запуск без метки,
    а может — просто остановленный прогон (тогда новый запуск его заберёт). Решает человек."""
    path = series_paths(cfg, s)["cache"]
    if path.exists() and Store(path).recent_pending(cfg["batch"].get("pending_busy_minutes", 60)):
        return "по серии недавно отправлен батч, который ещё никто не забрал"
    return ""


class Pipeline:
    def __init__(self, cfg: Config, series: Series, log: Log = print, progress: Progress | None = None):
        self.cfg, self.s = cfg, series
        self.p = series_paths(cfg, series)
        self._lock_path = self.p["dir"] / "run.lock"
        self._file_lock = threading.Lock()
        self.log = lambda m: (self._touch(), self._write_log(m), log(m))
        self.progress = progress or (lambda _d: None)
        self.store = Store(self.p["cache"])
        self.glossary = Glossary.load(self.p["glossary"])
        self.register = Register.load(self.p["addressing"])
        m = cfg["models"]
        self.llm_tr = LLM(m["translate"], m["max_output_tokens"],
                          translate_thinking(cfg, series.source_lang, self.p["dir"]))
        self.llm_aux = LLM(m["glossary"], m["max_output_tokens"])
        self.lang = load_lang(cfg, series.source_lang)
        self.chunking = ch = chunking_for(cfg, series.source_lang)
        self.tr = Translator(llm=self.llm_tr, store=self.store, glossary=self.glossary,
                             style=style_text(self.p["style"], self.lang.default_style),
                             context_paragraphs=ch["context_paragraphs"], register=self.register,
                             rules=self.lang.translate_rules, glossary_label=self.lang.glossary_label,
                             task_line=self.lang.task_line, shift_redo=int(ch.get("shift_redo", 0)),
                             llm_retry=LLM(m["translate"], m["max_output_tokens"], m.get("retry_thinking", "default")))
        self._log_lock = threading.Lock()
        self._built: set[str] = set()
        self._build_enabled = True
        self.stop = threading.Event()  # GUI: «Стоп» — мягкая остановка между кусками и волнами

    # ---------- предпроход ----------
    def prepass(self, volumes: list[Volume]) -> None:
        """Глоссарий и реестр обращений — строго по порядку томов, до начала перевода."""
        for v in sorted(volumes, key=lambda v: (v.key or ("main", 0))[::-1]):
            label = vol_label(v)
            if self.store.prepass_done(label) or any(e.first_seen == label for e in self.glossary.entries.values()):
                self.store.mark_prepass(label)
                continue
            self.progress({"state": f"предпроход {label}: глоссарий и обращения"})
            book = read_book(v.source)
            added = update_glossary(self.glossary, book, label, self.llm_aux, self.cfg["glossary"],
                                    on_usage=lambda u, w=book.words: self.store.log_usage("glossary", self.llm_aux.model, u, w),
                                    rules=self.lang.glossary_rules, lang=self.lang.code)
            self.glossary.save()
            n = update_register(self.register, book, self.glossary, label, self.llm_aux,
                                on_usage=lambda u, w=book.words: self.store.log_usage("addressing", self.llm_aux.model, u, w),
                                rules=self.lang.addressing_rules)
            self.register.save()
            self.store.mark_prepass(label)
            self.log(f"предпроход {label}: +{len(added)} терминов, +{n} пар обращений")

    # ---------- перевод ----------
    def make_job(self, v: Volume, max_chunks: int | None = None) -> Job:
        book = read_book(v.source)
        ch = self.chunking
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
            if s.done or self.stop.is_set():
                return
            s.out.extend(self.tr.translate_chunk(s.label, s.chunks[s.pos], s.out, s.lead))
            s.pos += 1
            self._advance(s)  # забрать идущие следом готовые куски, чтобы счётчик был честным
            with self._log_lock:
                done = sum(x.pos for x in siblings)
                self.log(f"{s.label}: готово кусков {done}/{total}")
                self.progress({"volume": s.label, "done": done, "total": total})

    def translate_sync(self, jobs: list[Job]) -> None:
        """Тома по очереди; внутри тома потоки параллельно (streams_per_volume в config.toml)."""
        for job in jobs:
            for s in job.streams:
                self._advance(s)
            total = len(job.chunks)
            done = sum(s.pos for s in job.streams)
            todo = sum(1 for s in job.streams if not s.done)
            self.log(f"{job.label}: кусков {total}, уже готово {done}, работающих потоков {todo}")
            self.progress({"volume": job.label, "done": done, "total": total})
            self.progress({"state": f"{job.label}: перевод, потоков {todo}"})
            with ThreadPoolExecutor(max_workers=max(1, len(job.streams))) as ex:
                for f in [ex.submit(self._run_stream, s, total, job.streams) for s in job.streams]:
                    f.result()
            if self.stop.is_set():
                return
            self._build_ready([job])

    def translate_batch(self, jobs: list[Job]) -> None:
        """Волна = по куску из каждого незаконченного потока всех томов (потоков больше — волн меньше)."""
        bcfg = self.cfg["batch"]
        self._collect_pending(bcfg["poll_seconds"])
        streams = [s for j in jobs for s in j.streams]
        wave = 0
        while True:
            for s in streams:
                self._advance(s)
            for j in jobs:
                self.progress({"volume": j.label, "done": sum(s.pos for s in j.streams), "total": len(j.chunks)})
            self._build_ready(jobs)
            active = [s for s in streams if not s.done]
            if not active or self.stop.is_set():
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
            rc = b.request_counts
            ready = rc.succeeded + rc.errored + rc.canceled + rc.expired
            self.progress({"state": f"батч {batch_id[-8:]} на сервере: готово {ready}/{ready + rc.processing}"})
            self._touch()
            if self.stop.wait(poll):  # «Стоп»: батч доработает на сервере, результаты заберём при следующем запуске
                self.log(f"батч {batch_id} оставлен на сервере — заберу при следующем запуске")
                return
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

    def series_title(self, translated_title: str) -> str:
        """Русское название серии из series.toml; при первой сборке — из перевода заголовка тома."""
        path = self.p["dir"] / "series.toml"
        if path.exists():
            with open(path, "rb") as f:
                title = tomllib.load(f).get("title", "")
            if title:
                return title
        title = re.sub(r"\s*\([^)]*\)", "", plain(translated_title))
        title = re.sub(r"\s*[,—–:-]\s*[Тт]ом\s*\d+.*$", "", title).strip(" ,—-")
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        path.write_text("# Русское название серии для метаданных книг (см. [output] title_template в config.toml)\n"
                        f'title = "{title}"\n' + old, encoding="utf-8")
        return title

    def build(self, job: Job, extra_ru: list[str]) -> Path:
        tr = {b.uid: ru for b, ru in zip(job.book.blocks, job.out, strict=False)}
        tr.update({b.uid: ru for b, ru in zip(job.book.extra, extra_ru, strict=False)})
        out_cfg = self.cfg["output"]
        kind, n = job.volume.key or ("main", 0)
        template = out_cfg.get("side_title_template" if kind == "side" else "title_template", "")
        meta = f"{META_FILE}#0"
        if template and tr.get(meta):
            tr[meta] = template.format(title=self.series_title(tr[meta]), n=n)
        fmt = job.book.fmt
        dst = self.s.target_dir / f"{job.volume.stem}.{fmt}"
        (build_epub if fmt == "epub" else build_fb2)(job.volume.source, dst, tr, self.cfg["languages"]["target_lang"])
        problems = verify(dst, len(job.book.blocks))
        reports = self.p["reports"]
        reports.mkdir(parents=True, exist_ok=True)
        issues = check_terms(job.book.blocks, job.out, self.glossary)
        (reports / f"{job.label}-terms.json").write_text(json.dumps(issues, ensure_ascii=False, indent=1), encoding="utf-8")
        (reports / f"{job.label}-build.json").write_text(json.dumps(problems, ensure_ascii=False, indent=1), encoding="utf-8")
        self.progress({"volume": job.label, "built": True, "ok": not problems})
        self.log(f"{job.label}: собрано {dst.name}; проверка сборки: {'ок' if not problems else '; '.join(problems)};"
                 f" подозрительных терминов: {len(issues)}")
        if self.cfg["output"]["remove_pilot"] and not problems:
            for f in job.volume.existing:
                if self.cfg["formats"]["pilot_marker"].lower() in f.name.lower() and f.exists():
                    f.unlink()
                    self.log(f"{job.label}: удалён пилотный файл {f.name}")
        return dst

    def _build_ready(self, jobs: list[Job]) -> None:
        """Собирает том, как только все его куски готовы, — не дожидаясь остальных томов прогона."""
        if not self._build_enabled:
            return
        for job in jobs:
            if job.done and job.label not in self._built:
                self._built.add(job.label)
                self.log(f"готово: {self.build(job, self.translate_extra(job))}")

    def rebuild(self, volumes: list[Volume]) -> None:
        """Пересборка книг из уже переведённого текста — без API и без пересчёта ключей кэша
        (глоссарий растёт с томами, и ключи старых кусков меняются; принятый перевод это не трогает)."""
        busy = series_busy(self.cfg, self.s)
        if busy:
            raise RuntimeError(f"{self.s.name}: {busy}")
        for v in volumes:
            job = self.make_job(v)
            gaps = []
            for s in job.streams:
                s.out, s.pos = [], 0
                for ch in s.chunks:
                    res = self.store.latest_chunk(job.label, ch.no)
                    got = parse_marked(res, len(ch.blocks)) if res else {}
                    if len(got) < len(ch.blocks):
                        gaps.append(ch.no + 1)
                    s.out.extend(got.get(i + 1, "") for i in range(len(ch.blocks)))
                    s.pos += 1
            if gaps:
                self.log(f"{job.label}: не пересобран — нет перевода кусков {gaps}; переведите том заново")
                continue
            extra_res = self.store.latest_chunk(job.label + "/meta", 0) if job.book.extra else None
            extra = parse_marked(extra_res, len(job.book.extra)) if extra_res else {}
            extra_ru = [extra.get(i + 1, "") for i in range(len(job.book.extra))]
            self.log(f"готово: {self.build(job, extra_ru)}")

    def _write_log(self, m: str) -> None:
        """Журнал прогона в reports/run.log — его видно и после закрытия окна."""
        path = self.p["reports"] / "run.log"
        with self._file_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {m}\n")

    def _touch(self) -> None:
        """Метка «серия занята»: обновляется на каждом шаге журнала и при ожидании батча."""
        if getattr(self, "_locked", False):
            self._lock_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    def run(self, volumes: list[Volume], mode: str, max_chunks: int | None = None, build: bool = True) -> None:
        busy = series_busy(self.cfg, self.s)
        if busy:
            raise RuntimeError(f"{self.s.name}: {busy}")
        self._locked = True
        self._touch()
        try:
            self._run(volumes, mode, max_chunks, build)
        finally:
            self._locked = False
            self._lock_path.unlink(missing_ok=True)

    def _run(self, volumes: list[Volume], mode: str, max_chunks: int | None, build: bool) -> None:
        self._build_enabled = build and not max_chunks
        self.prepass(volumes)
        if self.stop.is_set():
            return
        jobs = [self.make_job(v, max_chunks) for v in volumes]
        (self.translate_batch if mode == "batch" else self.translate_sync)(jobs)
        if self.stop.is_set():
            self.log("остановлено; следующий запуск продолжит с того же места")
        if self.tr.redos:
            self.log(f"переведены заново с обдумыванием: {len(self.tr.redos)} кусков — " + "; ".join(self.tr.redos[:20]))
        if self.tr.events:
            rep = self.p["reports"] / "addressing-events.json"
            rep.parent.mkdir(parents=True, exist_ok=True)
            old = json.loads(rep.read_text(encoding="utf-8")) if rep.exists() else []
            rep.write_text(json.dumps(old + self.tr.events, ensure_ascii=False, indent=1), encoding="utf-8")
            changes = [e for e in self.tr.events if e["event"] in ("change", "mismatch", "conflict_locked")]
            self.log(f"обращения: новых пар {sum(e['event'] == 'new' for e in self.tr.events)},"
                     f" смен и расхождений {len(changes)} → {rep.name}")
        self._build_ready(jobs)
