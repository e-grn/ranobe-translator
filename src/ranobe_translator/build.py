"""Сборка переведённой книги из оригинала: текст блоков заменяется в исходной разметке,
всё остальное (иллюстрации, стили, шрифты, порядок файлов) остаётся как было."""

from __future__ import annotations

import posixpath
import re
import zipfile
from pathlib import Path

from lxml import etree

from .book import META_FILE, RUBY_MD, _local, epub_spine, leaf_elements, parse_html, read_book

MEDIA = {"img", "image", "svg"}
TOKEN = re.compile(r"(\*\*\*.+?\*\*\*|\*\*.+?\*\*|\*.+?\*)", re.DOTALL)


def plain(md: str) -> str:
    return re.sub(r"\*{1,2}", "", md).strip()


def _norm(s: str) -> str:
    return " ".join(plain(s).split()).lower()


def _child(parent, ns: str | None, tag: str, text: str):
    el = etree.SubElement(parent, f"{{{ns}}}{tag}" if ns else tag)
    el.text = text
    return el


def _append_text(el, text: str) -> None:
    if len(el):
        last = el[-1]
        last.tail = (last.tail or "") + text
    else:
        el.text = (el.text or "") + text


def fill_inline(el, md: str, fmt: str) -> None:
    """Пишет в el текст с *курсивом* и **жирным**; переводы строк — <br/> (в FB2 — пробел)."""
    ns = etree.QName(el).namespace
    italic, bold = ("emphasis", "strong") if fmt == "fb2" else ("em", "strong")
    for part in TOKEN.split(md):
        if not part:
            continue
        if part.startswith("***") and part.endswith("***") and len(part) > 6:
            fill_inline(_child(_child(el, ns, bold, None), ns, italic, None), part[3:-3], fmt)
        elif part.startswith("**") and part.endswith("**") and len(part) > 4:
            fill_inline(_child(el, ns, bold, None), part[2:-2], fmt)  # внутри жирного может быть курсив
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            fill_inline(_child(el, ns, italic, None), part[1:-1], fmt)
        else:
            lines = part.split("\n")
            for i, line in enumerate(lines):
                if i:
                    if fmt == "fb2":
                        _append_text(el, " ")
                    else:
                        el.append(etree.Element(f"{{{ns}}}br" if ns else "br"))
                _append_text(el, line)


def replace_block(el, md: str, fmt: str) -> None:
    media = [d for d in el.iterdescendants() if _local(d) in MEDIA]
    links = [d for d in el.iterdescendants() if _local(d) == "a"]
    # Пункт оглавления: весь текст внутри одной ссылки — меняем текст ссылки, ссылку сохраняем.
    if len(links) == 1 and " ".join("".join(links[0].itertext()).split()) == " ".join("".join(el.itertext()).split()):
        a = links[0]
        for ch in list(a):
            a.remove(ch)
        a.text = plain(md)
        return
    for m in media:
        m.getparent().remove(m)
    for ch in list(el):
        el.remove(ch)
    el.text = None
    fill_inline(el, md, fmt)
    for m in media:
        m.tail = None
        el.append(m)


def _set_lang(root, lang: str) -> None:
    root.set("lang", lang)
    root.set("{http://www.w3.org/XML/1998/namespace}lang", lang)


def build_epub(src: Path, dst: Path, translations: dict[str, str], lang: str = "ru") -> None:
    """translations: uid блока ('OEBPS/chapter001.xhtml#12' или '__meta__#0') → перевод (markdown)."""
    by_file: dict[str, dict[int, str]] = {}
    for uid, ru in translations.items():
        f, i = uid.rsplit("#", 1)
        by_file.setdefault(f, {})[int(i)] = ru
    title_ru = plain(translations.get(f"{META_FILE}#0", ""))
    toc_map: dict[str, str] = {}
    book = read_book(src)
    for b in book.blocks + book.extra:
        if b.uid in translations:
            toc_map[_norm(RUBY_MD.sub(r"\1", b.text))] = plain(translations[b.uid])

    with zipfile.ZipFile(src) as zin:
        opf_path, spine, _title, nav = epub_spine(zin)
        docs = set(spine) | nav
        opf = etree.fromstring(zin.read(opf_path))
        ncx = {posixpath.normpath(posixpath.join(posixpath.dirname(opf_path), i.get("href")))
               for i in opf.xpath("//*[local-name()='item']")
               if i.get("media-type") == "application/x-dtbncx+xml"}
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".part")
        with zipfile.ZipFile(tmp, "w") as zout:
            names = zin.namelist()
            if "mimetype" in names:
                zout.writestr(zipfile.ZipInfo("mimetype"), zin.read("mimetype"), compress_type=zipfile.ZIP_STORED)
            for name in names:
                if name == "mimetype":
                    continue
                data = zin.read(name)
                if name in docs:
                    data = _translate_xhtml(data, by_file.get(name, {}), lang)
                elif name == opf_path:
                    data = _translate_opf(data, title_ru, lang)
                elif name in ncx:
                    data = _translate_ncx(data, toc_map, title_ru)
                zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
        tmp.replace(dst)


VERTICAL = {"vrtl", "vltr"}  # классы вертикального письма (шаблон 電書協); русский текст — горизонтально


def _horizontal(root) -> None:
    cls = (root.get("class") or "").split()
    if VERTICAL & set(cls):
        root.set("class", " ".join("hltr" if c in VERTICAL else c for c in cls))


def _translate_xhtml(data: bytes, tr: dict[int, str], lang: str) -> bytes:
    root = parse_html(data)
    _set_lang(root, lang)
    _horizontal(root)
    body = root.xpath("//*[local-name()='body']")
    if body and tr:
        for n, (el, _text, _kind) in enumerate(leaf_elements(body[0])):
            if n in tr and tr[n]:
                replace_block(el, tr[n], "epub")
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="utf-8")


def _translate_opf(data: bytes, title_ru: str, lang: str) -> bytes:
    root = etree.fromstring(data)
    for el in root.xpath("//*[local-name()='language']"):
        el.text = lang
    for sp in root.xpath("//*[local-name()='spine'][@page-progression-direction='rtl']"):
        sp.set("page-progression-direction", "ltr")  # японские книги листаются справа налево
    for m in root.xpath("//*[local-name()='meta'][@name='primary-writing-mode']"):
        m.getparent().remove(m)
    if title_ru:
        titles = root.xpath("//*[local-name()='metadata']/*[local-name()='title']")
        if titles:
            titles[0].text = title_ru
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="utf-8")


def _translate_ncx(data: bytes, toc_map: dict[str, str], title_ru: str) -> bytes:
    root = etree.fromstring(data)
    for el in root.xpath("//*[local-name()='navLabel' or local-name()='docTitle']/*[local-name()='text']"):
        key = _norm(el.text or "")
        if key in toc_map:
            el.text = toc_map[key]
        elif _local(el.getparent()) == "docTitle" and title_ru:
            el.text = title_ru
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="utf-8")


def build_fb2(src: Path, dst: Path, translations: dict[str, str], lang: str = "ru") -> None:
    tree = etree.parse(str(src), etree.XMLParser(recover=True, resolve_entities=False))
    root = tree.getroot()
    for i, body in enumerate(root.xpath("//*[local-name()='body']")):
        for n, (el, _text, _kind) in enumerate(leaf_elements(body)):
            ru = translations.get(f"body{i}#{n}")
            if ru:
                replace_block(el, ru, "fb2")
    title_ru = plain(translations.get(f"{META_FILE}#0", ""))
    for el in root.xpath("//*[local-name()='title-info']/*[local-name()='book-title']"):
        if title_ru:
            el.text = title_ru
    for el in root.xpath("//*[local-name()='title-info']/*[local-name()='lang']"):
        el.text = lang
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    tree.write(str(tmp), xml_declaration=True, encoding="utf-8")
    tmp.replace(dst)


def verify(dst: Path, expected_blocks: int) -> list[str]:
    """Перечитывает собранную книгу: число блоков, служебные метки, непереведённые места."""
    problems = []
    book = read_book(dst)
    if len(book.blocks) != expected_blocks:
        problems.append(f"блоков {len(book.blocks)} вместо {expected_blocks}")
    text = "\n".join(b.text for b in book.blocks)
    if re.search(r"<<\d+>>|<<ADDR>>", text):
        problems.append("в тексте остались служебные метки")
    n = text.count("[НЕ ПЕРЕВЕДЕНО]")
    if n:
        problems.append(f"непереведённых абзацев: {n}")
    latin = sum(1 for b in book.blocks if b.words > 8 and not re.search(r"[а-яё]", b.text.lower()))
    if latin:
        problems.append(f"абзацев без кириллицы (длиннее 8 слов): {latin}")
    return problems
