"""Глоссарий серии: имена, места, навыки, титулы — один русский вариант на все тома.

Кандидатов находит код (слова с заглавной не в начале предложения, жирные надписи
окон статуса), а модель решает, что из них термин, и даёт русский вариант.
Файл glossary.yaml правится руками — ручная правка всегда побеждает.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from .book import CJK, RUBY_MD, Book
from .llm import LLM, extract_json

CAP_SEQ = re.compile(r"(?<![\w*])([A-Z][\w'’\-]*(?:\s+(?:of|the|de|von|van|no)?\s*[A-Z][\w'’\-]*)*)")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
SENT_START = re.compile(r"(^|[.!?…:;\"“”«»—–\-\(\[]\s*|\n)$")
TITLE_ABBR = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|St|Mt|Sr|Jr)\.\s*$")
COMMON = set("""I I'm I've I'd I'll Im The A An And But Or So If When Then There This That These Those
It It's Its He She We You They His Her Our Your Their Me My Mine Him Us Them What Who Why How Where
Yes No Oh Ah Um Uh Well Hey Okay OK Mr Mrs Ms Sir Lady Lord Miss Master Chapter Prologue Epilogue
Afterword Volume Hello Thank Thanks Please Sorry Good Even Just Still Now Not Of In On At To For With
Maybe Once Since While Before After Should Could Would Am Is Are Was As Great All Some Any""".split())


def norm_gender(g: str | None) -> str:
    g = (g or "").strip().lower()
    return {"male": "m", "м": "m", "муж": "m", "female": "f", "ж": "f", "жен": "f",
            "neuter": "n", "ср": "n"}.get(g, g if g in ("m", "f", "n") else "")


def _is_common(word: str) -> bool:
    w = word.replace("’", "'")
    return w in COMMON or bool(re.fullmatch(r"I'\w+", w))


@dataclass
class Entry:
    en: str
    ru: str
    kind: str = "term"       # person | place | org | skill | item | title | race | monster | term
    gender: str = ""         # m | f | n | "" — для согласования глаголов и прилагательных
    note: str = ""
    first_seen: str = ""
    locked: bool = False     # true — запись правили руками, модель её не трогает


@dataclass
class Glossary:
    path: Path
    entries: dict[str, Entry] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Glossary:
        g = cls(path=path)
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for raw in data.get("entries", []):
                e = Entry(**raw)
                e.gender = norm_gender(e.gender)
                g.entries[e.en] = e
        return g

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        items = sorted(self.entries.values(), key=lambda e: (e.kind, e.en.lower()))
        data = {"entries": [{k: v for k, v in asdict(e).items() if v not in ("", False)} for e in items]}
        header = ("# Глоссарий серии. Правьте ru свободно; поставьте locked: true, чтобы модель\n"
                  "# никогда не меняла запись. Новые термины дописываются при обработке новых томов.\n")
        self.path.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120),
                             encoding="utf-8")

    def slice_for(self, text: str) -> list[Entry]:
        """Записи, чей английский вариант встречается в тексте (по границе слова)."""
        out = []
        plain = RUBY_MD.sub(r"\1", text) if "|" in text else text  # японский: термин без чтений фуриганы
        for e in self.entries.values():
            # Сначала дешёвая проверка подстроки, регулярка — только для совпавших
            # (глоссарий в тысячи записей × тысячи абзацев иначе съедает минуты CPU). Результат тот же.
            # В японском границ слов нет — достаточно подстроки.
            if e.en not in plain:
                continue
            if CJK.search(e.en):
                # однознаковый термин (要 — имя) не считаем внутри составного слова (必要, 要求)
                if len(e.en) == 1 and not re.search(rf"(?<![{KANJI}]){re.escape(e.en)}(?![{KANJI}])", plain):
                    continue
                out.append(e)
            elif re.search(rf"(?<!\w){re.escape(e.en)}(?!\w)", plain):
                out.append(e)
        return out

    @staticmethod
    def render(entries: list[Entry]) -> str:
        lines = []
        for e in sorted(entries, key=lambda x: (-len(x.en), x.en)):
            extra = ", ".join(x for x in (e.kind, {"m": "муж.", "f": "жен.", "n": "ср."}.get(e.gender, ""), e.note) if x)
            lines.append(f"- {e.en} → {e.ru}" + (f" ({extra})" if extra else ""))
        return "\n".join(lines)


def render_compact(entries) -> str:
    """Короткий вид для сборки глоссария: только «en → ru», без заметок (глоссарий растёт с томами)."""
    return "\n".join(f"{e.en} → {e.ru}" for e in sorted(entries, key=lambda x: x.en.lower()))


def find_candidates(book: Book, min_count: int, context_chars: int, known: set[str]) -> list[dict]:
    total: Counter = Counter()
    mid: Counter = Counter()
    ctx: dict[str, str] = {}
    for b in book.blocks:
        plain = b.text.replace("*", "") if b.kind == "p" else b.text
        for m in CAP_SEQ.finditer(plain):
            term = re.sub(r"['’]s$", "", m.group(1).strip(" -'’"))
            words = term.split()
            while words and _is_common(words[0]):
                words = words[1:]
            while words and _is_common(words[-1]):
                words = words[:-1]
            if not words:
                continue
            term = " ".join(words)
            if term in known or term in COMMON or len(term) < 2:
                continue
            total[term] += 1
            before = plain[: m.start()]
            after_title = bool(TITLE_ABBR.search(before[-6:]))  # «Mr. Tubs» — это не начало предложения
            if after_title or not SENT_START.search(before[-3:] if before else "\n"):
                mid[term] += 1
            if term not in ctx:
                s = max(0, m.start() - context_chars // 2)
                ctx[term] = plain[s: s + context_chars].replace("\n", " ")
        for m in BOLD_RE.finditer(b.text):
            term = m.group(1).strip()
            if 2 <= len(term) <= 60 and term not in known:
                total[term] += 1
                mid[term] += 1
                ctx.setdefault(term, b.text[:context_chars].replace("\n", " "))
    out = []
    for term, n in total.items():
        if mid[term] == 0 and " " not in term:
            continue  # только в начале предложения — скорее обычное слово
        if n < min_count and " " not in term and not term.isupper():
            continue
        out.append({"term": term, "count": n, "context": ctx[term]})
    out.sort(key=lambda x: -x["count"])
    return out


KANJI = "\u3400-\u9fff\uf900-\ufaff々"
KATA_RUN = re.compile(r"[\u30a1-\u30fa][\u30a1-\u30fa\u30fc・＝]*[\u30a1-\u30fa\u30fc]")
JA_BRACKETS = re.compile(r"[〈【《〔]([^〈〉【】《》〔〕\n]{1,24})[〉】》〕]")
KATA_READING = re.compile(r"^[\u30a0-\u30ff・＝ー]+$")


def find_candidates_ja(book: Book, min_count: int, context_chars: int, known: set[str]) -> list[dict]:
    """Японские кандидаты: основы с фуриганой (имена, авторские термины), слова катаканой, термины в скобках."""
    readings: dict[str, str] = {}
    texts = []
    for b in book.blocks:
        for m in RUBY_MD.finditer(b.text):
            base, rd = m.group(1).strip(), m.group(2).strip()
            # одиночный иероглиф с обычным чтением — подсказка произношения, не термин
            if base and (len(base) >= 2 or KATA_READING.match(rd)):
                readings.setdefault(base, rd)
        texts.append((b.text, RUBY_MD.sub(r"\1", b.text)))
    total: Counter = Counter()
    ctx: dict[str, str] = {}

    def note(term: str, raw: str, plain: str, pos: int) -> None:
        if term in known or len(term) < 2:
            return
        if term not in ctx:
            s = max(0, pos - context_chars // 3)
            ctx[term] = plain[s: s + context_chars // 2].replace("\n", " ")
    for raw, plain in texts:
        for m in KATA_RUN.finditer(plain):
            t = m.group(0).strip("・＝")
            total[t] += 1
            note(t, raw, plain, m.start())
        for m in JA_BRACKETS.finditer(plain):
            t = m.group(1).strip()
            total[t] += 1
            note(t, raw, plain, m.start())
        for base in readings:
            n = plain.count(base)
            if n:
                total[base] += n
                note(base, raw, plain, plain.find(base))
    out = []
    for term, n in total.items():
        if term in known or term not in ctx:
            continue
        if n < min_count and term not in readings:
            continue
        rd = readings.get(term, "")
        out.append({"term": term + (f" {{{rd}}}" if rd else ""), "key": term, "count": n, "context": ctx[term]})
    out.sort(key=lambda x: -x["count"])
    return out


GLOSSARY_RULES = """Ты составляешь глоссарий для художественного перевода японского ранобе с английского на русский.
Тебе дают кандидатов (слова и сочетания с заглавной буквы) с примером употребления и уже готовый глоссарий серии.

Задача: оставить только настоящие термины — имена персонажей, прозвища, названия мест, стран, организаций,
рас, монстров, навыков, заклинаний, титулов, предметов, надписей системных окон, уникальные понятия мира.
Обычные слова, начала предложений, звукоподражания, английские устойчивые выражения — выбросить.

Правила русских вариантов:
- Японские имена и названия — по системе Поливанова: Satou → Сато, Seiryuu → Сэйрю, Ichirou → Итиро,
  shi → си, chi → ти, tsu → цу, ji → дзи, sha → ся, ou/oo → о, uu → ю/у по смыслу, e → э в начале слога после гласной.
- Европеизированные фэнтези-имена (Zena, Arisa, Mia) — по звучанию, привычно для русского читателя.
- Прозвища, в том числе говорящие (Tubs, Eyesore), — транслитерацией, как имена: «Табс», «Айсор».
  «Mr.» перед прозвищем — «мистер»: Mr. Tubs → «мистер Табс» (отдельная запись глоссария).
- Навыки, заклинания, титулы, надписи окон статуса — переводить по смыслу, кратко и в одном стиле
  (например, "Unit Arrange" → «Расстановка отряда»). Если в оригинале это явная англоязычная игровая надпись
  с японской подачей — всё равно перевод, не транслитерация.
- Почётные обращения (Sir, Lady, -sama) — указывай как отдельные записи только если это часть имени или титула.
- Пол (gender) указывай для персонажей и там, где он нужен для согласования.
- Уже существующие записи глоссария не меняй и не повторяй; новые варианты должны с ними сочетаться.

Ответ — только JSON-массив объектов: {"en": ..., "ru": ..., "kind": ..., "gender": ..., "note": ...}.
kind ∈ person, place, org, skill, item, title, race, monster, term. note — короткая подсказка (кто это), можно пустую."""


def update_glossary(g: Glossary, book: Book, volume_label: str, llm: LLM, cfg_glossary: dict,
                    on_usage=None, rules: str = GLOSSARY_RULES, lang: str = "en") -> list[Entry]:
    known = set(g.entries)
    finder = find_candidates_ja if lang == "ja" else find_candidates
    cands = finder(book, cfg_glossary["min_count"], cfg_glossary["context_chars"], known)
    added: list[Entry] = []
    step = cfg_glossary["max_candidates_per_call"]
    for i in range(0, len(cands), step):
        batch = cands[i: i + step]
        existing = render_compact(g.entries.values()) or "(пусто)"
        user = ("Готовый глоссарий серии:\n" + existing + "\n\nКандидаты (термин | сколько раз | пример):\n"
                + "\n".join(f"{c['term']} | {c['count']} | {c['context']}" for c in batch))
        text, usage = llm.call(rules, "", user)
        if on_usage:
            on_usage(usage)
        for raw in extract_json(text):
            en = (raw.get("src") or raw.get("en") or "").strip()  # поле en — термин оригинала
            ru = (raw.get("ru") or "").strip()
            if not en or not ru or en in g.entries:
                continue
            e = Entry(en=en, ru=ru, kind=raw.get("kind") or "term", gender=norm_gender(raw.get("gender")),
                      note=raw.get("note") or "", first_seen=volume_label)
            g.entries[en] = e
            added.append(e)
    return added
