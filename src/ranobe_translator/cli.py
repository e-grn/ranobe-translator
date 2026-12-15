"""Командная строка (ядро для будущего GUI).

  ranobe scan  <папка>                          — серии, тома, статусы, прогноз стоимости
  ranobe glossary <папка серии> [--volumes 1,2] — собрать/дополнить глоссарий
  ranobe pilot <папка серии> --volume 1 --words 12000 — пилот: начало тома → .md в папке [RU]
  ranobe translate <папка серии> [--volumes 1,2] [--mode sync|batch] [--yes]
                                                — полный перевод новых томов и сборка EPUB/FB2 в [RU]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .addressing import Register, update_register
from .book import read_book
from .config import api_key_present, load_config
from .cost import estimate
from .glossary import Glossary, update_glossary
from .lang import translate_thinking, unit_name
from .library import Series, find_series, scan_series
from .llm import LLM
from .pipeline import Pipeline, series_paths
from .store import Store
from .translate import check_terms, to_markdown


def cmd_translate(args, cfg) -> None:
    _need_key()
    s = scan_series(Path(args.path), cfg)
    if s.source_lang not in cfg["languages"].get("supported_sources", ["en"]):
        raise SystemExit(f"Исходный язык «{s.source_lang}» пока не поддерживается (японский — этап 5 в ROADMAP).")
    if args.volumes:
        wanted = {int(x) for x in args.volumes.split(",")}
        kind = "side" if args.side else "main"
        vols = [v for v in s.volumes if v.key and v.key[0] == kind and v.key[1] in wanted]
    else:
        vols = s.todo()
    if not vols:
        print("Нечего переводить: все тома уже есть в папке перевода.")
        return
    store = Store(series_paths(cfg, s)["cache"])
    model = cfg["models"]["translate"]
    words = sum(read_book(v.source).words for v in vols)
    est = estimate(words, cfg, model, store, lang=s.source_lang,
                   thinking=translate_thinking(cfg, s.source_lang, series_paths(cfg, s)["dir"]))
    price = est.usd_batch if args.mode == "batch" else est.usd
    print(f"{s.name}: томов {len(vols)}, {words} слов · {model} · режим {args.mode}")
    print(f"прогноз ≈ ${price:.2f} (за том ≈ ${price / len(vols):.2f}); коэффициенты: {est.source}")
    if not args.yes and not args.max_chunks:
        if input("Запускаем? [y/N] ").strip().lower() not in ("y", "yes", "д", "да"):
            print("Отменено.")
            return
    try:
        Pipeline(cfg, s, log=lambda m: print(m, flush=True)).run(vols, args.mode, args.max_chunks or None)
    except RuntimeError as e:
        raise SystemExit(str(e)) from e


def cmd_build(args, cfg) -> None:
    s = scan_series(Path(args.path), cfg)
    wanted = {int(x) for x in args.volumes.split(",")} if args.volumes else None
    kind = "side" if args.side else "main"
    vols = [v for v in s.volumes if v.key and v.key[0] == kind and (wanted is None or v.key[1] in wanted)]
    if wanted is None:
        vols = [v for v in vols if v.status == "done"]
    try:
        Pipeline(cfg, s, log=lambda m: print(m, flush=True)).rebuild(vols)
    except RuntimeError as e:
        raise SystemExit(str(e)) from e


def _draft_register(reg: Register, book, g: Glossary, label: str, cfg, store: Store) -> None:
    llm = LLM(cfg["models"]["glossary"], cfg["models"]["max_output_tokens"])
    n = update_register(reg, book, g, label, llm,
                        on_usage=lambda u: store.log_usage("addressing", llm.model, u, book.words))
    reg.save()
    print(f"реестр обращений {label}: +{n} пар (всего записей {len(reg.items)})")


def _write_events(p: dict, label: str, events: list[dict]) -> None:
    if not events:
        return
    p["reports"].mkdir(parents=True, exist_ok=True)
    rep = p["reports"] / f"{label}-addressing.json"
    rep.write_text(json.dumps(events, ensure_ascii=False, indent=1), encoding="utf-8")
    kinds = {k: sum(1 for e in events if e["event"] == k) for k in ("new", "change", "mismatch", "conflict_locked")}
    print(f"обращения: новых пар {kinds['new']}, смен {kinds['change']}, расхождений {kinds['mismatch']},"
          f" конфликтов с закреплёнными {kinds['conflict_locked']} → {rep}")


def cmd_scan(args, cfg) -> None:
    model = cfg["models"]["translate"]
    for s in find_series(Path(args.path), cfg):
        p = series_paths(cfg, s)
        store = Store(p["cache"]) if p["cache"].exists() else None
        print(f"\n== {s.name}  [{s.source_lang}→{cfg['languages']['target_lang']}]")
        print(f"   перевод: {s.target_dir}  (папка {'есть' if s.target_dir.exists() else 'будет создана'})")
        total_words = 0
        todo_words = 0
        for v in s.volumes:
            w = read_book(v.source).words
            total_words += w
            if v.status in ("todo", "pilot"):
                todo_words += w
            print(f"   {v.status:8} {w:>7} {unit_name(cfg, s.source_lang)}  {v.source.name}")
        todo = s.todo()
        if todo:
            th = translate_thinking(cfg, s.source_lang, p["dir"])
            est = estimate(todo_words, cfg, model, store, lang=s.source_lang, thinking=th)
            per = estimate(todo_words // len(todo), cfg, model, store, lang=s.source_lang, thinking=th)
            print(f"   к переводу: {len(todo)} томов, {todo_words} {unit_name(cfg, s.source_lang)}"
                  f" · {model} · обдумывание: {'выкл' if th == 'off' else 'вкл'} · коэффициенты: {est.source}")
            print(f"   за том ≈ ${per.usd:.2f} (батч ${per.usd_batch:.2f}) · всего ≈ ${est.usd:.2f} (батч ${est.usd_batch:.2f})")


def _volume(s: Series, number: int):
    for v in s.volumes:
        if v.key and v.key[1] == number and v.key[0] == "main":
            return v
    raise SystemExit(f"Том {number} не найден в {s.source_dir}")


def _need_key() -> None:
    if not api_key_present():
        raise SystemExit("Нет ANTHROPIC_API_KEY: положите его в .env в корне репо (см. .env.example).")


def cmd_glossary(args, cfg) -> None:
    _need_key()
    s = scan_series(Path(args.path), cfg)
    p = series_paths(cfg, s)
    g = Glossary.load(p["glossary"])
    store = Store(p["cache"])
    llm = LLM(cfg["models"]["glossary"], cfg["models"]["max_output_tokens"])
    numbers = [int(x) for x in args.volumes.split(",")] if args.volumes else [v.key[1] for v in s.volumes if v.key]
    for n in numbers:
        v = _volume(s, n)
        book = read_book(v.source)
        added = update_glossary(g, book, f"vol{n:02d}", llm, cfg["glossary"],
                                on_usage=lambda u, w=book.words: store.log_usage("glossary", llm.model, u, w))
        g.save()
        print(f"том {n}: +{len(added)} терминов (всего {len(g.entries)})")
        _draft_register(Register.load(p["addressing"]), book, g, f"vol{n:02d}", cfg, store)


def cmd_pilot(args, cfg) -> None:
    _need_key()
    s = scan_series(Path(args.path), cfg)
    p = series_paths(cfg, s)
    v = _volume(s, args.volume)
    book = read_book(v.source)
    pipe = Pipeline(cfg, s, log=lambda m: print(m, flush=True))
    pipe.prepass([v])  # глоссарий и реестр обращений тома (если ещё не собраны) — по правилам языка серии
    g, store, tr, ch = pipe.glossary, pipe.store, pipe.tr, pipe.chunking
    print(f"глоссарий: {len(g.entries)} терминов → {p['glossary']}")
    label = f"vol{args.volume:02d}"
    # начало тома до заданного числа слов, по границе файла главы
    blocks, words, last_file = [], 0, None
    for b in book.blocks:
        if words >= args.words and b.file != last_file:
            break
        blocks.append(b)
        words += b.words
        last_file = b.file
    ru = tr.translate_blocks(label, blocks, ch["target_words"], ch["max_words"],
                             progress=lambda i, n: print(f"  кусок {i}/{n}", flush=True))
    _write_events(p, f"{label}-pilot", tr.events)
    if tr.redos:
        print("переведены заново (с обдумыванием):", "; ".join(tr.redos))
    s.target_dir.mkdir(parents=True, exist_ok=True)
    out = s.target_dir / f"{v.stem} {cfg['formats']['pilot_marker']}.md"
    out.write_text(to_markdown(book, blocks, ru, f"{book.title} — пилот ({words} {unit_name(cfg, s.source_lang)}"
                                                 " оригинала)"),
                   encoding="utf-8")
    issues = check_terms(blocks, ru, g)
    p["reports"].mkdir(parents=True, exist_ok=True)
    rep = p["reports"] / f"vol{args.volume:02d}-pilot-terms.json"
    rep.write_text(json.dumps(issues, ensure_ascii=False, indent=1), encoding="utf-8")
    m = store.measured_ratios()
    print(f"готово: {out}")
    print(f"проверка терминов: {len(issues)} подозрительных мест → {rep}")
    if m:
        print(f"токены на единицу объёма: вход {m['in_per_word']:.2f}, кэш {m['cache_read_per_word']:.2f},"
              f" выход {m['out_per_word']:.2f} ({m['chunks']} кусков)")


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="ranobe")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("scan")
    a.add_argument("path")
    a = sub.add_parser("glossary")
    a.add_argument("path")
    a.add_argument("--volumes", default="")
    a = sub.add_parser("translate")
    a.add_argument("path")
    a.add_argument("--volumes", default="", help="номера томов через запятую; по умолчанию — все новые")
    a.add_argument("--side", action="store_true", help="--volumes относится к побочным томам (Short Stories)")
    a.add_argument("--mode", choices=["sync", "batch"], default="batch")
    a.add_argument("--max-chunks", type=int, default=0, help="для проверки: только первые N кусков, без сборки")
    a.add_argument("--yes", action="store_true", help="не спрашивать подтверждение стоимости")
    a = sub.add_parser("build", help="пересобрать книги из уже переведённого текста, без API")
    a.add_argument("path")
    a.add_argument("--volumes", default="", help="номера томов; по умолчанию — все готовые")
    a.add_argument("--side", action="store_true")
    a = sub.add_parser("pilot")
    a.add_argument("path")
    a.add_argument("--volume", type=int, default=1)
    a.add_argument("--words", type=int, default=12000, help="объём пилота: слова (EN) или знаки (JA)")
    args = ap.parse_args(argv)
    cfg = load_config()
    {"scan": cmd_scan, "glossary": cmd_glossary, "pilot": cmd_pilot,
     "translate": cmd_translate, "build": cmd_build}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
