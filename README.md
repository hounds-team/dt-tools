# dt-tools

[![CI](https://github.com/hounds-team/dt-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/hounds-team/dt-tools/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Парсер выгрузок информационных баз 1С:Предприятие 8.3 формата `.dt` (`1CIBDmpF3`) без платформы 1С.
Проект создан в [HOUNDS](https://hounds.pro) и распространяется по лицензии MIT.

## Возможности

- Потоковый разбор контейнера `.dt`: заголовок `1CIBDmpF3`, raw deflate, все верхнеуровневые разделы, `Folder`/`File`, поиск и извлечение файлов.
- Полный разбор раздела `DataBase`: `DBSchema`, все таблицы, подтаблицы и строки.
  - типы `T` → дата/время ISO, `L` → `bool`, `N` → `int`/`Decimal` (включая маркер `0x16`), `B` → байты, `R` → ссылка, `E` → составное поле по маркеру;
  - нетипизированные ссылки (`TREF` + `RREF`), скрытые поля подтаблиц, необязательный `__SEPARATOR`.
- `DBNames` из `Params`: распаковка raw deflate и разбор соответствия `UUID ↔ (тип, код)`.
- `Config`: разбор скобочного формата 1С, обычного UTF-8 и `MOXCEL` (16-байтовый заголовок + скобочный поток), в полное дерево значений; извлечение имён и синонимов объектов, реквизитов и табличных частей.
- Каталог метаданных `физическая таблица/поле → имена из DBNames/Config`. Без локали подписи нейтральные (`Reference.Имя`); русские подписи вынесены в необязательный `--locale ru`.
- Разрешение ссылок в представления (`--resolve-refs`), семантический экспорт (`--semantic`), экспорт в NDJSON.

Зависимости — только стандартная библиотека Python 3.11+.

## Установка

```bash
python -m pip install -e .
```

После установки доступны команды `dt-scout`, `dt-db`, `dt-metadata` (или `python -m dt_tools.db` и т. д.).

## Примеры

```bash
# сводка по разделам .dt (потоковая)
dt-scout summary /path/to/base.dt

# список и извлечение файлов из Folder
dt-scout list /path/to/base.dt Config
dt-scout extract /path/to/base.dt Params DBNames --out out/DBNames

# схема и число строк
dt-db schema /path/to/base.dt --filter Reference
dt-db tables /path/to/base.dt

# проверка соответствия схемы и всех строк
dt-db verify /path/to/base.dt

# строки таблицы (типы декодируются по умолчанию)
dt-db rows /path/to/base.dt ReferenceNN --limit 5 --json

# экспорт таблицы в NDJSON
dt-db export /path/to/base.dt InfoRgNN --out out/table.jsonl

# поиск подстроки по строкам
dt-db find /path/to/base.dt "договор" --limit 3

# каталог метаданных: без локали (только имена/синонимы из DBNames/Config)
dt-metadata catalog /path/to/base.dt --out out/metadata.json

# каталог с русскими отображаемыми подписями
dt-metadata catalog /path/to/base.dt --locale ru --out out/metadata_ru.json

# семантический экспорт с декодированными значениями и именами реквизитов
dt-db rows /path/to/base.dt ReferenceNN --limit 5 --json \
  --semantic --locale ru --resolve-refs

# полное JSON-дерево файла Config (обычный формат или MOXCEL)
dt-metadata config /path/to/base.dt root
dt-metadata config /path/to/base.dt <uuid-объекта> --out out/object.json

# извлечь и распаковать файл из Config/Params
dt-metadata dump /path/to/base.dt Config root --out out/root.cfg --inflate
```

`--raw` возвращает исходную раскладку слотов, `--semantic` подменяет `Fld#####` именами из каталога, `--metadata out/metadata.json` позволяет переиспользовать готовый каталог без повторного сканирования `Config`.

## Метаданные и типы

- `DBNames` содержит `{UUID, тип, код}`; по нему физическая таблица связывается с объектом метаданных.
- Файлы объектов `Config` сжаты deflate; поддерживаются формы `{1,0,UUID}` и `{0,0,UUID}`, любой язык первого синонима.
- В ядре нет словарей с русскими названиями видов/полей: стандартные подписи и подписи видов задаёт необязательная локаль (`src/dt_tools/locales/ru.json`, `--locale ru`).
- Составное поле `E` в `DataBase` разворачивается по маркеру типа (`1` — пусто, `2` — L, `3` — N, `4` — T, `5` — S, `6` — B, `8` — R).

## Проверка

```bash
python -m pip install ruff
ruff check src tests
python -m unittest discover -s tests -v
```

Проверено на выгрузках 1С:Бухгалтерии предприятия 3.0 и 1С:ЗУП 3.1: `verify` проходит с `field_mismatches: 0` на всех строках. В тестах есть синтетическая `.dt`-фикстура; 23 теста проходят.

## Ограничения

- Инструмент не заменяет платформу 1С и не восстанавливает файловую базу.
- Содержимое `Config` разбирается до полного дерева значений, но прикладная семантика свойств 1С не типизируется в отдельную объектную модель.
- Файлы вне `Config`/`Params` (`Files`, `ConfigCAS`) доступны как извлечённые байты; их внутренние форматы не декодируются.
- Выгрузки `.dt` могут содержать персональные данные и коммерческую тайну: не публикуйте `.dt`, `out/` и результаты экспорта.

## English

`dt-tools` is a dependency-free Python 3.11+ parser for 1C:Enterprise 8.3 `.dt` dump files (`1CIBDmpF3`).
It streams the container and `Folder` sections, parses `DBNames`, full `Config` trees (plain brace text and `MOXCEL`),
`DBSchema` and all `DataBase` rows, decodes typed values/references/composite fields, builds metadata catalogs,
and exports rows/NDJSON. No 1C platform installation is required.

Developed by [HOUNDS](https://hounds.pro). Licensed under the MIT License.

## Лицензия

MIT © 2026 HOUNDS (https://hounds.pro). См. [LICENSE](LICENSE).
