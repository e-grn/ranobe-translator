from pathlib import Path

from ranobe_translator.book import read_book
from ranobe_translator.build import build_fb2, verify

FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
 <description><title-info><book-title>Test Book</book-title><lang>en</lang></title-info></description>
 <body>
  <section><title><p>Chapter One</p></title>
   <p>He said <emphasis>maybe</emphasis>, then <strong>Level Up</strong>.</p>
   <p>Second paragraph.</p>
  </section>
 </body>
</FictionBook>
"""


def test_fb2_roundtrip(tmp_path: Path):
    src = tmp_path / "book.fb2"
    src.write_text(FB2, encoding="utf-8")
    book = read_book(src)
    assert [b.text for b in book.blocks] == ["Chapter One", "He said *maybe*, then **Level Up**.", "Second paragraph."]
    tr = {"__meta__#0": "Тестовая книга", "body0#0": "Глава первая",
          "body0#1": "Он сказал *может быть*, затем ***Новый уровень***.", "body0#2": "Второй абзац."}
    dst = tmp_path / "out.fb2"
    build_fb2(src, dst, tr)
    out = read_book(dst)
    assert out.title == "Тестовая книга"
    assert out.blocks[1].text == "Он сказал *может быть*, затем ***Новый уровень***."
    assert verify(dst, 3) == []
    assert "<lang>ru</lang>" in dst.read_text(encoding="utf-8")
