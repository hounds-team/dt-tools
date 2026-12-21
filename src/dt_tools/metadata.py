#!/usr/bin/env python3
"""Метаданные выгрузки 1С (.dt): DBNames, файлы конфигурации и сопоставление имён.

Модуль читает:
  * DBNames из Folder Params — таблица соответствия UUID ↔ (тип, код) физических
    таблиц и полей;
  * файлы объектов метаданных из Folder Config — deflate-сжатый скобочный формат;
  * строит каталог: физические таблицы/поля → имена и синонимы из DBNames/Config.
  * необязательная локаль (например, locales/ru.json) даёт только отображаемые подписи.

CLI:
  dbnames <file.dt> [--json] [--out PATH]
  dump    <file.dt> <folder> <name> --out PATH [--inflate]
  catalog <file.dt> [--out catalog.json] [--locale PATH]
  config  <file.dt> <name> [--out PATH] [--compact]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zlib
from collections import defaultdict
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from pathlib import Path

from .reader import iter_folder_files

UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
DBNAME_LINE_RE = re.compile(
    r'^\{\s*(' + UUID_RE + r')\s*,\s*"([^"]*)"\s*,\s*(-?\d+)\s*\}\s*,?\s*$'
)
HEADER_COUNT_RE = re.compile(r"^\{(\d+),\s*$")
NAME_PAIR_RE = re.compile(
    r'\{\s*[01]\s*,\s*0\s*,\s*(' + UUID_RE + r')\s*\}\s*,\s*"((?:[^"]|"")*)"\s*,\s*'
    r'\{\s*1\s*,\s*"[^"]*"\s*,\s*"((?:[^"]|"")*)"\s*\}'
)

class MetadataError(Exception):
    pass


def inflate_raw(data: bytes) -> bytes:
    """Распаковать raw deflate; если данные не сжаты — вернуть как есть."""
    try:
        return zlib.decompress(data, -15)
    except zlib.error:
        return data


def load_locale(path: Path | str) -> dict[str, object]:
    """Необязательный файл локализации (kind_labels, standard_fields).

    Можно передать путь или короткое имя встроенной локали (например, "ru").
    """
    candidate = Path(path)
    if not candidate.exists():
        packaged = Path(__file__).resolve().parent / "locales" / f"{path}.json"
        if packaged.exists():
            candidate = packaged
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise MetadataError(f"не удалось прочитать локаль {path}: {err}") from err
    if not isinstance(data, dict):
        raise MetadataError(f"локаль {path}: ожидался JSON-объект")
    return data


def _config_text(data: bytes) -> str:
    """Текст файла Config из распакованных байт (обычный или MOXCEL)."""
    if data.startswith(b"MOXCEL"):
        pos = data.find(b"{", 0, 64)
        if pos < 0:
            raise MetadataError("Config: не найдено начало данных MOXCEL")
        data = data[pos:]
    return data.decode("utf-8-sig")


@dataclass(frozen=True)
class DBNameEntry:
    uuid: str
    type: str
    code: int


@dataclass
class DBNameIndex:
    entries: list[DBNameEntry]
    header_counts: list[int] = dc_field(default_factory=list)
    by_uuid: dict[str, list[DBNameEntry]] = dc_field(default_factory=dict)
    by_code: dict[tuple[str, int], DBNameEntry] = dc_field(default_factory=dict)
    by_name: dict[str, list[DBNameEntry]] = dc_field(default_factory=dict)

    @classmethod
    def build(cls, entries: list[DBNameEntry], header_counts: list[int] | None = None) -> DBNameIndex:
        by_uuid: dict[str, list[DBNameEntry]] = defaultdict(list)
        by_code: dict[tuple[str, int], DBNameEntry] = {}
        by_name: dict[str, list[DBNameEntry]] = defaultdict(list)
        for e in entries:
            by_uuid[e.uuid].append(e)
            by_code[(e.type, e.code)] = e
            by_name[f"{e.type}{e.code}"].append(e)
        return cls(
            entries=entries,
            header_counts=header_counts or [],
            by_uuid=dict(by_uuid),
            by_code=by_code,
            by_name=dict(by_name),
        )

    def table_entry(self, physical_name: str) -> DBNameEntry | None:
        found = self.by_name.get(physical_name)
        return found[0] if found else None

    def field_entry(self, physical_name: str) -> DBNameEntry | None:
        if physical_name.startswith("Fld"):
            try:
                code = int(physical_name[3:])
            except ValueError:
                return None
            return self.by_code.get(("Fld", code))
        if physical_name.startswith("LineNo"):
            try:
                code = int(physical_name[6:])
            except ValueError:
                return None
            return self.by_code.get(("LineNo", code))
        return None


_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_WHITESPACE = " \t\r\n"


def parse_brace_text(text: str) -> object:
    """Разобрать скобочный формат файлов Config 1С в дерево Python."""
    n = len(text)
    i = 0

    def skip() -> None:
        nonlocal i
        while i < n and text[i] in _WHITESPACE:
            i += 1

    def parse_value() -> object:
        nonlocal i
        skip()
        if i >= n:
            raise MetadataError("Config: неожиданный конец файла")
        c = text[i]
        if c == "{":
            i += 1
            arr: list[object] = []
            while True:
                skip()
                if i >= n:
                    raise MetadataError("Config: незакрытая скобка")
                if text[i] == "}":
                    i += 1
                    return arr
                arr.append(parse_value())
                skip()
                if i < n and text[i] == ",":
                    i += 1
                elif i < n and text[i] == "}":
                    i += 1
                    return arr
                elif i >= n:
                    raise MetadataError("Config: незакрытая скобка")
        if c == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                ch = text[i]
                if ch == '"':
                    if i + 1 < n and text[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    return "".join(buf)
                buf.append(ch)
                i += 1
            raise MetadataError("Config: незакрытая строка")
        j = i
        while i < n and text[i] not in ",}\t\r\n":
            i += 1
        tok = text[j:i].strip()
        if _INT_RE.match(tok):
            return int(tok)
        if _FLOAT_RE.match(tok):
            return float(tok)
        return tok

    value = parse_value()
    skip()
    if i < n:
        raise MetadataError(f"Config: лишние данные в позиции {i}")
    return value


def decode_config_tree(data: bytes) -> object:
    """Распакованный файл Config (обычный или MOXCEL) -> полное дерево значений."""
    try:
        text = _config_text(data)
    except UnicodeDecodeError as err:
        raise MetadataError(f"Config: не UTF-8 ({err})") from err
    return parse_brace_text(text)


def parse_dbnames_text(text: str) -> tuple[list[DBNameEntry], list[int]]:
    entries: list[DBNameEntry] = []
    counts: list[int] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s in ("{", "}"):
            continue
        m = DBNAME_LINE_RE.match(s)
        if m:
            entries.append(DBNameEntry(m.group(1).lower(), m.group(2), int(m.group(3))))
            continue
        mh = HEADER_COUNT_RE.match(s)
        if mh:
            counts.append(int(mh.group(1)))
            continue
        # допускаем хвостовую закрывающую скобку вместе с последней записью
        s2 = s.rstrip("}")
        m = DBNAME_LINE_RE.match(s2)
        if m:
            entries.append(DBNameEntry(m.group(1).lower(), m.group(2), int(m.group(3))))
    if not entries:
        raise MetadataError("DBNames: записи не найдены")
    return entries, counts


def read_folder_file(path: Path, folder: str, name: str) -> bytes | None:
    """Найти и вернуть сырой файл Folder (потоково, без загрузки всего Folder)."""
    for f in iter_folder_files(path, folder):
        if f["name"] == name:
            return b"".join(f["chunks"])
    return None


def load_dbnames(path: Path) -> DBNameIndex:
    raw = read_folder_file(path, "Params", "DBNames")
    if raw is None:
        raise MetadataError("Params/DBNames не найден в выгрузке")
    text = inflate_raw(raw).decode("utf-8-sig")
    entries, counts = parse_dbnames_text(text)
    return DBNameIndex.build(entries, counts)


def unescape_1c(s: str) -> str:
    return s.replace('""', '"')


def parse_name_pairs(text: str) -> dict[str, tuple[str, str]]:
    """UUID → (Имя, Синоним) для всех описаний объектов/реквизитов в файле Config."""
    out: dict[str, tuple[str, str]] = {}
    for m in NAME_PAIR_RE.finditer(text):
        u = m.group(1).lower()
        if u not in out or not out[u][0]:
            out[u] = (unescape_1c(m.group(2)), unescape_1c(m.group(3)))
    return out


def _field_meta(physical: str, name: str, synonym: str, uuid: str = "", source: str = "") -> dict[str, object]:
    return {
        "physical": physical,
        "name": name,
        "synonym": synonym,
        "uuid": uuid,
        "source": source,
    }


def build_catalog(
    path: Path,
    dbnames: DBNameIndex | None = None,
    locale: dict[str, object] | None = None,
) -> dict[str, object]:
    """Построить каталог метаданных: физические таблицы/поля -> имена из DBNames/Config.

    Без locale в каталоге только фактические имена и синонимы из Config и физические
    имена из DBNames. Локаль задаёт лишь отображаемые подписи видов и стандартных полей.
    """
    db = dbnames or load_dbnames(path)
    needed: dict[str, list[DBNameEntry]] = defaultdict(list)
    for e in db.entries:
        if e.uuid != "00000000-0000-0000-0000-000000000000":
            needed[e.uuid].append(e)

    objects: dict[str, dict[str, object]] = {}
    vt_names: dict[str, dict[str, object]] = {}
    field_names: dict[str, dict[str, object]] = {}
    seen_files: set[str] = set()

    for f in iter_folder_files(path, "Config"):
        name = f["name"].lower()
        if name not in needed or name in seen_files:
            continue
        seen_files.add(name)
        data = inflate_raw(b"".join(f["chunks"]))
        try:
            text = _config_text(data)
        except (UnicodeDecodeError, MetadataError):
            continue
        pairs = parse_name_pairs(text)
        entries = needed[name]
        first = entries[0]
        oname, osyn = pairs.get(name, ("", ""))
        objects[name] = {
            "uuid": name,
            "kind": first.type,
            "code": first.code,
            "physical": f"{first.type}{first.code}",
            "name": oname,
            "synonym": osyn,
            "source_file": f["name"],
        }
        for u, (n, syn) in pairs.items():
            for de in db.by_uuid.get(u, ()):
                if de.type == "VT":
                    vt_names[f"VT{de.code}"] = {
                        "physical": f"VT{de.code}",
                        "name": n,
                        "synonym": syn,
                        "uuid": u,
                        "object": name,
                    }
                elif de.type == "Fld":
                    field_names[f"Fld{de.code}"] = _field_meta(
                        f"Fld{de.code}", n, syn, u, name
                    )

    kind_labels: dict[str, str] = {}
    if isinstance(locale, dict) and isinstance(locale.get("kind_labels"), dict):
        kind_labels = {
            str(k): str(v) for k, v in locale["kind_labels"].items() if isinstance(v, str)
        }

    tables: dict[str, dict[str, object]] = {}
    for e in db.entries:
        if e.uuid == "00000000-0000-0000-0000-000000000000" or e.type in ("Fld", "LineNo"):
            continue
        physical = f"{e.type}{e.code}"
        obj = objects.get(e.uuid)
        if e.type == "VT":
            vt = vt_names.get(physical)
            name = str(vt["name"]) if vt else ""
            synonym = str(vt["synonym"]) if vt else ""
        else:
            name = str(obj["name"]) if obj else ""
            synonym = str(obj["synonym"]) if obj else ""
        if name:
            label = kind_labels.get(e.type)
            full = f"{label}.{name}" if label else f"{e.type}.{name}"
        else:
            full = physical
        tables[physical] = {
            "physical": physical,
            "kind": e.type,
            "code": e.code,
            "uuid": e.uuid,
            "name": name,
            "synonym": synonym,
            "full_name": full,
            "object": e.uuid if obj else "",
        }

    fields: dict[str, dict[str, object]] = {}
    if isinstance(locale, dict) and isinstance(locale.get("standard_fields"), dict):
        for physical, pair in locale["standard_fields"].items():
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                fields[str(physical)] = _field_meta(str(physical), str(pair[0]), str(pair[1]))
        line_no = fields.get("LineNo")
    else:
        line_no = None
    for e in db.entries:
        if e.type == "LineNo" and isinstance(line_no, dict):
            physical = f"LineNo{e.code}"
            fields[physical] = _field_meta(
                physical, str(line_no["name"]), str(line_no["synonym"]), uuid=e.uuid
            )
    for physical, info in field_names.items():
        fields[physical] = info

    return {
        "format": "dt-tools-metadata-v1",
        "localized": bool(locale),
        "dbnames": {
            "entries": len(db.entries),
            "header_counts": db.header_counts,
            "unique_uuid": len(db.by_uuid),
        },
        "objects": objects,
        "tables": tables,
        "fields": fields,
    }

def save_catalog(catalog: dict[str, object], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")


def load_catalog(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def cmd_dbnames(args: argparse.Namespace) -> int:
    db = load_dbnames(Path(args.file))
    data = {
        "entries": len(db.entries),
        "header_counts": db.header_counts,
        "unique_uuid": len(db.by_uuid),
        "sample": [asdict(e) for e in db.entries[:20]],
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(f"entries={len(db.entries)} unique_uuid={len(db.by_uuid)} header={db.header_counts}")
        for e in db.entries[:20]:
            print(f"  {e.uuid} {e.type} {e.code}")
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {"entries": [asdict(e) for e in db.entries], "header_counts": db.header_counts},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        print(f"сохранено: {out}", file=sys.stderr)
    return 0


def cmd_dump(args: argparse.Namespace) -> int:
    raw = read_folder_file(Path(args.file), args.folder, args.name)
    if raw is None:
        print(f"файл {args.folder}/{args.name} не найден", file=sys.stderr)
        return 1
    data = inflate_raw(raw) if args.inflate else raw
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    print(f"{args.folder}/{args.name}: {len(raw)} -> {len(data)} bytes -> {out}")
    return 0


def cmd_catalog(args: argparse.Namespace) -> int:
    locale = load_locale(args.locale) if args.locale else None
    catalog = build_catalog(Path(args.file), locale=locale)
    if args.out:
        save_catalog(catalog, Path(args.out))
        print(
            f"каталог: объектов={len(catalog['objects'])}, таблиц={len(catalog['tables'])}, "
            f"полей={len(catalog['fields'])} -> {args.out}"
        )
    else:
        print(json.dumps(catalog, ensure_ascii=False, indent=2))
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    raw = read_folder_file(Path(args.file), "Config", args.name)
    if raw is None:
        print(f"Config/{args.name} не найден", file=sys.stderr)
        return 1
    tree = decode_config_tree(inflate_raw(raw))
    text = json.dumps(tree, ensure_ascii=False, separators=(",", ":") if args.compact else None)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"Config/{args.name}: дерево -> {out}")
    else:
        print(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dt_metadata", description="Метаданные .dt: DBNames и Config")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("dbnames")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    p.add_argument("--out")
    p.set_defaults(func=cmd_dbnames)

    p = sub.add_parser("dump")
    p.add_argument("file")
    p.add_argument("folder")
    p.add_argument("name")
    p.add_argument("--out", required=True)
    p.add_argument("--inflate", action="store_true")
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("catalog")
    p.add_argument("file")
    p.add_argument("--out")
    p.add_argument("--locale", help="необязательный JSON-файл локализации подписей")
    p.set_defaults(func=cmd_catalog)

    p = sub.add_parser("config")
    p.add_argument("file")
    p.add_argument("name")
    p.add_argument("--out")
    p.add_argument("--compact", action="store_true")
    p.set_defaults(func=cmd_config)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except MetadataError as err:
        print(f"ошибка: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
