from lxml import etree

from ranobe_translator.book import Block, Book, inline_md
from ranobe_translator.build import _horizontal, _translate_opf
from ranobe_translator.config import load_config
from ranobe_translator.glossary import Entry, Glossary, find_candidates_ja
from ranobe_translator.lang import chunking_for, load_lang
from ranobe_translator.library import volume_key

XH = "http://www.w3.org/1999/xhtml"


def _p(inner: str):
    return etree.fromstring(f'<p xmlns="{XH}">{inner}</p>')


def test_ruby_with_rp_and_merge():
    el = _p("この俺、<ruby>須<rp>(</rp><rt>す</rt><rp>)</rp></ruby><ruby>崎<rp>(</rp><rt>ざき</rt><rp>)</rp></ruby>"
            "<ruby>雪<rp>(</rp><rt>せつ</rt><rp>)</rp></ruby>のことから")
    assert inline_md(el) == "この俺、{須崎雪|すざきせつ}のことから"


def test_ruby_multi_rt_and_gikun():
    assert inline_md(_p("<ruby>暗<rt>くら</rt>闇<rt>やみ</rt></ruby>の中")) == "{暗闇|くらやみ}の中"
    assert inline_md(_p("<ruby>竜騎士<rt>ドラグナー</rt></ruby>")) == "{竜騎士|ドラグナー}"


def test_cjk_units_and_leading_space():
    b = Block(file="f", index=0, kind="p", text=inline_md(_p("　{遠藤|えんどう}とかいうやつだ。")))
    assert not b.text.startswith("　")
    assert b.words == len("遠藤とかいうやつだ。")
    assert Block(file="f", index=1, kind="p", text="Hello brave world").words == 3


def test_glossary_slice_cjk_substring():
    g = Glossary(path=None)
    g.entries["須崎雪"] = Entry(en="須崎雪", ru="Сузаки Сецу", kind="person")
    g.entries["Satou"] = Entry(en="Satou", ru="Сато", kind="person")
    assert [e.en for e in g.slice_for("この俺、{須崎雪|すざきせつ}のことから")] == ["須崎雪"]
    assert [e.en for e in g.slice_for("俺は須崎雪だ")] == ["須崎雪"]


def test_candidates_ja():
    blocks = [Block("f", i, "p", t) for i, t in enumerate([
        "この俺、{須崎雪|すざきせつ}のことから話そう。",
        "須崎雪は〈エクレール〉を救った。",
        "エクレールの王女が{怯|おび}える。{竜騎士|ドラグナー}だ。",
        "須崎雪とエクレール。",
    ])]
    cands = {c["key"]: c for c in find_candidates_ja(Book(None, "epub", "", blocks), 2, 160, set())}
    assert "須崎雪" in cands and "{すざきせつ}" in cands["須崎雪"]["term"]
    assert cands["須崎雪"]["count"] == 3
    assert "エクレール" in cands
    assert "竜騎士" in cands  # чтение катаканой — термин, даже один раз
    assert "怯" not in cands  # одиночный иероглиф с обычным чтением — не термин


def test_volume_key_tail_number():
    assert volume_key("Isekai Shoukan wa Nidome desu 01.epub") == ("main", 1)
    assert volume_key("Seikoku no Dragonar 20.epub") == ("main", 20)
    assert volume_key("Death March - Volume 03.epub") == ("main", 3)


def test_horizontal_and_ltr():
    root = etree.fromstring(f'<html xmlns="{XH}" class="vrtl"><body/></html>')
    _horizontal(root)
    assert root.get("class") == "hltr"
    opf = (b'<package xmlns="http://www.idpf.org/2007/opf"><metadata><meta name="primary-writing-mode"'
           b' content="vertical-rl"/></metadata><spine page-progression-direction="rtl"/></package>')
    out = _translate_opf(opf, "", "ru").decode()
    assert 'page-progression-direction="ltr"' in out and "primary-writing-mode" not in out


def test_lang_pack_ja():
    cfg = load_config()
    lp = load_lang(cfg, "ja")
    assert "{transcription}" not in lp.translate_rules and "{style}" in lp.translate_rules
    assert "Сецу" in lp.translate_rules or "ши" in lp.translate_rules
    assert chunking_for(cfg, "ja")["target_words"] != cfg["chunking"]["target_words"]
    assert load_lang(cfg, "en").glossary_label.startswith("английский")


def test_single_kanji_name_not_inside_compound():
    g = Glossary(path=None)
    g.entries["要"] = Entry(en="要", ru="Канаме", kind="person")
    assert g.slice_for("それは必要だ") == []
    assert [e.en for e in g.slice_for("要は手を払いのける。")] == ["要"]
