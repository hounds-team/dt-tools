import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dt_tools.db import (
    FieldDef,
    TableDef,
    TypeSpec,
    _has_separator,
    decode_row,
    decode_typed_row,
    semantic_row,
    ticks_to_datetime,
)


def field(name: str, *types: TypeSpec) -> FieldDef:
    return FieldDef(name=name, nullable=False, types=tuple(types))


def table(name: str, *fields: FieldDef, kind: str = "N", parent: str | None = None, sep: bool = False) -> TableDef:
    return TableDef(
        index=0,
        name=name,
        kind=kind,
        number=0,
        parent=parent,
        fields=tuple(fields),
        has_separator=sep,
    )


class DecodeRowTest(unittest.TestCase):
    def test_flags_and_nulls(self) -> None:
        self.assertEqual(decode_row([1, "a", 0, 1, 5]), ["a", None, 5])

    def test_noquotes_decimal(self) -> None:
        self.assertEqual(
            decode_row([1, "__noquotes__", "125789.16", 0]),
            [Decimal("125789.16"), None],
        )

    def test_noquotes_non_decimal_kept(self) -> None:
        self.assertEqual(decode_row([1, "__noquotes__", "abc"]), ["abc"])

    def test_empty_reference_parts_are_none(self) -> None:
        self.assertEqual(decode_row([0, 0]), [None, None])


class RowLayoutTest(unittest.TestCase):
    def test_untyped_reference_takes_two_slots(self) -> None:
        t = table("Journal", field("Document", TypeSpec("R", 0)))
        self.assertEqual(t.row_layout(), ["Document_TREF", "Document_RREF"])

    def test_typed_reference_takes_one_slot(self) -> None:
        t = table("Ref", field("Owner", TypeSpec("R", 0, 0, "Reference1")))
        self.assertEqual(t.row_layout(), ["Owner"])

    def test_composite_typed_and_untyped_reference(self) -> None:
        t = table(
            "Ref",
            field(
                "Fld1",
                TypeSpec("E", 0),
                TypeSpec("S", 10),
                TypeSpec("R", 0, 0, "Reference1"),
            ),
            field(
                "Fld2",
                TypeSpec("E", 0),
                TypeSpec("R", 0),
            ),
        )
        self.assertEqual(
            t.row_layout(),
            [
                "Fld1",
                "Fld1#1_S",
                "Fld1#2_REF",
                "Fld2",
                "Fld2#1_TREF",
                "Fld2#1_RREF",
            ],
        )

    def test_virtual_version_skipped(self) -> None:
        t = table("Ref", field("ID", TypeSpec("N", 5)), field("Version", TypeSpec("V", 0)))
        self.assertEqual(t.row_layout(), ["ID"])

    def test_subtable_separator_optional(self) -> None:
        t = table("VT1", field("LineNo", TypeSpec("N", 5)), kind="I", parent="Reference1")
        self.assertEqual(t.row_layout(), ["_Reference1_IDRREF", "__KEYFIELD", "LineNo"])
        t2 = table(
            "VT1",
            field("LineNo", TypeSpec("N", 5)),
            kind="I",
            parent="Reference1",
            sep=True,
        )
        self.assertEqual(
            t2.row_layout(),
            ["_Reference1_IDRREF", "__KEYFIELD", "__SEPARATOR", "LineNo"],
        )


class TypedDecodingTest(unittest.TestCase):
    def test_ticks_to_datetime(self) -> None:
        ticks = int((datetime(2024, 1, 2) - datetime(1, 1, 1)).total_seconds() * 10000)
        self.assertEqual(ticks_to_datetime(ticks), "2024-01-02 00:00:00")
        self.assertIsNone(ticks_to_datetime(0))

    def test_typed_row_dates_refs_and_bools(self) -> None:
        t = table(
            "Ref",
            field("ID", TypeSpec("R", 0, 0, "Reference1")),
            field("Marked", TypeSpec("L", 0)),
            field("Date_Time", TypeSpec("T", 0)),
            field("Fld1", TypeSpec("N", 10)),
        )
        ticks = int((datetime(2024, 1, 2) - datetime(1, 1, 1)).total_seconds() * 10000)
        row = [
            {"guid": "11111111-1111-1111-1111-111111111111"},
            1,
            ticks,
            42,
        ]
        typed = decode_typed_row(t, row, catalog={"tables": {"Reference1": {"full_name": "Справочник.Тест"}}})
        self.assertEqual(typed["ID"], {"table": "Reference1", "id": "11111111-1111-1111-1111-111111111111", "table_name": "Справочник.Тест"})
        self.assertIs(typed["Marked"], True)
        self.assertEqual(typed["Date_Time"], "2024-01-02 00:00:00")
        self.assertEqual(typed["Fld1"], 42)

    def test_composite_and_semantic_names(self) -> None:
        t = table(
            "Ref",
            field(
                "Fld1",
                TypeSpec("E", 0),
                TypeSpec("S", 10),
                TypeSpec("R", 0, 0, "Reference1"),
            ),
        )
        catalog = {
            "tables": {"Reference1": {"full_name": "Справочник.Тест"}},
            "fields": {"Fld1": {"name": "Доверитель"}},
        }
        row = [8, 0, {"guid": "22222222-2222-2222-2222-222222222222"}]
        typed = decode_typed_row(t, row, catalog=catalog)
        self.assertEqual(typed["Fld1"]["id"], "22222222-2222-2222-2222-222222222222")
        sem = semantic_row(t, row, catalog=catalog)
        self.assertIn("Доверитель", sem)


class SeparatorDetectionTest(unittest.TestCase):
    def test_both_parent_groups_filled(self) -> None:
        desc = [0] * 11
        desc[9] = [1, [[1, "Fld1"]]]
        desc[10] = [1, [[1, "Fld1"]]]
        self.assertTrue(_has_separator(desc))

    def test_only_one_parent_group_filled(self) -> None:
        desc = [0] * 11
        desc[9] = [1, [[1, "Fld1"]]]
        desc[10] = [0]
        self.assertFalse(_has_separator(desc))


if __name__ == "__main__":
    unittest.main()
