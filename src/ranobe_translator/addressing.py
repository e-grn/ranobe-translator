"""Реестр обращений серии: кто к кому на «ты» или «вы», с какого тома.

Черновик даёт модель по отношениям персонажей, при переводе модель дописывает новые пары
и предлагает смены формы (только при явном поводе в тексте). Записи с locked: true —
решение человека: модель их не меняет, а их правка переводит заново затронутые куски.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from .book import Book
from .glossary import Glossary
from .llm import LLM, extract_json

FORMS = ("ты", "вы")
ADDR_MARK = "<<ADDR>>"
ADDR_LINE = re.compile(r"^\s*-?\s*(.+?)\s*(?:→|->)\s*(.+?)\s*:\s*(ты|вы)\b\s*(?:\|\s*(?:смена\s*:)?\s*(.*))?$",
                       re.IGNORECASE)


def vol_no(label: str) -> int:
    m = re.search(r"(\d+)", label or "")
    return int(m.group(1)) if m else 0


@dataclass
class Address:
    from_: str
    to: str
    form: str
    since: str = ""       # vol05 — действует с этого тома; пусто — с начала
    note: str = ""
    locked: bool = False  # решение человека
    source: str = "model"  # model | user

    def to_yaml(self) -> dict:
        d = {"from": self.from_}
        d.update({k: v for k, v in asdict(self).items() if k != "from_" and v not in ("", False)})
        if d.get("source") == "model":
            d.pop("source")
        return d


@dataclass
class Register:
    path: Path
    items: list[Address] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> Register:
        r = cls(path=path)
        if path.exists():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            for raw in data.get("pairs", []):
                raw = dict(raw)
                raw["from_"] = raw.pop("from")
                r.items.append(Address(**raw))
        return r

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        items = sorted(self.items, key=lambda a: (a.from_, a.to, vol_no(a.since)))
        header = ("# Реестр обращений: кто (from) к кому (to) на «ты» или «вы», since — с какого тома.\n"
                  "# Правьте свободно; locked: true — модель запись не меняет, правка переводит затронутые куски заново.\n")
        self.path.write_text(header + yaml.safe_dump({"pairs": [a.to_yaml() for a in items]},
                                                     allow_unicode=True, sort_keys=False, width=120),
                             encoding="utf-8")

    def current(self, volume: str) -> list[Address]:
        """Действующая запись по каждой паре на заданный том."""
        n = vol_no(volume)
        best: dict[tuple[str, str], Address] = {}
        for a in self.items:
            if vol_no(a.since) <= n:
                key = (a.from_, a.to)
                if key not in best or vol_no(a.since) >= vol_no(best[key].since):
                    best[key] = a
        return list(best.values())

    def render(self, volume: str) -> str:
        lines = [f"- {a.from_} → {a.to}: {a.form}" + (f" ({a.note})" if a.note else "")
                 for a in sorted(self.current(volume), key=lambda a: (a.from_, a.to))]
        return "\n".join(lines) or "(пока пусто)"

    def get(self, frm: str, to: str, volume: str) -> Address | None:
        for a in self.current(volume):
            if a.from_ == frm and a.to == to:
                return a
        return None

    def apply_observed(self, observed: list[dict], volume: str, where: str) -> list[dict]:
        """Новые пары дописываются; смена формы — новой записью с since=том; locked не трогаем.
        Возвращает события для отчёта."""
        events = []
        for o in observed:
            cur = self.get(o["from"], o["to"], volume)
            if cur is None:
                self.items.append(Address(o["from"], o["to"], o["form"], since=volume,
                                          note=o.get("reason") or f"впервые: {where}"))
                events.append({"event": "new", **o, "where": where})
            elif cur.form != o["form"]:
                if cur.locked:
                    events.append({"event": "conflict_locked", **o, "where": where, "register": cur.form})
                elif o.get("reason"):
                    self.items.append(Address(o["from"], o["to"], o["form"], since=volume,
                                              note=f"смена: {o['reason']} ({where})"))
                    events.append({"event": "change", **o, "where": where, "was": cur.form})
                else:
                    events.append({"event": "mismatch", **o, "where": where, "register": cur.form})
        return events

    def deliberate(self) -> list[Address]:
        return [a for a in self.items if a.locked or a.source == "user"]


def person_keys(glossary: Glossary) -> set[str]:
    """Первые слова русских имён персонажей глоссария — по ним отсекаются безымянные статисты."""
    return {e.ru.split()[0].lower() for e in glossary.entries.values() if e.kind == "person" and e.ru.strip()}


def known_pair(frm: str, to: str, keys: set[str]) -> bool:
    def ok(name: str) -> bool:
        words = name.lower().split()
        return bool(words) and (words[0] in keys or (len(words) > 1 and words[1] in keys))
    return ok(frm) and ok(to)


def split_addr_block(text: str) -> tuple[str, list[dict]]:
    """Отделяет служебный блок <<ADDR>> от перевода и разбирает его строки."""
    if ADDR_MARK not in text:
        return text, []
    body, block = text.split(ADDR_MARK, 1)
    out = []
    for line in block.splitlines():
        m = ADDR_LINE.match(line)
        if m:
            out.append({"from": m.group(1).strip(" *«»\""), "to": m.group(2).strip(" *«»\""),
                        "form": m.group(3).lower(), "reason": (m.group(4) or "").strip()})
    return body.rstrip(), out


DRAFT_RULES = """Ты помогаешь переводить японское ранобе с английского на русский и составляешь реестр обращений:
кто из персонажей к кому обращается на «ты», а кто на «вы». В английском это не видно, поэтому решай
по отношениям: статус, возраст, близость, служебная иерархия, вежливые обращения (Sir, Lady, Master, -sama).

Общее правило: незнакомые, слуги и рабы к господину, подчинённые к начальству, простолюдины к знати — «вы»;
друзья, семья, ровесники-сослуживцы, взрослые к детям, старшие по положению к слугам — «ты».
Указывай форму, какой она стоит в этом томе в начале знакомства; если по тексту тома отношения явно
меняются — добавь вторую запись той же пары с полем change_reason (повод смены).

Имена пиши по-русски строго как в глоссарии. Только пары, которые реально разговаривают друг с другом.
Уже существующие записи реестра не повторяй.

Ответ — только JSON-массив: {"from": ..., "to": ..., "form": "ты"|"вы", "note": "кто кому кем приходится",
"change_reason": ""}."""


def dialogue_samples(book: Book, glossary: Glossary, limit_chars: int = 24000) -> str:
    persons = [e.en for e in glossary.entries.values() if e.kind == "person"]
    pat = re.compile("|".join(re.escape(p) for p in sorted(persons, key=len, reverse=True))) if persons else None
    out, size = [], 0
    for i, b in enumerate(book.blocks):
        if b.kind != "p" or not pat or not pat.search(b.text):
            continue
        if not any(q in b.text for q in ("“", "\"", "「")):
            continue
        prev = book.blocks[i - 1].text if i else ""
        piece = (prev[-200:] + " / " + b.text[:400]).replace("\n", " ")
        out.append(piece)
        size += len(piece)
        if size > limit_chars:
            break
    return "\n".join(out)


def update_register(reg: Register, book: Book, glossary: Glossary, volume: str, llm: LLM,
                    on_usage=None, rules: str = DRAFT_RULES) -> int:
    persons = Glossary.render([e for e in glossary.entries.values() if e.kind == "person"])
    user = ("Персонажи (глоссарий):\n" + persons + "\n\nТекущий реестр:\n" + reg.render(volume)
            + "\n\nРеплики из тома " + volume + " (предыдущий абзац / реплика):\n"
            + dialogue_samples(book, glossary))
    text, usage = llm.call(rules, "", user)
    if on_usage:
        on_usage(usage)
    added = 0
    keys = person_keys(glossary)
    for raw in extract_json(text):
        frm, to, form = (raw.get("from") or "").strip(), (raw.get("to") or "").strip(), (raw.get("form") or "").strip().lower()
        if not frm or not to or form not in FORMS or not known_pair(frm, to, keys):
            continue
        reason = (raw.get("change_reason") or "").strip()
        cur = reg.get(frm, to, volume)
        if cur is not None and (cur.form == form or cur.locked or not reason
                                or vol_no(cur.since) == vol_no(volume)):
            continue  # смену внутри тома отметит сам перевод, в нужном месте
        if cur is None and reason:
            continue  # без исходной формы смену не пишем: пара придёт отдельной записью
        reg.items.append(Address(frm, to, form, since=volume,
                                 note=(f"смена: {reason}" if reason and cur else (raw.get("note") or "").strip())))
        added += 1
    return added
