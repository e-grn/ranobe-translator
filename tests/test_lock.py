import os
import time
from pathlib import Path

from ranobe_translator.config import load_config
from ranobe_translator.library import Series
from ranobe_translator.pipeline import series_busy


def _series(tmp_path: Path) -> tuple:
    cfg = load_config()
    cfg.raw["paths"]["data_dir"] = str(tmp_path)
    s = Series(source_dir=tmp_path / "Test [ENG]", source_lang="en", tag="[ENG]",
               target_dir=tmp_path / "Test [RU]", volumes=[])
    (tmp_path / s.slug).mkdir(parents=True)
    return cfg, s


def test_fresh_lock_blocks(tmp_path: Path):
    cfg, s = _series(tmp_path)
    assert series_busy(cfg, s) == ""
    (tmp_path / s.slug / "run.lock").write_text("123")
    assert series_busy(cfg, s)


def test_stale_lock_ignored(tmp_path: Path):
    cfg, s = _series(tmp_path)
    lock = tmp_path / s.slug / "run.lock"
    lock.write_text("123")
    old = time.time() - 3600
    os.utime(lock, (old, old))
    assert series_busy(cfg, s) == ""
