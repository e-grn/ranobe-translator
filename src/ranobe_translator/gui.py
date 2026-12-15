"""Окно ranobe-translator: папка → серии и тома → стоимость → перевод в фоне с журналом.

Запуск: uv run ranobe-gui   (или uv run python -m ranobe_translator.gui)
"""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .book import read_book
from .config import Config, api_key_present, load_config
from .cost import estimate, spent_usd
from .lang import translate_thinking, unit_name
from .library import Series, Volume, find_series
from .pipeline import Pipeline, series_busy, series_paths, series_pending_warning, vol_label
from .store import Store

# Windows: не давать системе уснуть, пока идёт перевод (батч ждёт часами)
ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
STATUS_RU = {"todo": "не переведён", "done": "готов", "convert": "нужна конвертация", "pilot": "только пилот"}
SELECTABLE = ("todo", "pilot")


@dataclass
class VolInfo:
    series: Series
    volume: Volume
    words: int


# ---------- фоновые задачи ----------
class ScanWorker(QObject):
    """Сканирует папку и считает слова томов (чтение EPUB — секунды на том, поэтому в фоне)."""
    progress = Signal(str)
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, cfg: Config, folder: Path, word_cache: dict):
        super().__init__()
        self.cfg, self.folder, self.word_cache = cfg, folder, word_cache

    def run(self) -> None:
        try:
            out = []
            supported = set(self.cfg["languages"].get("supported_sources", ["en"]))
            for s in find_series(self.folder, self.cfg):
                if s.source_lang not in supported:  # видны в списке, но не читаются и не считаются
                    out.extend(VolInfo(s, v, 0) for v in s.volumes)
                    continue
                for v in s.volumes:
                    key = (str(v.source), v.source.stat().st_mtime)
                    if key not in self.word_cache:
                        self.progress.emit(f"читаю {v.source.name}")
                        self.word_cache[key] = read_book(v.source).words
                    out.append(VolInfo(s, v, self.word_cache[key]))
            self.done.emit(out)
        except Exception as e:  # noqa: BLE001 — показать пользователю любую ошибку сканирования
            self.failed.emit(str(e))


class TranslateWorker(QObject):
    log = Signal(str)
    progress = Signal(dict)
    finished = Signal()

    def __init__(self, cfg: Config, jobs: list[tuple[Series, list[Volume]]], mode: str):
        super().__init__()
        self.cfg, self.jobs, self.mode = cfg, jobs, mode
        self.current: Pipeline | None = None
        self.stopped = False

    def run(self) -> None:
        try:
            for series, vols in self.jobs:
                if self.stopped:
                    break
                key = str(series.source_dir)
                self.current = Pipeline(self.cfg, series, log=self.log.emit,
                                        progress=lambda d, k=key: self.progress.emit({**d, "series": k}))
                done = [v for v in vols if v.status == "done"]
                todo = [v for v in vols if v.status != "done"]
                if done:  # готовые тома — только пересборка из переведённого текста, без API
                    self.log.emit(f"== {series.name}: пересборка готовых томов ({len(done)}), без перевода")
                    self.current.rebuild(done)
                if todo and not self.stopped:
                    self.log.emit(f"== {series.name}: перевод томов {len(todo)}, режим {self.mode}")
                    self.current.run(todo, self.mode)
        except Exception as e:  # noqa: BLE001
            self.log.emit(f"ОШИБКА: {e}")
        finally:
            self.finished.emit()

    def stop(self) -> None:
        self.stopped = True
        if self.current:
            self.current.stop.set()


# ---------- окно ----------
class MainWindow(QMainWindow):
    def __init__(self, cfg: Config):
        super().__init__()
        self.cfg = cfg
        self.settings = QSettings("ranobe-translator", "gui")
        self.word_cache: dict = {}
        self._stores: dict[str, Store] = {}
        self._rescan_after = False
        self.infos: list[VolInfo] = []
        self.vol_items: dict[tuple[str, str], QTreeWidgetItem] = {}
        self.vol_progress: dict[tuple[str, str], tuple[int, int]] = {}
        self.run_series: list[Series] = []
        self.run_started: datetime | None = None
        self.run_forecast = 0.0
        self.run_spent = 0.0
        self.run_state = ""
        self._last_price = 0.0
        self._ticks = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.thread: QThread | None = None
        self.worker: QObject | None = None
        self.setWindowTitle("Ranobe Translator — перевод ранобе EN → RU")
        self.resize(1150, 760)
        self._build_ui()
        last = self.settings.value("folder", "")
        if last and Path(last).is_dir():
            self.folder_edit.setText(last)
            self.rescan()

    def _build_ui(self) -> None:
        root = QWidget()
        lay = QVBoxLayout(root)

        row = QHBoxLayout()
        row.addWidget(QLabel("Папка:"))
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("папка с сериями или папка одной серии … [ENG]")
        self.folder_edit.returnPressed.connect(self.rescan)
        row.addWidget(self.folder_edit, 1)
        b = QPushButton("Выбрать…")
        b.clicked.connect(self.pick_folder)
        row.addWidget(b)
        self.rescan_btn = QPushButton("Обновить")
        self.rescan_btn.clicked.connect(self.rescan)
        row.addWidget(self.rescan_btn)
        lay.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Модель:"))
        self.model_box = QComboBox()
        models = list(self.cfg.raw.get("pricing", {}).keys())
        self.model_box.addItems(models)
        saved = self.settings.value("model", self.cfg["models"]["translate"])
        self.model_box.setCurrentText(saved if saved in models else self.cfg["models"]["translate"])
        self.model_box.currentTextChanged.connect(self.on_model_changed)
        row.addWidget(self.model_box)
        row.addSpacing(16)
        row.addWidget(QLabel("Режим:"))
        self.mode_box = QComboBox()
        self.mode_box.addItem("Batch API — дешевле вдвое, дольше", "batch")
        self.mode_box.addItem("Обычный — быстрее", "sync")
        self.mode_box.setCurrentIndex(0 if self.settings.value("mode", "batch") == "batch" else 1)
        self.mode_box.currentIndexChanged.connect(self.update_summary)
        row.addWidget(self.mode_box)
        row.addSpacing(16)
        langs = self.cfg["languages"].get("supported_sources", ["en"])
        modes = ", ".join(f"{c.upper()} {'выкл' if translate_thinking(self.cfg, c) == 'off' else 'вкл'}" for c in langs)
        row.addWidget(QLabel(f"обдумывание при переводе: {modes}  (config.toml → translate_thinking)"))
        row.addStretch(1)
        self.key_label = QLabel()
        row.addWidget(self.key_label)
        lay.addLayout(row)

        split = QSplitter(Qt.Orientation.Vertical)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Серия / том", "Статус", "Объём", "≈ обычный, $", "≈ Batch, $", "В папке перевода"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.itemChanged.connect(self.on_item_changed)
        self.tree.itemDoubleClicked.connect(self.open_item)
        split.addWidget(self.tree)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        split.addWidget(self.log)
        split.setSizes([480, 220])
        lay.addWidget(split, 1)

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(self.summary)

        row = QHBoxLayout()
        self.bar = QProgressBar()
        self.bar.setFormat("%v / %m кусков (%p%)")
        self.bar.setMinimumWidth(280)
        row.addWidget(self.bar)
        self.run_label = QLabel()
        row.addWidget(self.run_label, 1)
        self.run_widgets = (self.bar, self.run_label)
        for w in self.run_widgets:
            w.setVisible(False)
        lay.addLayout(row)

        row = QHBoxLayout()
        self.run_btn = QPushButton("Перевести выбранные")
        self.run_btn.clicked.connect(self.start_translate)
        row.addWidget(self.run_btn)
        self.stop_btn = QPushButton("Стоп")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_translate)
        row.addWidget(self.stop_btn)
        row.addStretch(1)
        for title, key in (("Папка перевода", "target"), ("Глоссарий", "glossary"),
                           ("Обращения", "addressing"), ("Стиль", "style"), ("Отчёты", "reports"),
                           ("Журнал", "runlog")):
            btn = QPushButton(title)
            btn.clicked.connect(lambda _=False, k=key: self.open_series_file(k))
            row.addWidget(btn)
        lay.addLayout(row)
        self.setCentralWidget(root)
        self.statusBar()
        self.refresh_key_label()

    # ---------- папка и сканирование ----------
    def refresh_key_label(self) -> None:
        self.key_label.setText("ключ API: есть" if api_key_present() else
                               "<b style='color:#b00'>ключ API не найден — .env</b>")

    def pick_folder(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Папка с ранобе", self.folder_edit.text() or str(Path.home()))
        if d:
            self.folder_edit.setText(d)
            self.rescan()

    def rescan(self) -> None:
        folder = Path(self.folder_edit.text().strip())
        if not folder.is_dir():
            self.statusBar().showMessage("папка не найдена")
            return
        if self.thread is not None:
            return
        self.settings.setValue("folder", str(folder))
        self.rescan_btn.setEnabled(False)
        self.run_btn.setEnabled(False)
        self._start(ScanWorker(self.cfg, folder, self.word_cache), self.on_scanned)
        self.worker.progress.connect(self.statusBar().showMessage)
        self.worker.failed.connect(lambda m: QMessageBox.warning(self, "Сканирование", m))

    def on_scanned(self, infos: list) -> None:
        self.infos = infos
        self.rescan_btn.setEnabled(True)
        self.run_btn.setEnabled(True)
        self.statusBar().showMessage(f"томов: {len(infos)}", 5000)
        self.fill_tree()

    def fill_tree(self) -> None:
        model = self.model_box.currentText()
        self.tree.blockSignals(True)
        self.tree.clear()
        self.vol_items.clear()
        by_series: dict[str, list[VolInfo]] = {}
        for i in self.infos:
            by_series.setdefault(str(i.series.source_dir), []).append(i)
        supported = set(self.cfg["languages"].get("supported_sources", ["en"]))
        for infos in by_series.values():
            s = infos[0].series
            ok = s.source_lang in supported
            store = self._store(s)
            done = sum(1 for i in infos if i.volume.status == "done")
            top = QTreeWidgetItem([f"{s.name}  [{s.source_lang}→{self.cfg['languages']['target_lang']}]",
                                   f"готово {done} из {len(infos)}" if ok else "язык пока не поддерживается",
                                   f"{sum(i.words for i in infos):,} {unit_name(self.cfg, s.source_lang)}".replace(",", " ")
                                   if ok else ""])
            if not ok:
                top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                top.setData(0, Qt.ItemDataRole.UserRole, ("series", s))
                for i in infos:
                    child = QTreeWidgetItem([i.volume.source.name, "", "", "", "", ""])
                    child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                    top.addChild(child)
                self.tree.addTopLevelItem(top)
                continue
            top.setFlags(top.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
            top.setData(0, Qt.ItemDataRole.UserRole, ("series", s))
            f = top.font(0)
            f.setBold(True)
            top.setFont(0, f)
            self.tree.addTopLevelItem(top)
            for i in infos:
                est = estimate(i.words, self.cfg, model, store, lang=s.source_lang,
                               thinking=translate_thinking(self.cfg, s.source_lang, series_paths(self.cfg, s)["dir"]))
                existing = ", ".join(p.name for p in i.volume.existing) or "—"
                it = QTreeWidgetItem([i.volume.source.name, STATUS_RU.get(i.volume.status, i.volume.status),
                                      f"{i.words:,}".replace(",", " "), f"{est.usd:.2f}", f"{est.usd_batch:.2f}", existing])
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(0, Qt.CheckState.Checked if i.volume.status in SELECTABLE else Qt.CheckState.Unchecked)
                it.setData(0, Qt.ItemDataRole.UserRole, ("volume", i))
                self.vol_items[(str(s.source_dir), vol_label(i.volume))] = it
                for c in (2, 3, 4):
                    it.setTextAlignment(c, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                top.addChild(it)
            top.setExpanded(True)
        self.tree.blockSignals(False)
        for c in range(1, 6):
            self.tree.resizeColumnToContents(c)
        self.update_summary()

    def _store(self, s: Series) -> Store | None:
        """Кэш серии (замеры токенов для прогноза) — одно соединение на серию за сеанс."""
        path = series_paths(self.cfg, s)["cache"]
        if str(path) not in self._stores and path.exists():
            self._stores[str(path)] = Store(path)
        return self._stores.get(str(path))

    # ---------- выбор и стоимость ----------
    def selected(self) -> list[VolInfo]:
        out = []
        for t in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(t)
            for c in range(top.childCount()):
                it = top.child(c)
                data = it.data(0, Qt.ItemDataRole.UserRole)
                if data and it.checkState(0) == Qt.CheckState.Checked:
                    out.append(data[1])
        return out

    def on_item_changed(self, _item, _col) -> None:
        self.update_summary()

    def on_model_changed(self, model: str) -> None:
        self.settings.setValue("model", model)
        self.fill_tree()

    def update_summary(self) -> None:
        self.settings.setValue("mode", self.mode_box.currentData())
        sel = self.selected()
        model = self.model_box.currentText()
        if not sel:
            self.summary.setText("Отметьте тома для перевода (по умолчанию отмечены непереведённые).")
            return
        total_usd = total_batch = 0.0
        for i in sel:
            if i.volume.status == "done":
                continue  # готовые тома только пересобираются — бесплатно
            lang = i.series.source_lang
            est = estimate(i.words, self.cfg, model, self._store(i.series), lang=lang,
                           thinking=translate_thinking(self.cfg, lang, series_paths(self.cfg, i.series)["dir"]))
            total_usd += est.usd
            total_batch += est.usd_batch
        paid = [i for i in sel if i.volume.status != "done"]
        words = sum(i.words for i in paid)
        n = max(1, len(paid))
        batch_mode = self.mode_box.currentData() == "batch"
        price = total_batch if batch_mode else total_usd
        self._last_price = price
        units = {unit_name(self.cfg, i.series.source_lang) for i in paid}
        words_s = f"{words:,}".replace(",", " ") + (f" {units.pop()}" if len(units) == 1 else " (слов и знаков)")
        rebuild = len(sel) - len(paid)
        self.summary.setText(
            f"К переводу томов: <b>{len(paid)}</b>, объём: <b>{words_s}</b>"
            + (f" (+{rebuild} готовых — только пересборка, бесплатно)" if rebuild else "") + ". "
            + f"В среднем за том: обычный ≈ ${total_usd / n:.2f}, Batch ≈ ${total_batch / n:.2f}. "
            + f"За выбранное: обычный ≈ ${total_usd:.2f}, Batch ≈ ${total_batch:.2f}. "
            + f"<b>К запуску ({'Batch' if batch_mode else 'обычный'}): ≈ ${price:.2f}</b>")

    # ---------- перевод ----------
    def start_translate(self) -> None:
        sel = self.selected()
        if not sel:
            return
        if not api_key_present():
            QMessageBox.warning(self, "Ключ API", "Нет ANTHROPIC_API_KEY. Положите его в .env в папке приложения.")
            return
        done = [i for i in sel if i.volume.status == "done"]
        mode = self.mode_box.currentData()
        text = self.summary.text().split("<b>К запуску")[-1].replace("</b>", "")
        msg = f"Перевести томов: {len(sel)}?\nК запуску{text}"
        if done:
            msg += (f"\n\nУже переведены: {len(done)} — их книги будут пересобраны из готового текста, "
                    "без перевода и без затрат на API (в сумму не входят).")
        if QMessageBox.question(self, "Запуск перевода", msg) != QMessageBox.StandardButton.Yes:
            return
        cfg = self.cfg
        cfg.raw["models"]["translate"] = self.model_box.currentText()
        groups: dict[str, tuple[Series, list[Volume]]] = {}
        for i in sel:
            groups.setdefault(str(i.series.source_dir), (i.series, []))[1].append(i.volume)
        for key, (s, _vols) in list(groups.items()):
            busy = series_busy(cfg, s)
            if busy:
                QMessageBox.warning(self, "Серия занята", f"{s.name}: {busy}.\nЭта серия пропущена.")
                del groups[key]
                continue
            warn = series_pending_warning(cfg, s)
            if warn and QMessageBox.question(
                    self, "Возможно, идёт другой запуск",
                    f"{s.name}: {warn}.\nЕсли перевод этой серии сейчас идёт в командной строке — нажмите «Нет».\n"
                    "Если прогон был остановлен — «Да»: новый запуск заберёт результаты батча.") \
                    != QMessageBox.StandardButton.Yes:
                del groups[key]
        if not groups:
            return
        self.run_btn.setEnabled(False)
        self.rescan_btn.setEnabled(False)
        self.model_box.setEnabled(False)
        self.mode_box.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.run_series = [s for s, _ in groups.values()]
        self.run_started = datetime.now(UTC)
        self.run_forecast, self.run_spent, self.run_state, self._ticks = self._last_price, 0.0, "запуск", 0
        self.vol_progress.clear()
        self.bar.setRange(0, 0)  # «бегущая» полоса, пока не пришли первые счётчики
        for w in self.run_widgets:
            w.setVisible(True)
        self._keep_awake(True)
        self.timer.start(1000)
        self.append_log(f"== запуск: прогноз ≈ ${self.run_forecast:.2f}, режим {mode}")
        self._start(TranslateWorker(cfg, list(groups.values()), mode), self.on_translated)
        self.worker.log.connect(self.append_log)
        self.worker.progress.connect(self.on_progress)

    def stop_translate(self) -> None:
        if isinstance(self.worker, TranslateWorker):
            self.worker.stop()
            self.append_log("Стоп: дожидаюсь конца текущего куска (Batch — батч доработает на сервере)…")
            self.stop_btn.setEnabled(False)

    def on_translated(self) -> None:
        self.stop_btn.setEnabled(False)
        self.timer.stop()
        self._keep_awake(False)
        self.refresh_spent()
        self.run_state = "завершено"
        self.tick(count=False)
        self.append_log(f"— готово — прошло {self._elapsed()}, потрачено ≈ ${self.run_spent:.2f}"
                        f" (прогноз ≈ ${self.run_forecast:.2f})")
        self.model_box.setEnabled(True)
        self.mode_box.setEnabled(True)
        QApplication.alert(self)
        self._rescan_after = True  # пересканировать, когда фоновый поток закроется

    # ---------- ход прогона ----------
    def on_progress(self, d: dict) -> None:
        if "state" in d:
            self.run_state = d["state"]
            self.tick(count=False)
            return
        key = (d["series"], d["volume"])
        it = self.vol_items.get(key)
        if d.get("built"):
            total = self.vol_progress.get(key, (0, 0))[1]
            self.vol_progress[key] = (total, total)
            if it:
                it.setText(1, "собран ✓" if d.get("ok") else "собран, есть замечания")
        else:
            self.vol_progress[key] = (d["done"], d["total"])
            if it and d["total"]:
                it.setText(1, f"в работе {d['done']}/{d['total']}")
        done = sum(a for a, _ in self.vol_progress.values())
        total = sum(b for _, b in self.vol_progress.values())
        if total:
            self.bar.setRange(0, total)
            self.bar.setValue(done)

    def tick(self, count: bool = True) -> None:
        if count:
            self._ticks += 1
            every = int(self.cfg.raw.get("gui", {}).get("spend_refresh_seconds", 30))
            if self._ticks % max(1, every) == 0:
                self.refresh_spent()
        self.run_label.setText(f"{self.run_state} · прошло {self._elapsed()} · потрачено ≈ ${self.run_spent:.2f}"
                               f" из прогноза ≈ ${self.run_forecast:.2f}")

    def refresh_spent(self) -> None:
        if not self.run_started:
            return
        since = self.run_started.strftime("%Y-%m-%d %H:%M:%S")  # SQLite datetime('now') — UTC
        total = 0.0
        for s in self.run_series:
            store = self._store(s)
            if store:
                total += spent_usd(store.spent_since(since), self.cfg)
        self.run_spent = total

    def _elapsed(self) -> str:
        if not self.run_started:
            return "0:00:00"
        sec = int((datetime.now(UTC) - self.run_started).total_seconds())
        return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"

    def _keep_awake(self, on: bool) -> None:
        if sys.platform != "win32" or not self.cfg.raw.get("gui", {}).get("keep_awake", True):
            return
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if on else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)

    def append_log(self, line: str) -> None:
        self.log.appendPlainText(f"{datetime.now():%H:%M:%S}  {line}")
        self.statusBar().showMessage(line, 8000)

    # ---------- открыть файлы ----------
    def _current_series(self) -> Series | None:
        it = self.tree.currentItem()
        if it is None:
            return self.infos[0].series if self.infos else None
        kind, obj = it.data(0, Qt.ItemDataRole.UserRole)
        return obj if kind == "series" else obj.series

    def open_series_file(self, key: str) -> None:
        s = self._current_series()
        if s is None:
            return
        paths = series_paths(self.cfg, s)
        path = (s.target_dir if key == "target" else
                paths["reports"] / "run.log" if key == "runlog" else paths[key])
        if not path.exists():
            QMessageBox.information(self, "Нет файла", f"Пока нет: {path}")
            return
        os.startfile(path)  # noqa: S606 — Windows: открыть в программе по умолчанию

    def open_item(self, item, _col) -> None:
        kind, obj = item.data(0, Qt.ItemDataRole.UserRole)
        if kind == "volume" and obj.volume.existing:
            os.startfile(obj.volume.existing[0])  # noqa: S606

    # ---------- служебное ----------
    def _start(self, worker: QObject, on_done) -> None:
        self.thread = QThread()
        self.worker = worker
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        sig = worker.done if hasattr(worker, "done") else worker.finished
        sig.connect(on_done)
        sig.connect(self.thread.quit)
        if hasattr(worker, "failed"):
            worker.failed.connect(self.thread.quit)
            worker.failed.connect(lambda _m: (self.rescan_btn.setEnabled(True), self.run_btn.setEnabled(True)))
        self.thread.finished.connect(self._cleanup)
        self.thread.start()

    def _cleanup(self) -> None:
        self.thread = None
        self.worker = None
        if self._rescan_after:
            self._rescan_after = False
            self.rescan()

    def closeEvent(self, event) -> None:  # noqa: N802 — имя метода задаёт Qt
        if isinstance(self.worker, TranslateWorker):
            if QMessageBox.question(self, "Идёт перевод", "Остановить перевод и закрыть?\n"
                                    "Следующий запуск продолжит с того же места.") != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.worker.stop()
            if self.thread:
                self.thread.quit()
                self.thread.wait(5000)
        event.accept()


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("Ranobe Translator")
    w = MainWindow(load_config())
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
