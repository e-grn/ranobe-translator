from pathlib import Path

from lxml import etree

from ranobe_translator.book import Block, inline_md
from ranobe_translator.config import load_config
from ranobe_translator.library import target_dir_for, volume_key
from ranobe_translator.translate import make_chunks, parse_marked


def test_volume_key():
    assert volume_key("Death March to the Parallel World Rhapsody - Volume 01") == ("main", 1)
    assert volume_key("Full Metal Panic! Short Stories - Volume 03") == ("side", 3)
    assert volume_key("Марш смерти - Том 12") == ("main", 12)
    assert volume_key("Cover") is None


def test_target_dir():
    cfg = load_config()
    src = Path("C:/R/Death March kara Hajimaru Isekai Kyousoukyoku [Light Novel] [ENG]")
    assert target_dir_for(src, "[ENG]", cfg).name == "Death March kara Hajimaru Isekai Kyousoukyoku [Light Novel] [RU]"


def test_inline_md():
    el = etree.fromstring("<p>He said <em>maybe</em>, then <strong>Level Up</strong>.</p>")
    assert inline_md(el) == "He said *maybe*, then **Level Up**."


def test_parse_marked():
    got = parse_marked("<<1>> Первый\n\n<<2>> Второй\nстрока", 2)
    assert got == {1: "Первый", 2: "Второй\nстрока"}


def test_chunks_respect_size():
    blocks = [Block(file=f"f{i // 10}", index=i, kind="p", text="word " * 100) for i in range(60)]
    chunks = make_chunks(blocks, target=1000, maxw=1500)
    assert sum(len(c.blocks) for c in chunks) == 60
    assert all(c.words <= 1500 for c in chunks)
