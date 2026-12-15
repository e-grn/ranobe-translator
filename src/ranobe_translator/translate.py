"""Перевод тома кусками: глоссарий и стиль в кэшируемом системном промпте, хвост
предыдущего перевода — для связности, абзацы с номерами — чтобы ничего не потерять."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .book import Block, Book
from .glossary import Glossary
from .llm import LLM
from .store import Store, text_hash

MARK_RE = re.compile(r"^<<(\d+)>>[ \t]*", re.MULTILINE)

RULES = """Ты — литературный переводчик японского ранобе с английского на русский. Переводишь книгу
для русскоязычного читателя: живой, естественный русский язык художественной прозы, без кальки
с английского синтаксиса, без канцелярита.

Жёсткие правила:
1. Переводи всё полностью: без пропусков, пересказа, сокращений и примечаний переводчика.
2. Вход — абзацы с метками <<N>>. Выход — те же метки, в том же порядке, по одному переводу на метку.
   Никакого текста вне меток.
3. Имена, места, навыки, титулы и прочие термины — строго по глоссарию ниже; склоняй их по правилам
   русского языка. Термин, которого нет в глоссарии, переводи по тем же правилам (японские имена —
   по Поливанову) и держи единообразно.
4. Сохраняй разметку: *курсив* и **жирный** там же, где они в оригинале. Строки окон статуса
   (обычно начинаются с ">" или выделены жирным) оставляй отдельными строками в том же виде.
5. Обращение на «ты»/«вы» выбирай по отношениям персонажей и держи его последовательно.
6. Звукоподражания и междометия передавай русскими средствами, а не транслитерацией.

Правила стиля этой серии:
{style}

Глоссарий серии (английский → русский):
{glossary}"""

DEFAULT_STYLE = """- Прямая речь — по русской книжной норме, через тире с новой строки:
  — Текст реплики, — сказал он.
  Мысли героя — курсивом, без кавычек.
- Японские именные суффиксы (-san, -sama, -kun, -chan, -dono) не сохранять: передавать обращением
  («господин», «госпожа») или опускать, если по-русски это звучит естественно.
- Меры длины и веса — как в оригинале.
- Буква «ё» — ставить."""


@dataclass
class Chunk:
    no: int
    blocks: list[Block]

    @property
    def words(self) -> int:
        return sum(b.words for b in self.blocks)

    def source_text(self) -> str:
        return "\n\n".join(f"<<{i + 1}>> {b.text}" for i, b in enumerate(self.blocks))


def make_chunks(blocks: list[Block], target: int, maxw: int) -> list[Chunk]:
    chunks: list[Chunk] = []
    cur: list[Block] = []
    words = 0
    for b in blocks:
        new_file = bool(cur) and b.file != cur[-1].file
        if cur and ((new_file and words >= target * 0.5) or words >= target or words + b.words > maxw):
            chunks.append(Chunk(no=len(chunks), blocks=cur))
            cur, words = [], 0
        cur.append(b)
        words += b.words
    if cur:
        chunks.append(Chunk(no=len(chunks), blocks=cur))
    return chunks


def parse_marked(text: str, n: int) -> dict[int, str]:
    parts = MARK_RE.split(text)
    out: dict[int, str] = {}
    for i in range(1, len(parts) - 1, 2):
        k = int(parts[i])
        if 1 <= k <= n:
            out[k] = parts[i + 1].strip()
    return out


def style_text(style_path: Path) -> str:
    if not style_path.exists():
        style_path.parent.mkdir(parents=True, exist_ok=True)
        style_path.write_text("# Правила стиля серии (вставляются в промпт как есть)\n\n" + DEFAULT_STYLE + "\n",
                              encoding="utf-8")
    lines = style_path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.startswith("# ")).strip()


@dataclass
class Translator:
    llm: LLM
    store: Store
    glossary: Glossary
    style: str
    context_paragraphs: int

    def system_static(self) -> str:
        return RULES.format(style=self.style, glossary=Glossary.render(list(self.glossary.entries.values())))

    def translate_chunk(self, volume: str, chunk: Chunk, prev: list[str]) -> list[str]:
        src = chunk.source_text()
        # Ключ кэша: текст куска + стиль + только те записи глоссария, что в нём встречаются.
        # Правка одного имени переводит заново лишь куски, где оно есть.
        relevant = Glossary.render(self.glossary.slice_for(src))
        h = text_hash(src + "\n" + self.style + "\n" + relevant)
        cached = self.store.get_chunk(volume, chunk.no, h)
        n = len(chunk.blocks)
        if cached is not None:
            got = parse_marked(cached, n)
            return [got.get(i + 1, "") for i in range(n)]
        context = ""
        if prev:
            context = ("Конец предыдущего фрагмента (уже переведён, только для связности, не переводить):\n"
                       + "\n\n".join(prev[-self.context_paragraphs:]) + "\n\n")
        user = context + f"Переведи {n} абзацев:\n\n" + src
        text, usage = self.llm.call(self.system_static(), "", user)
        got = parse_marked(text, n)
        missing = [i for i in range(1, n + 1) if i not in got]
        if missing and usage.get("stop") != "max_tokens":
            retry = (f"В прошлом ответе пропущены метки {missing}. Переведи ТОЛЬКО эти абзацы, с теми же метками:\n\n"
                     + "\n\n".join(f"<<{i}>> {chunk.blocks[i - 1].text}" for i in missing))
            text2, usage2 = self.llm.call(self.system_static(), "", retry)
            got.update(parse_marked(text2, n))
            usage = {k: usage.get(k, 0) + usage2.get(k, 0) for k in ("in", "out", "cache_read")}
            text = "\n\n".join(f"<<{i}>> {got[i]}" for i in sorted(got))
        if usage.get("stop") == "max_tokens" and len(chunk.blocks) > 1:
            half = len(chunk.blocks) // 2
            a = self.translate_chunk(volume + "/a", Chunk(chunk.no, chunk.blocks[:half]), prev)
            b = self.translate_chunk(volume + "/b", Chunk(chunk.no, chunk.blocks[half:]), prev + a)
            return a + b
        self.store.put_chunk(volume, chunk.no, h, chunk.words, text, self.llm.model, usage)
        return [got.get(i + 1, f"[НЕ ПЕРЕВЕДЕНО] {chunk.blocks[i].text}") for i in range(n)]

    def translate_blocks(self, volume: str, blocks: list[Block], target: int, maxw: int,
                         progress: Callable[[int, int], None] | None = None) -> list[str]:
        chunks = make_chunks(blocks, target, maxw)
        out: list[str] = []
        for i, ch in enumerate(chunks):
            out.extend(self.translate_chunk(volume, ch, out))
            if progress:
                progress(i + 1, len(chunks))
        return out


def check_terms(blocks: list[Block], translated: list[str], glossary: Glossary) -> list[dict]:
    """Абзацы, где термин глоссария есть в оригинале, а его русской основы нет в переводе."""
    issues = []
    for b, ru in zip(blocks, translated, strict=True):
        low = ru.lower()
        for e in glossary.slice_for(b.text):
            stem = _ru_stem(e.ru)
            if stem and stem not in low:
                issues.append({"uid": b.uid, "en": e.en, "ru": e.ru, "text": ru[:160]})
    return issues


def _ru_stem(ru: str) -> str:
    words = [w for w in re.findall(r"[а-яё\-]+", ru.lower()) if len(w) > 2]
    if not words:
        return ""
    w = max(words, key=len)
    return w[:-2] if len(w) > 5 else w[:-1] if len(w) > 3 else w


def to_markdown(book: Book, blocks: list[Block], translated: list[str], title: str) -> str:
    lines = [f"# {title}", ""]
    for b, ru in zip(blocks, translated, strict=True):
        lines += [f"## {ru}" if b.kind == "h" else ru, ""]
    return "\n".join(lines)
