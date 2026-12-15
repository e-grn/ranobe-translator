"""Сканирование папок: серии, тома, парная папка перевода [RU] и что в ней уже есть."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

TAIL_NO = re.compile(r"(?<![\d.])0*(\d{1,3})\s*$")  # «… desu 01.epub» — номер в конце имени
VOL_RE = re.compile(r"(?:volume|vol\.?|том|т\.)\s*0*(\d+)", re.IGNORECASE)
SIDE_RE = re.compile(r"short stor|side stor|рассказ|ss\b|外伝|短編", re.IGNORECASE)
READY_FORMATS = {"epub", "fb2"}


def volume_key(name: str) -> tuple[str, int] | None:
    """(вид, номер) тома по имени файла: ('main', 1) или ('side', 3). None — номер не найден."""
    m = VOL_RE.search(name) or TAIL_NO.search(Path(name).stem)
    if not m:
        return None
    kind = "side" if SIDE_RE.search(name) else "main"
    return kind, int(m.group(1))


def slugify(name: str) -> str:
    s = re.sub(r"\[[^\]]*\]", "", name)
    s = re.sub(r"[^\w]+", "-", s.lower(), flags=re.UNICODE).strip("-")
    return s or "series"


@dataclass
class Volume:
    source: Path
    key: tuple[str, int] | None
    status: str = "todo"  # todo | done | convert | pilot
    existing: list[Path] = field(default_factory=list)

    @property
    def stem(self) -> str:
        return self.source.stem


@dataclass
class Series:
    source_dir: Path
    source_lang: str
    tag: str
    target_dir: Path
    volumes: list[Volume]

    @property
    def name(self) -> str:
        return self.source_dir.name[: -len(self.tag)].strip()

    @property
    def slug(self) -> str:
        return slugify(self.name)

    def todo(self) -> list[Volume]:
        return [v for v in self.volumes if v.status in ("todo", "pilot")]


def _source_tag(dirname: str, cfg: Config) -> tuple[str, str] | None:
    for tag, lang in cfg["languages"]["source_tags"].items():
        if dirname.rstrip().upper().endswith(tag.upper()):
            return tag, lang
    return None


def target_dir_for(source_dir: Path, tag: str, cfg: Config) -> Path:
    base = source_dir.name.rstrip()[: -len(tag)].rstrip()
    return source_dir.parent / f"{base} {cfg['languages']['target_tag']}"


def scan_series(source_dir: Path, cfg: Config) -> Series:
    found = _source_tag(source_dir.name, cfg)
    if not found:
        raise ValueError(f"У папки нет метки языка из config.toml: {source_dir.name}")
    tag, lang = found
    target = target_dir_for(source_dir, tag, cfg)
    exts = {e.lower() for e in cfg["formats"]["source"]}
    sources = sorted(p for p in source_dir.iterdir() if p.is_file() and p.suffix[1:].lower() in exts)

    translated_exts = {e.lower() for e in cfg["formats"]["translated"]}
    pilot = cfg["formats"]["pilot_marker"].lower()
    existing = []
    if target.is_dir():
        existing = [p for p in target.iterdir() if p.is_file() and p.suffix[1:].lower() in translated_exts]

    vols = []
    for src in sources:
        v = Volume(source=src, key=volume_key(src.stem))
        matches = [p for p in existing if p.stem.replace(cfg["formats"]["pilot_marker"], "").strip() == src.stem
                   or (v.key is not None and volume_key(p.stem) == v.key)]
        v.existing = matches
        real = [p for p in matches if pilot not in p.name.lower()]
        if any(p.suffix[1:].lower() in READY_FORMATS for p in real):
            v.status = "done"
        elif real:
            v.status = "convert"
        elif matches:
            v.status = "pilot"
        vols.append(v)
    return Series(source_dir=source_dir, source_lang=lang, tag=tag, target_dir=target, volumes=vols)


def find_series(path: Path, cfg: Config) -> list[Series]:
    """Папка серии сама по себе или папка, внутри которой лежат папки серий."""
    if _source_tag(path.name, cfg):
        return [scan_series(path, cfg)]
    return [scan_series(d, cfg) for d in sorted(path.iterdir()) if d.is_dir() and _source_tag(d.name, cfg)]
