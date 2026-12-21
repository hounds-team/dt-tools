#!/usr/bin/env python3
"""CLI-разведчик .dt (выгрузка информационной базы 1С:Предприятие 8.3, формат 1CIBDmpF3).

Читает файл .dt без платформы 1С: распаковывает deflate-поток на лету и разбирает
бинарную скобочную запись (теги 0x00-0x1C, флаги OPEN/CLOSE/COMMA).

Команды:
  summary <file.dt>                  — сводка: разделы, таблицы Folder, пользователи
  list <file.dt> <folder>            — список файлов в Folder (Config, ConfigCAS, Files, Params, ...)
  extract <file.dt> <folder> <name>  — извлечь файл из Folder (--out PATH, по умолчанию ./<name>)
  search <file.dt> <text>            — поиск строки (UTF-16LE / UTF-8 / CP1251) в распакованном потоке
"""
from __future__ import annotations

import argparse
import json
import sys
import zlib
from pathlib import Path
from typing import Self

SKIP_BY_DEFAULT = {"DataBase"}


class DtError(Exception):
    pass


class Reader:
    """Потоковый читатель распакованного .dt + парсер бинарной скобочной записи."""

    _MIN_FREE = 131100  # хватает на максимальное строковое значение (0x18: до 65535 * 2 байт)

    def __init__(self, path: Path):
        self.fh = path.open("rb")
        header = self.fh.read(16)
        if not header.startswith(b"1CIBDmpF"):
            self.fh.close()
            raise DtError(f"{path}: не формат 1C DT (заголовок {header[:9]!r})")
        self.fh.seek(9)
        self.dec = zlib.decompressobj(-15)
        self.buf = bytearray()
        self.pos = 0
        self.eof = False

    def close(self) -> None:
        self.fh.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- байтовое чтение ---

    def _refill(self) -> None:
        while len(self.buf) - self.pos < self._MIN_FREE and not self.eof:
            chunk = self.fh.read(1 << 20)
            if chunk:
                out = self.dec.decompress(chunk)
            else:
                out = self.dec.flush()
                self.eof = True
            if out:
                if self.pos:
                    del self.buf[: self.pos]
                    self.pos = 0
                self.buf.extend(out)

    def _ensure(self) -> None:
        if len(self.buf) - self.pos < self._MIN_FREE and not self.eof:
            self._refill()
        if self.pos >= len(self.buf):
            raise EOFError

    def byte(self) -> int:
        self._ensure()
        b = self.buf[self.pos]
        self.pos += 1
        return b

    def _refill_until(self, n: int) -> None:
        while len(self.buf) - self.pos < n and not self.eof:
            chunk = self.fh.read(1 << 20)
            if chunk:
                out = self.dec.decompress(chunk)
            else:
                out = self.dec.flush()
                self.eof = True
            if out:
                if self.pos:
                    del self.buf[: self.pos]
                    self.pos = 0
                self.buf.extend(out)
        if len(self.buf) - self.pos < n:
            raise EOFError("unexpected end of stream")

    def take(self, n: int) -> bytes:
        if n == 0:
            return b""
        if n > len(self.buf) - self.pos:
            self._refill_until(n)
        out = bytes(self.buf[self.pos : self.pos + n])
        self.pos += n
        return out

    def discard(self, n: int) -> None:
        """Пропустить n байт без копирования."""
        if n == 0:
            return
        while n > 0:
            avail = len(self.buf) - self.pos
            if avail <= 0:
                self._ensure()
                avail = len(self.buf) - self.pos
            step = min(n, avail)
            self.pos += step
            n -= step

    # --- значения ---

    def _payload_len(self, b: int) -> tuple[str, int | None]:
        """(вид, длина) для значения без его чтения/декодирования."""
        tag = b & 0x1F
        if tag == 0:
            return ("none", 0)
        if tag <= 0x0A:
            return ("none", 0)
        if tag in (0x0B, 0x0C):
            return ("raw", self.byte())
        if tag in (0x0D, 0x0E):
            return ("raw", int.from_bytes(self.take(2), "little"))
        if tag in (0x0F, 0x10):
            return ("raw", int.from_bytes(self.take(4), "little"))
        if tag == 0x11:
            return ("raw", 8)
        if tag == 0x15:
            return ("raw", 16)
        if tag == 0x16:
            return ("none", 0)
        if tag == 0x17:
            return ("raw", self.byte() * 2)
        if tag == 0x18:
            return ("raw", int.from_bytes(self.take(2), "little") * 2)
        if tag == 0x19:
            return ("raw", int.from_bytes(self.take(8), "little") * 2)
        if tag == 0x1A:
            return ("str", self.byte())
        if tag == 0x1B:
            return ("str", int.from_bytes(self.take(2), "little"))
        if tag == 0x1C:
            return ("str", int.from_bytes(self.take(8), "little"))
        raise DtError(f"неизвестный тег {tag:#x}")

    def skip_payload(self, b: int) -> None:
        _kind, ln = self._payload_len(b)
        if ln:
            self.discard(ln)

    def value(self, b: int) -> object:
        tag = b & 0x1F
        if tag == 0:
            return None
        if tag <= 0x0A:
            return tag - 1
        if tag == 0x0B:
            return self.byte()
        if tag == 0x0C:
            return -self.byte()
        if tag == 0x0D:
            return int.from_bytes(self.take(2), "little")
        if tag == 0x0E:
            return -int.from_bytes(self.take(2), "little")
        if tag == 0x0F:
            return int.from_bytes(self.take(4), "little")
        if tag == 0x10:
            return -int.from_bytes(self.take(4), "little")
        if tag == 0x11:
            return int.from_bytes(self.take(8), "little", signed=True)
        if tag == 0x15:
            g = self.take(16)
            return {
                "guid": f"{int.from_bytes(g[0:4], 'little'):08x}-"
                f"{int.from_bytes(g[4:6], 'little'):04x}-"
                f"{int.from_bytes(g[6:8], 'little'):04x}-"
                f"{g[8:10].hex()}-{g[10:16].hex()}"
            }
        if tag == 0x16:
            return "__noquotes__"
        if tag == 0x17:
            ln = self.byte()
            return self.take(ln * 2).decode("utf-16le", "replace")
        if tag == 0x18:
            ln = int.from_bytes(self.take(2), "little")
            return self.take(ln * 2).decode("utf-16le", "replace")
        if tag == 0x19:
            ln = int.from_bytes(self.take(8), "little")
            return self.take(ln * 2).decode("utf-16le", "replace")
        if tag == 0x1A:
            return self._bytes_or_str(self.take(self.byte()))
        if tag == 0x1B:
            return self._bytes_or_str(self.take(int.from_bytes(self.take(2), "little")))
        if tag == 0x1C:
            return self._bytes_or_str(self.take(int.from_bytes(self.take(8), "little")))
        raise DtError(f"неизвестный тег {tag:#x}")

    @staticmethod
    def _bytes_or_str(raw: bytes) -> object:
        if all(0x20 <= c <= 0x7F for c in raw):
            return raw.decode("ascii")
        return bytes(raw)

    # --- верхний уровень ---

    def iter_top_objects(self, skip_kinds: set[str] | None = None):
        """Генератор верхнеуровневых объектов (каждый — список).

        Объекты из skip_kinds (по умолчанию DataBase — хвостовой раздел данных)
        не разворачиваются: возвращается {"kind": kind, "skipped": True}, чтение
        потока на этом прекращается (DataBase занимает остаток файла).
        """
        skip = SKIP_BY_DEFAULT if skip_kinds is None else set(skip_kinds)
        stack: list[list[object]] = []

        while True:
            try:
                b = self.byte()
            except EOFError:
                return
            closed = bool(b & 0x20)
            opened = bool(b & 0x40)
            val = self.value(b)

            if closed:
                if not stack:
                    return
                obj = stack.pop()
                if stack:
                    stack[-1].append(obj)
                else:
                    yield obj
                    if not opened:
                        continue
            if opened:
                lst = [val] if val is not None else []
                if not stack and lst and isinstance(lst[0], str) and lst[0] in skip:
                    yield {"kind": lst[0], "skipped": True}
                    return
                stack.append(lst)
            elif val is not None and stack:
                stack[-1].append(val)


# --- извлечение таблиц Row из объектов File ---


def _pair_values(row: list[object]) -> list[object]:
    """Ряд Folder: [1, value, 1, value, ...] -> [value, ...]."""
    out: list[object] = []
    i = 0
    while i + 1 < len(row):
        if row[i] in (0, 1):
            out.append(row[i + 1])
            i += 2
        else:
            i += 1
    return out


def _file_row(row: list[object]) -> dict | None:
    vals = _pair_values(row)
    if not vals or not isinstance(vals[0], str):
        return None
    name = vals[0]
    attrs = vals[3] if len(vals) > 3 and isinstance(vals[3], int) else 0
    size = vals[4] if len(vals) > 4 and isinstance(vals[4], int) else 0
    blob = vals[5] if len(vals) > 5 else None
    chunks: list[bytes] = []
    if isinstance(blob, list):
        for p in blob:
            if isinstance(p, (bytes, bytearray)):
                chunks.append(bytes(p))
            # встречается [0, ch1, ch2] — вложенность
            elif isinstance(p, list):
                for q in p:
                    if isinstance(q, (bytes, bytearray)):
                        chunks.append(bytes(q))
    if chunks:
        size = sum(len(c) for c in chunks)
    return {
        "name": name,
        "attrs": attrs,
        "size": size,
        "chunks": chunks,
        "blob_present": blob is not None,
    }


def _folder_files(obj: list[object]) -> list[dict]:
    if len(obj) < 3 or not isinstance(obj[2], list):
        return []
    rows = obj[2]
    out: list[dict] = []
    for item in rows:
        if isinstance(item, list):
            info = _file_row(item)
            if info is not None:
                out.append(info)
    return out


def iter_folder_files(path: Path, folder: str):
    """Потоково отдаёт файлы Folder без материализации всего списка строк.

    Возвращает dict как _file_row: name, attrs, size, chunks, blob_present.
    """
    with Reader(path) as rd:
        stack: list[object] = []
        target = False
        rows_depth: int | None = None
        while True:
            try:
                b = rd.byte()
            except EOFError:
                return
            closed = bool(b & 0x20)
            opened = bool(b & 0x40)
            val = rd.value(b)
            if closed:
                if not stack:
                    return
                frame = stack.pop()
                depth = len(stack) + 1
                if rows_depth is not None and depth == rows_depth + 1:
                    if isinstance(frame, list):
                        info = _file_row(frame)
                        if info is not None:
                            yield info
                elif rows_depth is not None and depth == rows_depth:
                    rows_depth = None
                elif stack:
                    stack[-1].append(frame)
                if depth == 1:
                    if target:
                        return
                    target = False
            if opened:
                depth = len(stack) + 1
                parent = stack[-1] if stack else None
                if (
                    depth == 2
                    and rows_depth is None
                    and isinstance(parent, list)
                    and len(parent) >= 2
                    and parent[0] == "Folder"
                    and parent[1] == folder
                ):
                    target = True
                    rows_depth = depth
                    stack.append(None)
                    continue
                new: list[object] = [val] if val is not None else []
                stack.append(new)
                if depth == 1 and isinstance(val, str) and val == "Folder":
                    target = False
            elif val is not None and stack:
                top = stack[-1]
                if isinstance(top, list):
                    top.append(val)
                elif top is None:
                    continue


def _count_rows(obj: list[object]) -> int:
    """Грубый подсчёт строк у UsersSpr/PasswordPolicies/..."""
    if len(obj) < 2 or not isinstance(obj[1], list):
        return 0
    rows = obj[1]
    return sum(1 for x in rows if isinstance(x, list) and x and x[0] in (0, 1))


# --- команды ---


def summarize(path: Path) -> dict:
    """Сводка по .dt с потоковым обходом Folder (без материализации строк в памяти)."""
    data: dict = {
        "file": str(path),
        "size_bytes": path.stat().st_size,
        "sections": [],
        "folders": {},
        "users": None,
        "other": {},
    }

    def add_top(obj: object) -> None:
        if not isinstance(obj, list) or not obj:
            data["sections"].append({"type": "raw", "value": str(obj)[:60]})
            return
        kind = obj[0] if isinstance(obj[0], str) else str(obj[0])
        data["sections"].append({"type": kind, "len": len(obj)})
        if kind in ("Users", "UsersSpr"):
            data["users"] = {"kind": kind, "rows": _count_rows(obj)}
        elif kind in ("PasswordPolicies", "CompromisedPasswords"):
            data["other"][kind] = _count_rows(obj)
        elif kind in ("CompatibilityMode", "CustomFlag"):
            data["other"][f"{kind}_{len(data['other'])}"] = [str(x)[:80] for x in obj[1:]]

    with Reader(path) as rd:
        stack: list[object] = []
        folder_frame: list[object] | None = None
        folder_name: str | None = None
        folder_files = 0
        folder_bytes = 0
        largest: list[dict[str, object]] = []
        rows_depth: int | None = None

        while True:
            try:
                b = rd.byte()
            except EOFError:
                break
            closed = bool(b & 0x20)
            opened = bool(b & 0x40)
            val = rd.value(b)

            if closed:
                if not stack:
                    break
                frame = stack.pop()
                depth = len(stack) + 1
                if rows_depth is not None and depth == rows_depth + 1:
                    if isinstance(frame, list):
                        info = _file_row(frame)
                        if info is not None:
                            folder_files += 1
                            folder_bytes += int(info["size"])
                            largest.append(
                                {"name": info["name"], "size": info["size"], "attrs": info["attrs"]}
                            )
                            largest.sort(key=lambda x: int(x["size"]), reverse=True)
                            del largest[5:]
                elif rows_depth is not None and depth == rows_depth and frame is None:
                    rows_depth = None
                elif frame is folder_frame:
                    name = folder_name or "?"
                    data["sections"].append({"type": "Folder", "len": 3})
                    data["folders"][name] = {
                        "files": folder_files,
                        "bytes": folder_bytes,
                        "largest": largest,
                    }
                    folder_frame = None
                    folder_name = None
                    folder_files = 0
                    folder_bytes = 0
                    largest = []
                elif depth == 1:
                    add_top(frame)
                elif stack and isinstance(stack[-1], list):
                    stack[-1].append(frame)

            if opened:
                depth = len(stack) + 1
                if depth == 1 and isinstance(val, str) and val == "DataBase":
                    data["sections"].append({"type": "DataBase", "skipped": True})
                    break
                if (
                    depth == 2
                    and rows_depth is None
                    and folder_frame is not None
                    and stack
                    and stack[-1] is folder_frame
                ):
                    rows_depth = depth
                    stack.append(None)
                    continue
                new: list[object] = [val] if val is not None else []
                stack.append(new)
                if depth == 1 and isinstance(val, str) and val == "Folder":
                    folder_frame = new
                    folder_name = None
                continue

            if val is not None and stack:
                top = stack[-1]
                if isinstance(top, list):
                    top.append(val)
                    if len(stack) == 1 and isinstance(val, str):
                        if val == "DataBase":
                            data["sections"].append({"type": "DataBase", "skipped": True})
                            break
                        if val == "Folder" and folder_frame is None:
                            folder_frame = top
                            folder_name = None
                    if (
                        folder_frame is top
                        and folder_name is None
                        and len(top) >= 2
                        and isinstance(top[1], str)
                    ):
                        folder_name = top[1]

    return data

def cmd_summary(args: argparse.Namespace) -> int:
    data = summarize(Path(args.file))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"file: {data['file']} ({data['size_bytes']} bytes)")
    print("sections:")
    for s in data["sections"]:
        print(f"  - {s}")
    print("folders:")
    for name, info in data["folders"].items():
        print(f"  - {name}: files={info['files']} bytes={info['bytes']}")
        for f in info["largest"]:
            print(f"      {f['size']:>12}  {f['name']}")
    if data["users"] is not None:
        print(f"users: {data['users']}")
    if data["other"]:
        print(f"other: {data['other']}")
    return 0


def _iter_folder_files(path: Path, folder: str):
    yield from iter_folder_files(path, folder)


def cmd_list(args: argparse.Namespace) -> int:
    files = list(_iter_folder_files(Path(args.file), args.folder))
    if args.pattern:
        files = [f for f in files if args.pattern.lower() in f["name"].lower()]
    if not args.all:
        files = sorted(files, key=lambda f: f["size"], reverse=True)[: args.top]
    else:
        files = sorted(files, key=lambda f: f["name"])
    print(f"{args.folder}: {len(files)} file(s)")
    for f in files:
        print(f"{f['size']:>12}  {f['name']}")
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    target = args.name
    exact = None
    prefix = None
    for f in iter_folder_files(Path(args.file), args.folder):
        if f["name"] == target:
            exact = f
            break
        if prefix is None and f["name"].startswith(target):
            prefix = f
    chosen = exact or prefix
    if not chosen:
        print(f"не найден файл '{target}' в Folder '{args.folder}'", file=sys.stderr)
        return 1
    if args.out:
        out = Path(args.out)
    else:
        out = Path(str(chosen["name"]).replace("\\", "/")).name or "file.bin"
    out.parent.mkdir(parents=True, exist_ok=True)
    blob = b"".join(chosen["chunks"])
    out.write_bytes(blob)
    print(f"extracted {chosen['name']} ({len(blob)} bytes) -> {out}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    text = args.text
    needles = [
        ("utf-16le", text.encode("utf-16le")),
        ("utf-8", text.encode("utf-8")),
        ("cp1251", text.encode("cp1251", "ignore")),
    ]
    path = Path(args.file)
    with path.open("rb") as fh:
        fh.read(9)
        dec = zlib.decompressobj(-15)
        pos_total = 0
        found = 0
        tail = b""
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                out = dec.flush()
                done = True
            else:
                out = dec.decompress(chunk)
                done = False
            if out:
                buf = tail + out
                base = pos_total - len(tail)
                for enc, needle in needles:
                    if not needle:
                        continue
                    start = 0
                    while True:
                        idx = buf.find(needle, start)
                        if idx < 0:
                            break
                        found += 1
                        if found <= args.limit:
                            ctx = buf[max(0, idx - 60) : idx + len(needle) + 80]
                            snippet = ctx.decode("utf-16le" if enc == "utf-16le" else "utf-8", "replace")
                            snippet = "".join(ch if ch.isprintable() else " " for ch in snippet)
                            print(f"[{enc}] offset={base + idx} :: {snippet}")
                        start = idx + len(needle)
                pos_total += len(out)
                tail = buf[-256:]
            if done:
                break
    print(f"matches: {found}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="dt_scout",
        description="CLI-разведчик .dt 1С (1CIBDmpF3), без платформы 1С",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("summary", help="сводка по файлу .dt")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_summary)

    p = sub.add_parser("list", help="список файлов в Folder")
    p.add_argument("file")
    p.add_argument("folder")
    p.add_argument("--pattern", help="фильтр по подстроке имени")
    p.add_argument("--top", type=int, default=30)
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("extract", help="извлечь файл из Folder")
    p.add_argument("file")
    p.add_argument("folder")
    p.add_argument("name")
    p.add_argument("--out", help="куда записать (по умолчанию ./<name>)")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("search", help="поиск строки в распакованном потоке")
    p.add_argument("file")
    p.add_argument("text")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_search)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except DtError as err:
        print(f"ошибка: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
