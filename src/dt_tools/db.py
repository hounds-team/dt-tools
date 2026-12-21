#!/usr/bin/env python3
"""Полный потоковый парсер раздела DataBase файла выгрузки 1С (.dt, формат 1CIBDmpF3).

Работает без платформы 1С: распаковывает deflate-поток, читает DBSchema (описания таблиц
и подтаблиц) и строки таблиц. Данные не держатся в памяти целиком — строки отдаются потоково.

CLI:
  schema  <file.dt> [--filter TEXT] [--json]      — таблицы из DBSchema
  tables  <file.dt> [--json]                      — число строк по таблицам
  rows    <file.dt> <table> [--limit N] [--json]  — строки таблицы (имя из DBSchema)
  export  <file.dt> <table> --out out.jsonl       — экспорт таблицы в NDJSON
  find    <file.dt> <text> [--limit N]            — поиск подстроки по строкам таблиц
  verify  <file.dt>                               — проверка соответствия схемы и данных
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .reader import Reader


@dataclass(frozen=True)
class TypeSpec:
    code: str
    length: int
    precision: int = 0
    ref_table: str | None = None


@dataclass(frozen=True)
class FieldDef:
    name: str
    nullable: bool
    types: tuple[TypeSpec, ...]

    @property
    def primary_type(self) -> TypeSpec | None:
        return self.types[0] if self.types else None

    @property
    def is_virtual(self) -> bool:
        """Поле типа V (версия записи) физически в .dt не хранится."""
        return len(self.types) == 1 and self.types[0].code == "V"


@dataclass(frozen=True)
class TableDef:
    index: int
    name: str
    kind: str  # N — таблица, I — подтаблица
    number: int
    parent: str | None
    fields: tuple[FieldDef, ...]
    subtables: tuple[str, ...] = dc_field(default_factory=tuple)
    has_separator: bool = False

    @property
    def is_subtable(self) -> bool:
        return self.kind == "I"

    def dump_fields(self) -> list[FieldDef]:
        """Поля, реально присутствующие в строке дампа (без виртуальных V)."""
        return [f for f in self.fields if not f.is_virtual]

    def row_layout(self) -> list[str]:
        """Имена слотов строки в порядке значений (с учётом составных E и подтаблиц)."""
        names: list[str] = []
        if self.is_subtable:
            parent = self.parent or "Parent"
            names.extend([f"_{parent}_IDRREF", "__KEYFIELD"])
            if self.has_separator:
                names.append("__SEPARATOR")
        for f in self.fields:
            if f.is_virtual:
                continue
            codes = [t.code for t in f.types]
            if "E" in codes:
                names.append(f.name)
                idx = 0
                for t in f.types:
                    if t.code == "E":
                        continue
                    idx += 1
                    if t.code == "R" and t.ref_table is None:
                        names.append(f"{f.name}#{idx}_TREF")
                        names.append(f"{f.name}#{idx}_RREF")
                    elif t.code == "R":
                        names.append(f"{f.name}#{idx}_REF")
                    else:
                        names.append(f"{f.name}#{idx}_{t.code}")
            elif len(f.types) == 1 and f.types[0].code == "R" and f.types[0].ref_table is None:
                names.append(f"{f.name}_TREF")
                names.append(f"{f.name}_RREF")
            else:
                names.append(f.name)
        return names


# ---------------------------------------------------------------------------
# Чтение потока .dt


def reach_database(rd: Reader) -> None:
    """Дойти до начала верхнеуровневого объекта DataBase."""
    stack = []
    while True:
        b = rd.byte()
        closed = bool(b & 0x20)
        opened = bool(b & 0x40)
        val = rd.value(b)
        if closed and stack:
            stack.pop()
        if opened:
            lst = [val] if val is not None else []
            if not stack and lst and lst[0] == "DataBase":
                return
            stack.append(lst)
        elif val is not None and stack:
            stack[-1].append(val)


def parse_schema(rd: Reader):
    """Прочитать объект DBSchema -> (список описаний, активные frames).

    Структура DataBase: ['DataBase', [ [0, [N, desc1, ...]] ... ]] —
    списочно-описательный объект C открывается на глубине 4 с первым элементом N.
    """
    frames = [["DataBase"]]
    schema_frame = None
    while True:
        b = rd.byte()
        closed = bool(b & 0x20)
        opened = bool(b & 0x40)
        val = rd.value(b)
        done = None
        if closed:
            done = frames.pop()
            if frames:
                frames[-1].append(done)
            if done is schema_frame:
                return done, frames
        if opened:
            new = [val] if val is not None else []
            frames.append(new)
            if schema_frame is None and len(frames) == 4 and isinstance(val, int) and val > 0:
                schema_frame = new
        elif val is not None and frames:
            frames[-1].append(val)


def _type_spec(t: list) -> TypeSpec:
    code = chr(t[0]) if isinstance(t[0], int) else str(t[0])
    length = t[1] if len(t) > 1 and isinstance(t[1], int) else 0
    prec = t[2] if len(t) > 2 and isinstance(t[2], int) else 0
    ref = t[3] if len(t) > 3 and isinstance(t[3], str) else None
    return TypeSpec(code=code, length=length, precision=prec, ref_table=ref)


def _field_def(f: list) -> FieldDef:
    ftypes: list[TypeSpec] = []
    spec = f[2] if len(f) > 2 and isinstance(f[2], list) else []
    count = spec[0] if spec and isinstance(spec[0], int) else 0
    for t in spec[1 : 1 + count]:
        if isinstance(t, list):
            ftypes.append(_type_spec(t))
    return FieldDef(
        name=f[0] if isinstance(f[0], str) else str(f[0]),
        nullable=bool(f[1]) if len(f) > 1 else False,
        types=tuple(ftypes),
    )


def _table_def(desc: list, idx: int, has_separator: bool = False) -> TableDef:
    fields_raw = desc[4][1:] if len(desc) > 4 and isinstance(desc[4], list) else []
    fields = tuple(_field_def(f) for f in fields_raw if isinstance(f, list))
    subs = desc[5] if len(desc) > 5 and isinstance(desc[5], list) else []
    sub_names: list[str] = []
    if subs and isinstance(subs[0], int):
        for s in subs[1 : 1 + subs[0]]:
            if isinstance(s, list) and s and isinstance(s[0], str):
                sub_names.append(s[0])
    kind = chr(desc[1]) if isinstance(desc[1], int) else str(desc[1])
    parent = desc[3] if len(desc) > 3 and isinstance(desc[3], str) and desc[3] else None
    return TableDef(
        index=idx,
        name=desc[0] if isinstance(desc[0], str) else str(desc[0]),
        kind=kind,
        number=desc[2] if isinstance(desc[2], int) else 0,
        parent=parent,
        fields=fields,
        subtables=tuple(sub_names),
        has_separator=has_separator,
    )


def _has_separator(desc: list) -> bool:
    """У подтаблиц с разделителем в дескрипторе родителя заполнены и d[9], и d[10]."""
    def filled(i: int) -> bool:
        return i < len(desc) and isinstance(desc[i], list) and bool(desc[i]) and desc[i][0] != 0
    return filled(9) and filled(10)


def build_tables(schema: list) -> list[TableDef]:
    """Линейный порядок таблиц данных: основная таблица, затем её подтаблицы."""
    tables: list[TableDef] = []
    for desc in schema[1:]:
        if not isinstance(desc, list):
            continue
        main = _table_def(desc, len(tables))
        tables.append(main)
        sep = _has_separator(desc)
        subs = desc[5] if len(desc) > 5 and isinstance(desc[5], list) else []
        if subs and isinstance(subs[0], int):
            for s in subs[1 : 1 + subs[0]]:
                if isinstance(s, list) and s and isinstance(s[0], str):
                    tables.append(_table_def(s, len(tables), has_separator=sep))
    return tables


_DECIMAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _decode_noquotes(raw: object) -> object:
    """Значение после маркера 0x16: дробное число в виде строки -> Decimal."""
    if isinstance(raw, str) and _DECIMAL_RE.match(raw):
        return Decimal(raw)
    return raw


def decode_row(row: list) -> list[object]:
    """Строка дампа: последовательность пар flag(0/1) + значение -> список значений (None = null)."""
    vals: list[object] = []
    i = 0
    n = len(row)
    while i < n:
        flag = row[i]
        i += 1
        if flag == 1:
            if i < n:
                value = row[i]
                i += 1
                if value == "__noquotes__" and i < n:
                    value = _decode_noquotes(row[i])
                    i += 1
                vals.append(value)
            else:
                vals.append(None)
        elif flag == 0:
            vals.append(None)
        else:
            # на эмпирике флаги только 0/1; на всякий случай сохраняем как значение
            vals.append(flag)
    return vals


def iter_rows(rd: Reader, frames: list, on_table_begin=None, on_table_end=None):
    """Генератор (table_idx, decoded_row) для всех таблиц DataBase после DBSchema."""
    table_idx = -1
    while True:
        try:
            b = rd.byte()
        except EOFError:
            return
        closed = bool(b & 0x20)
        opened = bool(b & 0x40)
        val = rd.value(b)
        if closed:
            depth_closed = len(frames)
            frame = frames.pop()
            if depth_closed == 3:
                if on_table_end is not None:
                    on_table_end(table_idx)
            elif depth_closed == 4:
                yield table_idx, decode_row(frame)
            elif depth_closed > 4:
                if frames:
                    frames[-1].append(frame)
            elif depth_closed == 2 and not opened:
                return
        if opened:
            new = [val] if val is not None else []
            if len(frames) == 2:
                table_idx += 1
                if on_table_begin is not None:
                    on_table_begin(table_idx)
            frames.append(new)
        elif val is not None and frames:
            frames[-1].append(val)


class DtDatabase:
    """Ленивый доступ к DataBase .dt: схема + потоковый обход строк."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _open_schema(self):
        rd = Reader(self.path)
        reach_database(rd)
        schema, frames = parse_schema(rd)
        tables = build_tables(schema)
        return rd, frames, tables

    def tables(self) -> list[TableDef]:
        rd, _, tables = self._open_schema()
        rd.close()
        return tables

    def iter_rows(self):
        rd, frames, _tables = self._open_schema()
        try:
            yield from iter_rows(rd, frames)
        finally:
            rd.close()

    def iter_table(self, name: str):
        rd, frames, tables = self._open_schema()
        target = next((t for t in tables if t.name == name), None)
        if target is None:
            rd.close()
            raise KeyError(f"таблица '{name}' не найдена в DBSchema")
        layout = target.row_layout()
        try:
            for idx, row in iter_rows(rd, frames):
                if idx == target.index:
                    yield layout, row
        finally:
            rd.close()


# ---------------------------------------------------------------------------
# Осмысленное декодирование типов и метаданных

_ZERO_GUID = "00000000-0000-0000-0000-000000000000"
_TICKS_EPOCH = datetime(1, 1, 1)
_E_MARKER_TYPES = {2: "L", 3: "N", 4: "T", 5: "S", 6: "B", 8: "R"}


def ticks_to_datetime(value: object) -> str | object:
    """Дата-время 1С: 10000 тиков в секунду от 01.01.0001 -> ISO-строка."""
    if value in (None, 0):
        return None
    try:
        dt = _TICKS_EPOCH + timedelta(microseconds=int(value) * 100)
    except (OverflowError, TypeError, ValueError):
        return value
    return dt.isoformat(sep=" ")


def _guid_str(value: object) -> str | None:
    if isinstance(value, dict):
        value = value.get("guid")
    if value is None:
        return None
    s = str(value)
    if s in (_ZERO_GUID, "0", ""):
        return None
    return s


def _binary_bytes(raw: object) -> bytes | object:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, list):
        parts = []
        for x in raw:
            if isinstance(x, (bytes, bytearray)):
                parts.append(bytes(x))
            elif isinstance(x, list):
                b = _binary_bytes(x)
                if isinstance(b, (bytes, bytearray)):
                    parts.append(bytes(b))
        return b"".join(parts)
    return raw


def _ref_value(
    guid: object,
    target: str | None = None,
    number_to_table: dict[int, str] | None = None,
    tref: int | None = None,
    catalog: dict | None = None,
    ref_resolver: object | None = None,
) -> dict[str, object] | None:
    g = _guid_str(guid)
    if g is None:
        return None
    physical = target
    if physical is None and tref is not None and number_to_table:
        physical = number_to_table.get(int(tref))
    out: dict[str, object] = {"table": physical or tref, "id": g}
    if catalog and physical:
        meta = catalog.get("tables", {}).get(physical)
        if isinstance(meta, dict) and meta.get("full_name"):
            out["table_name"] = meta["full_name"]
    if ref_resolver is not None and physical:
        pres = ref_resolver.presentation(physical, g)  # type: ignore[attr-defined]
        if pres:
            out["presentation"] = pres
    return out


class RefResolver:
    """Индексы ID -> представление по всем таблицам DataBase за один проход."""

    def __init__(self, db: DtDatabase, tables: list[TableDef]):
        self.db = db
        self.tables = tables
        self.maps: dict[str, dict[str, str]] = {}

    def load(self) -> None:
        plans: dict[int, tuple[str, int, list[int]]] = {}
        for t in self.tables:
            layout = t.row_layout()
            pos = {n: i for i, n in enumerate(layout)}
            id_idx = pos.get("ID")
            if id_idx is None:
                continue
            cands = [pos[k] for k in ("Description", "Code", "Number") if k in pos]
            if not cands:
                for f in t.fields:
                    if f.primary_type and f.primary_type.code == "S" and f.name in pos:
                        cands.append(pos[f.name])
                        break
            if cands:
                plans[t.index] = (t.name, id_idx, cands)
        for idx, row in self.db.iter_rows():
            plan = plans.get(idx)
            if not plan:
                continue
            name, id_idx, cands = plan
            if id_idx >= len(row):
                continue
            g = _guid_str(row[id_idx])
            if not g:
                continue
            pres = ""
            for ci in cands:
                if ci < len(row) and isinstance(row[ci], str) and row[ci]:
                    pres = row[ci]
                    break
            if pres:
                self.maps.setdefault(name, {})[g] = pres

    def presentation(self, table: str, guid: str) -> str | None:
        return self.maps.get(table, {}).get(guid)


def decode_scalar(raw: object, spec: TypeSpec | None) -> object:
    if spec is None or raw is None:
        return raw
    code = spec.code
    if code == "T":
        return ticks_to_datetime(raw)
    if code == "L":
        return None if raw is None else bool(raw)
    if code == "B":
        return _binary_bytes(raw)
    if code == "V":
        return None
    return raw


def decode_typed_row(
    table: TableDef,
    row: list[object],
    catalog: dict | None = None,
    number_to_table: dict[int, str] | None = None,
    ref_resolver: object | None = None,
) -> dict[str, object]:
    """Строка DataBase -> {поле: значение} с декодированием дат, ссылок и E-полей."""
    out: dict[str, object] = {}
    pos = 0
    n = len(row)

    def get() -> object:
        nonlocal pos
        v = row[pos] if pos < n else None
        pos += 1
        return v

    if table.is_subtable:
        parent = table.parent or "Parent"
        out[f"_{parent}_IDRREF"] = get()
        out["__KEYFIELD"] = get()
        if table.has_separator:
            out["__SEPARATOR"] = get()

    for f in table.fields:
        if f.is_virtual:
            continue
        codes = [t.code for t in f.types]
        if "E" in codes:
            marker = get()
            variants: list[tuple[str, object]] = []
            for spec in f.types:
                if spec.code == "E":
                    continue
                if spec.code == "R" and spec.ref_table is None:
                    tref = get()
                    rref = get()
                    val = _ref_value(rref, None, number_to_table, int(tref) if isinstance(tref, int) else None, catalog, ref_resolver)
                elif spec.code == "R":
                    val = _ref_value(get(), spec.ref_table, number_to_table, None, catalog, ref_resolver)
                else:
                    val = decode_scalar(get(), spec)
                variants.append((spec.code, val))
            chosen = _E_MARKER_TYPES.get(marker)
            value: object = None
            if marker not in (1, None):
                if chosen is not None:
                    matching = [v for c, v in variants if c == chosen]
                    value = next((v for v in matching if v not in (None, 0, False, "", b"")), matching[0] if matching else None)
                else:
                    value = next((v for _c, v in variants if v not in (None, 0, False, "", b"")), None)
            out[f.name] = value
        elif len(f.types) == 1 and f.types[0].code == "R" and f.types[0].ref_table is None:
            tref = get()
            rref = get()
            out[f.name] = _ref_value(rref, None, number_to_table, int(tref) if isinstance(tref, int) else None, catalog, ref_resolver)
        elif len(f.types) == 1 and f.types[0].code == "R":
            out[f.name] = _ref_value(get(), f.types[0].ref_table, number_to_table, None, catalog, ref_resolver)
        else:
            raw = get()
            out[f.name] = decode_scalar(raw, f.primary_type)
    return out


def semantic_row(
    table: TableDef,
    row: list[object],
    catalog: dict | None = None,
    number_to_table: dict[int, str] | None = None,
    ref_resolver: object | None = None,
) -> dict[str, object]:
    """Как decode_typed_row, но ключи заменяются именами реквизитов из каталога 1С."""
    typed = decode_typed_row(table, row, catalog, number_to_table, ref_resolver)
    fields_meta = catalog.get("fields", {}) if catalog else {}
    out: dict[str, object] = {}
    for physical, value in typed.items():
        meta = fields_meta.get(physical) if isinstance(fields_meta, dict) else None
        name = meta.get("name") if isinstance(meta, dict) and meta.get("name") else physical
        key = str(name)
        if key in out:
            key = f"{key} ({physical})"
            i = 2
            while key in out:
                key = f"{name} ({physical}#{i})"
                i += 1
        out[key] = value
    return out


def _prepare_catalog(args: argparse.Namespace) -> dict | None:
    from .metadata import build_catalog, load_catalog, load_locale
    if getattr(args, "metadata", None):
        return load_catalog(Path(args.metadata))
    if getattr(args, "semantic", False):
        locale = load_locale(args.locale) if getattr(args, "locale", None) else None
        print("строю каталог метаданных из Config...", file=sys.stderr)
        return build_catalog(Path(args.file), locale=locale)
    return None


# ---------------------------------------------------------------------------
# CLI


def _clean(v: object) -> object:
    if isinstance(v, (bytes, bytearray)):
        return {"$bytes": bytes(v).hex()}
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, Decimal):
        return str(v)
    return v


def _row_to_dict(layout: list[str], row: list[object]) -> dict[str, object]:
    out: dict[str, object] = {}
    for i, val in enumerate(row):
        name = layout[i] if i < len(layout) else f"Fld_extra_{i}"
        out[name] = _clean(val)
    return out


def cmd_schema(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    if args.filter:
        rx = re.compile(args.filter, re.IGNORECASE)
        tables = [t for t in tables if rx.search(t.name)]
    if args.json:
        print(json.dumps([{
            "index": t.index, "name": t.name, "kind": t.kind, "number": t.number,
            "parent": t.parent, "fields": len(t.fields),
            "row_slots": len(t.row_layout()), "subtables": list(t.subtables),
        } for t in tables], ensure_ascii=False, indent=2))
        return 0
    print(f"tables: {len(tables)}")
    for t in tables:
        extra = f" parent={t.parent}" if t.parent else ""
        print(f"{t.index:5d} {t.kind} {t.name:28s} fields={len(t.fields):3d} slots={len(t.row_layout()):3d}{extra}")
    return 0


def cmd_tables(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    counts: dict[int, int] = {}
    for idx, _row in db.iter_rows():
        counts[idx] = counts.get(idx, 0) + 1
    out = []
    for t in tables:
        n = counts.get(t.index, 0)
        out.append({"index": t.index, "name": t.name, "kind": t.kind, "parent": t.parent, "rows": n})
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    nonempty = [x for x in out if x["rows"]]
    print(f"tables={len(out)} nonempty={len(nonempty)} rows_total={sum(x['rows'] for x in out)}")
    for x in nonempty:
        print(f"{x['index']:5d} {x['kind']} {x['name']:28s} rows={x['rows']}")
    return 0


def cmd_rows(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    target = next((t for t in tables if t.name == args.table), None)
    if target is None:
        raise KeyError(f"таблица '{args.table}' не найдена в DBSchema")
    catalog = _prepare_catalog(args)
    number_to_table = {t.number: t.name for t in tables if t.number}
    resolver = None
    if getattr(args, "resolve_refs", False):
        print("строю индексы представлений ссылок...", file=sys.stderr)
        resolver = RefResolver(db, tables)
        resolver.load()
    limit = args.limit if args.limit and args.limit > 0 else None
    for n, (layout, row) in enumerate(db.iter_table(args.table)):
        if getattr(args, "raw", False):
            data = _row_to_dict(layout, row)
        elif getattr(args, "semantic", False):
            data = semantic_row(target, row, catalog, number_to_table, resolver)
        else:
            data = decode_typed_row(target, row, catalog, number_to_table, resolver)
        if args.json:
            print(json.dumps(_clean(data), ensure_ascii=False, default=str))
        else:
            print(f"--- row {n}")
            for key, val in data.items():
                s = repr(_clean(val))
                if len(s) > 200:
                    s = s[:200] + "..."
                print(f"  {key!s:24s} = {s}")
        if limit is not None and n + 1 >= limit:
            break
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    target = next((t for t in tables if t.name == args.table), None)
    if target is None:
        raise KeyError(f"таблица '{args.table}' не найдена в DBSchema")
    catalog = _prepare_catalog(args)
    number_to_table = {t.number: t.name for t in tables if t.number}
    resolver = None
    if getattr(args, "resolve_refs", False):
        print("строю индексы представлений ссылок...", file=sys.stderr)
        resolver = RefResolver(db, tables)
        resolver.load()
    limit = args.limit if args.limit and args.limit > 0 else None
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out.open("w", encoding="utf-8") as fh:
        for n, (layout, row) in enumerate(db.iter_table(args.table), start=1):
            if getattr(args, "raw", False):
                data = _row_to_dict(layout, row)
            elif getattr(args, "semantic", False):
                data = semantic_row(target, row, catalog, number_to_table, resolver)
            else:
                data = decode_typed_row(target, row, catalog, number_to_table, resolver)
            fh.write(json.dumps(_clean(data), ensure_ascii=False, default=str) + "\n")
            if limit is not None and n >= limit:
                break
    print(f"exported {n} rows -> {out}")
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    term = args.text.lower()
    hits: dict[int, list[list[str]]] = {}
    for idx, row in db.iter_rows():
        strs = []
        stack = list(row)
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                strs.append(v)
            elif isinstance(v, list):
                stack.extend(v)
        matched = [s for s in strs if term in s.lower()]
        if matched:
            rec = hits.setdefault(idx, [])
            if len(rec) < args.limit:
                rec.append(matched[:6])
    print(f"tables with matches: {len(hits)}")
    for idx, samples in sorted(hits.items()):
        name = tables[idx].name if idx < len(tables) else "?"
        print(f"#{idx} {name} matches={len(samples)}")
        for s in samples[:3]:
            print("   ", [x[:120] for x in s])
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    db = DtDatabase(Path(args.file))
    tables = db.tables()
    counts: dict[int, int] = {}
    mismatches = 0
    bad_tables: dict[int, int] = {}
    for idx, row in db.iter_rows():
        counts[idx] = counts.get(idx, 0) + 1
        exp = len(tables[idx].row_layout()) if idx < len(tables) else -1
        if len(row) != exp:
            mismatches += 1
            bad_tables[idx] = bad_tables.get(idx, 0) + 1
    result: dict[str, object] = {
        "schema_tables": len(tables),
        "data_tables": len(counts),
        "rows_total": sum(counts.values()),
        "field_mismatches": mismatches,
        "tables_with_mismatches": len(bad_tables),
    }
    if bad_tables:
        result["examples"] = [
            {"table": tables[i].name if i < len(tables) else i, "rows": n}
            for i, n in sorted(bad_tables.items())[:20]
        ]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if mismatches == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dt_db", description="Парсер DataBase раздела .dt 1С")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("schema")
    p.add_argument("file")
    p.add_argument("--filter")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("tables")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_tables)

    p = sub.add_parser("rows")
    p.add_argument("file")
    p.add_argument("table")
    p.add_argument("--limit", type=int, default=5)
    p.add_argument("--json", action="store_true")
    p.add_argument("--semantic", action="store_true")
    p.add_argument("--metadata")
    p.add_argument("--locale")
    p.add_argument("--raw", action="store_true")
    p.add_argument("--resolve-refs", action="store_true")
    p.set_defaults(func=cmd_rows)

    p = sub.add_parser("export")
    p.add_argument("file")
    p.add_argument("table")
    p.add_argument("--out", required=True)
    p.add_argument("--limit", type=int)
    p.add_argument("--semantic", action="store_true")
    p.add_argument("--metadata")
    p.add_argument("--locale")
    p.add_argument("--raw", action="store_true")
    p.add_argument("--resolve-refs", action="store_true")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("find")
    p.add_argument("file")
    p.add_argument("text")
    p.add_argument("--limit", type=int, default=3)
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("verify")
    p.add_argument("file")
    p.set_defaults(func=cmd_verify)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except KeyError as err:
        print(f"ошибка: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
