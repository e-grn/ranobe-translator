"""Чтение EPUB/FB2 в плоский список блоков текста с адресами для обратной сборки.

Инлайн-разметка переводится в лёгкий markdown: курсив → *текст*, жирный → **текст**.
Так модель видит и сохраняет выделение (мысли героя, окна статуса), а при сборке
EPUB разметка восстанавливается.

Фуригана (японский <ruby>) → {база|чтение}: соседние ruby по иероглифу сливаются
({須|す}{崎|ざき} → {須崎|すざき}). Чтение нужно модели для имён и авторских терминов (竜騎士|ドラグナー).
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree

LEAF_BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd",
               "figcaption", "caption", "blockquote", "div", "title", "subtitle", "v", "text-author"}
ITALIC = {"em", "i", "emphasis", "cite"}
BOLD = {"strong", "b"}
HEAD = {"h1", "h2", "h3", "h4", "h5", "h6", "title", "subtitle"}
SKIP_TAGS = {"script", "style", "rt", "rp"}
META_FILE = "__meta__"  # псевдо-файл: заголовок книги в Book.extra
CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uff66-\uff9f]")
RUBY_MD = re.compile(r"\{([^|{}]*)\|([^{}]*)\}")
RUBY_PAIR = re.compile(r"\{([^|{}]+)\|([^{}]+)\}\{([^|{}]+)\|([^{}]+)\}")


@dataclass
class Block:
    file: str      # путь документа внутри архива (EPUB) или "body" (FB2)
    index: int     # номер блока внутри файла
    kind: str      # "h" или "p"
    text: str      # текст с лёгким markdown

    @property
    def uid(self) -> str:
        return f"{self.file}#{self.index}"

    @property
    def words(self) -> int:
        """Объём: слова, а для японского/китайского — знаки (без пробелов и чтений фуриганы)."""
        if CJK.search(self.text):
            return len(re.sub(r"\s", "", RUBY_MD.sub(r"\1", self.text)))
        return len(self.text.split())


@dataclass
class Book:
    path: Path
    fmt: str
    title: str
    blocks: list[Block]
    # Служебное, переводится отдельным куском: заголовок книги и оглавление (nav).
    extra: list[Block] = field(default_factory=list)

    @property
    def words(self) -> int:
        return sum(b.words for b in self.blocks)

    def files(self) -> list[str]:
        seen: list[str] = []
        for b in self.blocks:
            if not seen or seen[-1] != b.file:
                seen.append(b.file)
        return seen


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _ruby_md(el) -> str:
    """<ruby>база<rt>чтение</rt></ruby> (и вариант с <rb>, по иероглифу) → {база|чтение}."""
    base, reading = [el.text or ""], []
    for ch in el:
        name = _local(ch)
        if name == "rt":
            reading.append("".join(ch.itertext()))
        elif name != "rp" and name:
            base.append("".join(ch.itertext()))
        base.append(ch.tail or "")
    b, r = "".join(base).strip(), "".join(reading).strip()
    return f"{{{b}|{r}}}" if b and r else b


def _merge_ruby(text: str) -> str:
    while True:
        new = RUBY_PAIR.sub(r"{\1\3|\2\4}", text)
        if new == text:
            return text
        text = new


def inline_md(el) -> str:
    """Текст элемента с курсивом/жирным в виде markdown, фуригана — {база|чтение}."""
    parts: list[str] = [el.text or ""]
    for ch in el:
        name = _local(ch)
        if name in SKIP_TAGS or not name:
            parts.append(ch.tail or "")
            continue
        inner = "\n" if name == "br" else _ruby_md(ch) if name == "ruby" else inline_md(ch)
        if name in ITALIC and inner.strip():
            inner = f"*{inner.strip()}*"
        elif name in BOLD and inner.strip():
            inner = f"**{inner.strip()}**"
        parts.append(inner)
        parts.append(ch.tail or "")
    text = _merge_ruby("".join(parts))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r" *\n *", "\n", text).strip()


def _is_leaf_block(el) -> bool:
    name = _local(el)
    if name not in LEAF_BLOCKS:
        return False
    for d in el.iterdescendants():
        if _local(d) in LEAF_BLOCKS:
            return False
    return True


def leaf_elements(root) -> list[tuple]:
    """(элемент, текст, вид) для всех текстовых блоков — один и тот же порядок при чтении и сборке."""
    out = []
    for el in root.iter():
        if not _is_leaf_block(el):
            continue
        text = inline_md(el)
        if not text:
            continue
        parent = el.getparent()
        kind = "h" if _local(el) in HEAD or (parent is not None and _local(parent) == "title") else "p"
        out.append((el, text, kind))
    return out


def _blocks_from_tree(root, file: str) -> list[Block]:
    return [Block(file=file, index=n, kind=kind, text=text)
            for n, (_el, text, kind) in enumerate(leaf_elements(root))]


def epub_spine(z: zipfile.ZipFile) -> tuple[str, list[str], str, set[str]]:
    """(путь OPF, список документов spine, заголовок, документы-оглавления)."""
    cont = etree.fromstring(z.read("META-INF/container.xml"))
    opf_path = cont.xpath("//*[local-name()='rootfile']/@full-path")[0]
    base = posixpath.dirname(opf_path)
    opf = etree.fromstring(z.read(opf_path))
    items = {i.get("id"): i for i in opf.xpath("//*[local-name()='item']")}
    spine = []
    for ref in opf.xpath("//*[local-name()='itemref']"):
        item = items[ref.get("idref")]
        spine.append(posixpath.normpath(posixpath.join(base, item.get("href"))))
    nav = {posixpath.normpath(posixpath.join(base, i.get("href"))) for i in items.values()
           if "nav" in (i.get("properties") or "").split()}
    titles = opf.xpath("//*[local-name()='title']/text()")
    return opf_path, spine, (titles[0] if titles else ""), nav


def parse_html(raw: bytes):
    return etree.fromstring(raw, etree.XMLParser(recover=True, resolve_entities=False))


def read_epub(path: Path) -> Book:
    with zipfile.ZipFile(path) as z:
        _, spine, title, nav = epub_spine(z)
        blocks: list[Block] = []
        extra: list[Block] = [Block(file=META_FILE, index=0, kind="h", text=title)] if title else []
        for href in spine + sorted(nav - set(spine)):
            doc = parse_html(z.read(href))
            body = doc.xpath("//*[local-name()='body']")
            if not body:
                continue
            (extra if href in nav else blocks).extend(_blocks_from_tree(body[0], href))
    return Book(path=path, fmt="epub", title=title, blocks=blocks, extra=extra)


def read_fb2(path: Path) -> Book:
    doc = etree.parse(str(path), etree.XMLParser(recover=True, resolve_entities=False))
    root = doc.getroot()
    titles = root.xpath("//*[local-name()='book-title']/text()")
    blocks: list[Block] = []
    for i, body in enumerate(root.xpath("//*[local-name()='body']")):
        blocks.extend(_blocks_from_tree(body, f"body{i}"))
    title = titles[0] if titles else path.stem
    return Book(path=path, fmt="fb2", title=title, blocks=blocks,
                extra=[Block(file=META_FILE, index=0, kind="h", text=title)])


def read_book(path: Path) -> Book:
    ext = path.suffix.lower()
    if ext == ".epub":
        return read_epub(path)
    if ext == ".fb2":
        return read_fb2(path)
    raise ValueError(f"Неподдерживаемый формат оригинала: {path.name}")
