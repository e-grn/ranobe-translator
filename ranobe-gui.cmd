@echo off
rem Запуск окна ranobe-translator без консоли (Windows). Перед первым запуском: uv sync
cd /d "%~dp0"
start "" uv run --no-sync pythonw -m ranobe_translator.gui
