import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dt_tools.metadata import (
    DBNameEntry,
    DBNameIndex,
    decode_config_tree,
    inflate_raw,
    parse_brace_text,
    parse_dbnames_text,
    parse_name_pairs,
)


class DBNamesTest(unittest.TestCase):
    def test_parse_entries_and_headers(self) -> None:
        text = '''
        {2,
        {1,
        {00000000-0000-0000-0000-000000000000,"System",1},
        {11111111-1111-1111-1111-111111111111,"Reference",302}
        }
        }
        '''
        entries, counts = parse_dbnames_text(text)
        self.assertEqual(counts, [2, 1])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1].uuid, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(entries[1].type, "Reference")
        self.assertEqual(entries[1].code, 302)

    def test_index_lookup(self) -> None:
        entries = [
            DBNameEntry("00000000-0000-0000-0000-000000000000", "System", 1),
            DBNameEntry("a" * 8 + "-0000-0000-0000-000000000000", "Fld", 7806),
        ]
        idx = DBNameIndex.build(entries)
        self.assertEqual(idx.field_entry("Fld7806").code, 7806)  # type: ignore[union-attr]
        self.assertIsNone(idx.field_entry("Fld1"))
        self.assertEqual(idx.table_entry("System1").type, "System")  # type: ignore[union-attr]


class BraceParserTest(unittest.TestCase):
    def test_nested_values_and_escaped_quotes(self) -> None:
        tree = parse_brace_text('{2,{1,0,"Привет ""1С"""},true,42}')
        self.assertEqual(tree, [2, [1, 0, 'Привет "1С"'], "true", 42])

    def test_moxcel_header(self) -> None:
        data = b"MOXCEL\x00\x08\x00\x01\x00\n\x00\xef\xbb\xbf{8,1,10}"
        self.assertEqual(decode_config_tree(data), [8, 1, 10])


class NamesTest(unittest.TestCase):
    def test_parse_name_pairs_both_forms(self) -> None:
        text = (
            '{0,0,831d6822-c962-4388-a59d-29bff1468c0b},"Регистр",\r\n'
            '{1,"ru","Регистр сведений"},0\r\n'
            '{1,0,56f2851e-ed6a-40da-9cbf-8686fe0a24cd},"Доверитель",\r\n'
            '{1,"ru","Доверитель с ""кавычками"""}\r\n'
            '{1,0,56f2851e-ed6a-40da-9cbf-8686fe0a23cd},"Trustee",\r\n'
            '{1,"en","Trustee"}'
        )
        pairs = parse_name_pairs(text)
        self.assertEqual(pairs["831d6822-c962-4388-a59d-29bff1468c0b"], ("Регистр", "Регистр сведений"))
        self.assertEqual(
            pairs["56f2851e-ed6a-40da-9cbf-8686fe0a24cd"],
            ("Доверитель", 'Доверитель с "кавычками"'),
        )
        self.assertEqual(
            pairs["56f2851e-ed6a-40da-9cbf-8686fe0a23cd"],
            ("Trustee", "Trustee"),
        )

    def test_ru_locale_file(self) -> None:
        from dt_tools.metadata import load_locale
        locale = load_locale("ru")
        self.assertIn("Reference", locale["kind_labels"])
        self.assertIn("ID", locale["standard_fields"])
        direct = load_locale(Path(__file__).resolve().parents[1] / "src" / "dt_tools" / "locales" / "ru.json")
        self.assertEqual(locale, direct)

    def test_inflate_raw_and_plain(self) -> None:
        raw = b"{1}"
        packed = zlib.compress(raw)[2:-4]
        self.assertEqual(inflate_raw(packed), raw)
        self.assertEqual(inflate_raw(raw), raw)


if __name__ == "__main__":
    unittest.main()
