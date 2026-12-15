"""Перевод тома кусками: глоссарий и стиль в кэшируемом системном промпте, хвост
предыдущего перевода — для связности, абзацы с номерами — чтобы ничего не потерять."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .addressing import Register, known_pair, person_keys, split_addr_block, vol_no
from .book import Block, Book
from .glossary import Glossary
from .llm import LLM
from .store import Store, text_hash

MARK_RE = re.compile(r"^<<(\d+)>>[ \t]*", re.MULTILINE)
CYR = re.compile(r"[а-яё]", re.IGNORECASE)
JA_CHARS = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


def shift_signals(blocks: list[Block], got: dict[int, str], glossary: Glossary) -> int:
    """Признаки сдвига меток: имя персонажа есть в оригинале абзаца N+1, но в переводе N+1 его нет,
    а в переводе N оно есть, хотя в оригинале N его нет, — модель «съехала» на абзац."""
    names = []
    for i, b in enumerate(blocks, 1):
        names.append({_ru_stem(e.ru) for e in glossary.slice_for(b.text) if e.kind == "person"} - {""})
    n, k = len(blocks), 0
    for j in range(1, n):
        cur, nxt = got.get(j, "").lower(), got.get(j + 1, "").lower()
        for stem in names[j] - names[j - 1]:  # имя есть в оригинале j+1 и нет в оригинале j
            if stem in cur and stem not in nxt:
                k += 1
                break
    return k


def untranslated(src: Block, ru: str) -> bool:
    """Абзац вернулся без перевода: нет кириллицы или (японский) японских знаков больше трети ответа.
    Без обдумывания модель иногда «переписывает» японский текст, заменив только имена из глоссария."""
    if src.words <= 8:
        return False
    if not CYR.search(ru):
        return True
    ja = len(JA_CHARS.findall(ru))
    return ja > 0 and ja > len(CYR.findall(ru)) / 2

RULES = """Ты — литературный переводчик японского ранобе с английского на русский. Переводишь книгу
для русскоязычного читателя: живой, естественный русский язык художественной прозы, без кальки
с английского синтаксиса, без канцелярита.

Жёсткие правила:
1. Переводи всё полностью: без пропусков, пересказа, сокращений и примечаний переводчика.
2. Вход — абзацы с метками <<N>>. Выход — те же метки, в том же порядке, по одному переводу на метку.
   Никакого текста вне меток, кроме служебного блока <<ADDR>> из правила 5.
3. Имена, места, навыки, титулы и прочие термины — строго по глоссарию ниже; склоняй их по правилам
   русского языка. Термин, которого нет в глоссарии, переводи по тем же правилам (японские имена —
   по Поливанову) и держи единообразно.
4. Сохраняй разметку: *курсив* и **жирный** там же, где они в оригинале. Строки окон статуса
   (обычно начинаются с ">" или выделены жирным) оставляй отдельными строками в том же виде.
5. Обращение на «ты»/«вы»: для пар из реестра обращений (он дан отдельно) — строго указанная форма.
   Для пары, которой нет в реестре, выбери форму по отношениям персонажей и общему правилу стиля.
   Форму пары из реестра меняй, только если в этом фрагменте есть явный повод (предложили перейти
   на «ты», признание, резкая смена отношений) — и только с места этого повода.
   После последнего абзаца, если есть что сообщить, добавь блок:
   <<ADDR>>
   Кто → Кому: ты|вы — для каждой пары, впервые заговорившей в этом фрагменте и отсутствующей в реестре;
   Кто → Кому: ты|вы | смена: <повод> — если форма пары из реестра сменилась.
   Имена — по-русски, как в глоссарии. Если сообщить нечего, блок не пиши.
6. Звукоподражания и междометия передавай русскими средствами, а не транслитерацией.

Правила стиля этой серии:
{style}

Глоссарий и реестр обращений даны отдельно: в них только то, что встречается в этом фрагменте."""

DEFAULT_STYLE = """- Прямая речь — по русской книжной норме, через тире с новой строки:
  — Текст реплики, — сказал он.
  Мысли героя — курсивом, без кавычек.
- Японские именные суффиксы (-san, -sama, -kun, -chan, -dono) не сохранять: передавать обращением
  («господин», «госпожа») или опускать, если по-русски это звучит естественно.
- Обращения вне реестра: незнакомые, слуги и рабы к господину, подчинённые к начальству, простолюдины
  к знати — «вы»; друзья, семья, ровесники и сослуживцы, взрослые к детям — «ты».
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


def vol_label(volume: str) -> str:
    """'vol01/a/b' → 'vol01' (для реестра обращений)."""
    return volume.split("/", 1)[0]


def parse_marked(text: str, n: int) -> dict[int, str]:
    parts = MARK_RE.split(text)
    out: dict[int, str] = {}
    for i in range(1, len(parts) - 1, 2):
        k = int(parts[i])
        if 1 <= k <= n:
            out[k] = parts[i + 1].strip()
    return out


def style_text(style_path: Path, default: str = DEFAULT_STYLE) -> str:
    if not style_path.exists():
        style_path.parent.mkdir(parents=True, exist_ok=True)
        style_path.write_text("# Правила стиля серии (вставляются в промпт как есть)\n\n" + default + "\n",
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
    register: Register | None = None
    rules: str = RULES                           # шаблон системного промпта языка ({style})
    glossary_label: str = "английский → русский"
    task_line: str = "Переведи {n} абзацев:"     # строка задания перед абзацами
    llm_retry: LLM | None = None                 # для повторов: модель с обдумыванием (надёжнее)
    redo_share: float = 0.3                      # доля непереведённых абзацев, при которой кусок — заново
    shift_redo: int = 0                          # столько признаков сдвига меток — кусок заново (0 — не проверять)
    redos: list[str] = field(default_factory=list)  # куски, переведённые заново: «том#кусок: причина»
    events: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def system_static(self) -> str:
        """Правила и стиль — одинаковы для всех кусков серии, кэшируются."""
        return self.rules.replace("{style}", self.style)

    def system_dynamic(self, volume: str, text: str = "") -> str:
        """Глоссарий и реестр обращений — только то, что встречается в тексте куска (и в хвосте контекста)."""
        entries = self.glossary.slice_for(text) if text else []
        parts = [f"Глоссарий ({self.glossary_label}):\n" + (Glossary.render(entries) or "(в этом фрагменте терминов нет)")]
        if self.register is not None:
            present = {e.ru.split()[0].lower() for e in entries if e.kind == "person"}
            pairs = [a for a in self.register.current(volume)
                     if a.from_.split()[0].lower() in present and a.to.split()[0].lower() in present]
            lines = "\n".join(f"- {a.from_} → {a.to}: {a.form}" + (f" ({a.note})" if a.note else "")
                              for a in sorted(pairs, key=lambda a: (a.from_, a.to)))
            parts.append("Реестр обращений (кто → к кому: форма) для персонажей этого фрагмента:\n"
                         + (lines or "(пар нет — решай по общему правилу)"))
        return "\n\n".join(parts)

    def _deliberate_for(self, src: str, volume: str) -> str:
        """Ручные/закреплённые записи реестра для пар, чьи оба участника есть в куске."""
        if self.register is None:
            return ""
        present = {e.ru.split()[0].lower() for e in self.glossary.slice_for(src) if e.kind == "person"}
        keep = [a for a in self.register.deliberate()
                if a.from_.split()[0].lower() in present and a.to.split()[0].lower() in present
                and vol_no(a.since) <= vol_no(volume)]
        return "\n".join(f"{a.from_}>{a.to}:{a.form}@{a.since}" for a in sorted(keep, key=lambda a: (a.from_, a.to, a.since)))

    def key(self, volume: str, chunk: Chunk) -> str:
        """Ключ кэша: текст куска + стиль + только встречающиеся в нём записи глоссария
        + ручные записи реестра обращений для присутствующих персонажей. Правка одного имени или
        одной пары переводит заново лишь затронутые куски; автодописывание реестра кэш не сбивает."""
        src = chunk.source_text()
        relevant = Glossary.render(self.glossary.slice_for(src))
        return text_hash(src + "\n" + self.style + "\n" + relevant + "\n" + self._deliberate_for(src, volume))

    def cached(self, volume: str, chunk: Chunk, h: str) -> list[str] | None:
        res = self.store.get_chunk(volume, chunk.no, h)
        if res is None:
            return None
        got = parse_marked(res, len(chunk.blocks))
        return [got.get(i + 1, "") for i in range(len(chunk.blocks))]

    def params(self, volume: str, chunk: Chunk, prev: list[str], lead: str = "") -> dict:
        context = ""
        if prev:
            context = ("Конец предыдущего фрагмента (уже переведён, только для связности, не переводить):\n"
                       + "\n\n".join(prev[-self.context_paragraphs:]) + "\n\n")
        elif lead:  # начало параллельного потока: перевода предыдущей части ещё нет — даём оригинал
            context = ("Конец предыдущего фрагмента в оригинале (переводится отдельно, только для связности,"
                       " не переводить):\n" + lead + "\n\n")
        user = context + self.task_line.format(n=len(chunk.blocks)) + "\n\n" + chunk.source_text()
        return self.llm.params(self.system_static(), self.system_dynamic(volume, chunk.source_text()), user)

    def translate_chunk(self, volume: str, chunk: Chunk, prev: list[str], lead: str = "") -> list[str]:
        """Обычный (синхронный) перевод куска; готовый ответ из Batch API берётся из store.raw."""
        h = self.key(volume, chunk)
        done = self.cached(volume, chunk, h)
        if done is not None:
            return done
        raw = self.store.get_raw(h)
        if raw is None:
            p = self.params(volume, chunk, prev, lead)
            sys_static, sys_dyn = p["system"][0]["text"], (p["system"][1]["text"] if len(p["system"]) > 1 else "")
            text, usage = self.llm.call(sys_static, sys_dyn, p["messages"][0]["content"])
        else:
            text, usage = raw
        return self.finish(volume, chunk, h, text, usage, prev)

    def finish(self, volume: str, chunk: Chunk, h: str, text: str, usage: dict, prev: list[str]) -> list[str]:
        """Разбор ответа: блок обращений, метки абзацев, дозапрос пропусков, сохранение в кэш."""
        n = len(chunk.blocks)
        text, observed = split_addr_block(text)
        keys = person_keys(self.glossary)
        observed = [o for o in observed if known_pair(o["from"], o["to"], keys)]
        if observed and self.register is not None:
            where = f"{volume}, кусок {chunk.no + 1}"
            with self._lock:  # реестр общий для параллельных потоков тома
                self.events.extend(self.register.apply_observed(observed, vol_label(volume), where))
                self.register.save()
        got = parse_marked(text, n)
        # Абзац, который модель вернула без перевода, — как пропущенный.
        for i in range(1, n + 1):
            if i in got and untranslated(chunk.blocks[i - 1], got[i]):
                del got[i]
        missing = [i for i in range(1, n + 1) if i not in got]
        retry_llm = self.llm_retry or self.llm
        shifted = shift_signals(chunk.blocks, got, self.glossary) if self.shift_redo else 0
        if usage.get("stop") != "max_tokens" and (len(missing) > max(2, n * self.redo_share)
                                                   or shifted >= self.shift_redo > 0):
            # Кусок в целом не переведён или съехали метки — заново целиком, моделью для повторов.
            with self._lock:
                self.redos.append(f"{volume}#{chunk.no + 1}: " + (f"сдвиг меток ({shifted})" if shifted
                                                                  else f"без перевода {len(missing)} из {n}"))
            p = self.params(volume, chunk, prev)
            text2, usage2 = retry_llm.call(p["system"][0]["text"], p["system"][1]["text"], p["messages"][0]["content"])
            got2 = parse_marked(split_addr_block(text2)[0], n)
            for i in list(got2):
                if untranslated(chunk.blocks[i - 1], got2[i]):
                    del got2[i]
            if shifted:  # при сдвиге первый ответ негоден целиком — берём второй, дыры заполнит дозапрос
                got = {}
            got.update(got2)
            usage = {**{k: usage.get(k, 0) + usage2.get(k, 0) for k in ("in", "out", "cache_read")},
                     "stop": usage2.get("stop"), "batch": usage.get("batch")}
            text = "\n\n".join(f"<<{i}>> {got[i]}" for i in sorted(got))
            missing = [i for i in range(1, n + 1) if i not in got]
        if missing and usage.get("stop") != "max_tokens":
            retry = (f"В прошлом ответе пропущены метки {missing}. Переведи ТОЛЬКО эти абзацы, с теми же метками:\n\n"
                     + "\n\n".join(f"<<{i}>> {chunk.blocks[i - 1].text}" for i in missing))
            text2, usage2 = retry_llm.call(self.system_static(), self.system_dynamic(volume, retry), retry)
            got.update(parse_marked(split_addr_block(text2)[0], n))
            usage = {**{k: usage.get(k, 0) + usage2.get(k, 0) for k in ("in", "out", "cache_read")},
                     "stop": usage.get("stop"), "batch": usage.get("batch")}
            text = "\n\n".join(f"<<{i}>> {got[i]}" for i in sorted(got))
        if usage.get("stop") == "max_tokens" and len(chunk.blocks) > 1:
            half = len(chunk.blocks) // 2
            a = self.translate_chunk(volume + "/a", Chunk(chunk.no, chunk.blocks[:half]), prev)
            b = self.translate_chunk(volume + "/b", Chunk(chunk.no, chunk.blocks[half:]), prev + a)
            return a + b
        usage["thinking_mode"] = self.llm.thinking  # для замеров прогноза по режиму обдумывания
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
