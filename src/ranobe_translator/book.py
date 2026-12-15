"""Чтение EPUB/FB2 в плоский список блоков текста с адресами для обратной сборки.

Инлайн-разметка переводится в лёгкий markdown: курсив → *текст*, жирный → **текст**.
Так модель видит и сохраняет выделение (мысли героя, окна статуса), а при сборке
EPUB разметка восстанавливается.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from lxml import etree

LEAF_BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd",
               "figcaption", "caption", "blockquote", "div", "title", "subtitle", "v", "text-author"}
ITALIC = {"em", "i", "emphasis", "cite"}
BOLD = {"strong", "b"}
HEAD = {"h1", "h2", "h3", "h4", "h5", "h6", "title", "subtitle"}
SKIP_TAGS = {"script", "style", "rt", "rp"}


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
        return len(self.text.split())


@dataclass
class Book:
    path: Path
    fmt: str
    title: str
    blocks: list[Block]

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


def inline_md(el) -> str:
    """Текст элемента с курсивом/жирным в виде markdown."""
    parts: list[str] = [el.text or ""]
    for ch in el:
        name = _local(ch)
        if name in SKIP_TAGS or not name:
            parts.append(ch.tail or "")
            continue
        inner = "\n" if name == "br" else inline_md(ch)
        if name in ITALIC and inner.strip():
            inner = f"*{inner.strip()}*"
        elif name in BOLD and inner.strip():
            inner = f"**{inner.strip()}**"
        parts.append(inner)
        parts.append(ch.tail or "")
    text = "".join(parts)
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


def _blocks_from_tree(root, file: str) -> list[Block]:
    out: list[Block] = []
    n = 0
    for el in root.iter():
        if not _is_leaf_block(el):
            continue
        text = inline_md(el)
        if not text:
            continue
        kind = "h" if _local(el) in HEAD or _local(el.getparent()) == "title" else "p"
        out.append(Block(file=file, index=n, kind=kind, text=text))
        n += 1
    return out


def epub_spine(z: zipfile.ZipFile) -> tuple[str, list[str], str, set[str]]:
    """(путь OPF, список документов spine, заголовок, документы-оглавления)."""
    cont = etree.fromstring(z.read("META-INF/container.xml"))
    opf_path = cont.xpath("//*[local-name()='rootfile']/@full-path")[0]
    base = posixpath.dirname(opf_path)
    opf = etree.fromstring(z.read(opf_path))
    items = {i.get("id"): i for i in opf.xpath("//*[local-name()='item']")}
    spine = []
    nav = set()
    for ref in opf.xpath("//*[local-name()='itemref']"):
        item = items[ref.get("idref")]
        href = posixpath.normpath(posixpath.join(base, item.get("href")))
        spine.append(href)
        if "nav" in (item.get("properties") or ""):
            nav.add(href)
    titles = opf.xpath("//*[local-name()='title']/text()")
    return opf_path, spine, (titles[0] if titles else ""), nav


def parse_html(raw: bytes):
    return etree.fromstring(raw, etree.XMLParser(recover=True, resolve_entities=False))


def read_epub(path: Path) -> Book:
    with zipfile.ZipFile(path) as z:
        _, spine, title, nav = epub_spine(z)
        blocks: list[Block] = []
        for href in spine:
            if href in nav:
                continue
            doc = parse_html(z.read(href))
            body = doc.xpath("//*[local-name()='body']")
            if body:
                blocks.extend(_blocks_from_tree(body[0], href))
    return Book(path=path, fmt="epub", title=title, blocks=blocks)


def read_fb2(path: Path) -> Book:
    doc = etree.parse(str(path), etree.XMLParser(recover=True, resolve_entities=False))
    root = doc.getroot()
    titles = root.xpath("//*[local-name()='book-title']/text()")
    blocks: list[Block] = []
    for i, body in enumerate(root.xpath("//*[local-name()='body']")):
        blocks.extend(_blocks_from_tree(body, f"body{i}"))
    return Book(path=path, fmt="fb2", title=(titles[0] if titles else path.stem), blocks=blocks)


def read_book(path: Path) -> Book:
    ext = path.suffix.lower()
    if ext == ".epub":
        return read_epub(path)
    if ext == ".fb2":
        return read_fb2(path)
    raise ValueError(f"Неподдерживаемый формат оригинала: {path.name}")
