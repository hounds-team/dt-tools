import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dt_tools.reader import iter_folder_files, summarize


def enc(v: object) -> bytes:
    if isinstance(v, list):
        return b"\x40" + b"".join(enc(x) for x in v) + b"\x20"
    if isinstance(v, str):
        raw = v.encode("utf-16le")
        n = len(v)
        if n < 256:
            return bytes([0x17, n]) + raw
        return b"\x18" + n.to_bytes(2, "little") + raw
    if isinstance(v, int):
        if 0 <= v <= 9:
            return bytes([v + 1])
        if 0 <= v <= 255:
            return bytes([0x0B, v])
        if 0 <= v <= 65535:
            return b"\x0d" + v.to_bytes(2, "little")
        return b"\x11" + v.to_bytes(8, "little", signed=True)
    if isinstance(v, bytes):
        if len(v) < 256:
            return bytes([0x1A, len(v)]) + v
        return b"\x1b" + len(v).to_bytes(2, "little") + v
    raise TypeError(type(v))


def make_dt(objects: list[object]) -> bytes:
    raw = b"".join(enc(x) for x in objects)
    co = zlib.compressobj(wbits=-15)
    return b"1CIBDmpF3" + co.compress(raw) + co.flush()


class ReaderFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        payload = b"\x00\xff\xfe\x01"
        row = [1, "hello.bin", 1, 0, 1, 0, 1, 0, 1, len(payload), 1, [0, payload]]
        folder = ["Folder", "Params", [0, row]]
        self.data = make_dt([["CompatibilityMode", 80327], folder])
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "mini.dt"
        self.path.write_bytes(self.data)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_iter_folder_files_streaming(self) -> None:
        files = list(iter_folder_files(self.path, "Params"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["name"], "hello.bin")
        self.assertEqual(files[0]["size"], 4)
        self.assertEqual(b"".join(files[0]["chunks"]), b"\x00\xff\xfe\x01")

    def test_summary_streaming(self) -> None:
        info = summarize(self.path)
        self.assertEqual(info["folders"]["Params"]["files"], 1)
        self.assertEqual(info["folders"]["Params"]["bytes"], 4)
        self.assertEqual(info["folders"]["Params"]["largest"][0]["name"], "hello.bin")
        self.assertEqual(info["sections"][0]["type"], "CompatibilityMode")


if __name__ == "__main__":
    unittest.main()
