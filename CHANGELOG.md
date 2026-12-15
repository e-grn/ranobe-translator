# Changelog

All notable changes to **ranobe-translator** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Скелет проекта (UV, pytest, ruff), `config.toml` со всеми настраиваемыми параметрами.
- Чтение EPUB/FB2, сканер серий и папок `[RU]`, глоссарий серии, перевод кусками, проверка терминов,
  прогноз стоимости, CLI `scan` / `glossary` / `pilot`.
- Требования к приложению и план этапов — `docs/ROADMAP.md`.
- Глоссарий Death March по тому 1 (211 терминов) и `style.md` серии — `data/series/death-march-…/`.
- Прогноз стоимости учитывает чтение глоссария из кэша и сборку глоссария; коэффициенты из пилота.

- Реестр обращений «ты/вы» серии (`addressing.yaml`): черновик моделью по отношениям персонажей,
  форма по томам (`since`), `locked` для решений человека; реестр в промпте каждого куска;
  модель сообщает новые пары и смены формы блоком `<<ADDR>>`, код дописывает реестр и пишет
  отчёт `reports/<том>-addressing.json` (новые / смены / расхождения / конфликты с закреплёнными).
- Общее правило обращений для пар вне реестра — в `style.md`.

### Changed
- Ключ кэша куска: текст + стиль + только встречающиеся в куске записи глоссария
  (правка одного имени не переводит заново весь том).

### Fixed
- SDK anthropic 2.x не принимает `temperature` — параметр убран из вызова и config.toml.
- Пол в глоссарии нормализуется (`male`/`female` → `m`/`f`); стабильный порядок записей в промпте.
