# ranobe-translator

Пакетный перевод ранобе (EPUB/FB2) с английского на русский (позже — с японского)
с единым глоссарием серии: имена и названия одинаковы во всех томах.

## Как устроено

- Папка оригиналов заканчивается меткой языка (`... [ENG]`). Перевод кладётся рядом
  в папку с меткой `[RU]` вместо исходной. Там только книги, ничего служебного.
- Служебное — в репо: `data/series/<серия>/`:
  `glossary.yaml` (имена и термины), `addressing.yaml` (кто к кому на «ты»/«вы», с какого тома),
  `style.md` (правила стиля); кэш и отчёты — там же, но вне git.
- Переводятся только тома, которых ещё нет в папке `[RU]`.
- Все настройки — в `config.toml` (модели, цены, размер кусков, метки языков).

## Установка

```powershell
uv sync --group dev
copy .env.example .env   # и вписать ANTHROPIC_API_KEY
```

## Использование (пока CLI, GUI — этап 2)

```powershell
uv run ranobe scan "C:\Users\mrgre\OneDrive\Documents\Ranobe"
uv run ranobe glossary "<папка серии [ENG]>" --volumes 1,2
uv run ranobe pilot "<папка серии [ENG]>" --volume 1 --words 12000
```

## Разработка

```powershell
uv run pytest
uv run ruff check .
```

См. `docs/ARCHITECTURE.md` и `docs/ROADMAP.md`.

## License

Private
