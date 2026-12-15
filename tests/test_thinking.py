from pathlib import Path

from ranobe_translator.config import load_config
from ranobe_translator.lang import translate_thinking


def test_thinking_precedence(tmp_path: Path):
    cfg = load_config()
    cfg.raw["models"]["translate_thinking"] = "off"
    cfg.raw["languages"]["ja"]["translate_thinking"] = "default"
    assert translate_thinking(cfg, "en") == "off"
    assert translate_thinking(cfg, "ja") == "default"
    (tmp_path / "series.toml").write_text('title = "X"\ntranslate_thinking = "off"\n', encoding="utf-8")
    assert translate_thinking(cfg, "ja", tmp_path) == "off"
    assert translate_thinking(cfg, "ja", tmp_path / "nope") == "default"
