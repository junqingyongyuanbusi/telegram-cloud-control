"""飞书回传的列值拼装：国家/地区列按真实类型写，未知国家码留空。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from app.services.feishu_bitable import country_label, record_fields

COUNTRY_FIELD = "国家/地区 - Team / Country"


class CountryLabelTest(unittest.TestCase):
    def test_known_code_maps_to_option_name(self) -> None:
        self.assertEqual(country_label("vn"), "越南 （Vietnam）")
        self.assertEqual(country_label(" AE "), "中东 （Mena）")

    def test_unknown_code_is_empty(self) -> None:
        self.assertEqual(country_label("RU"), "")
        self.assertEqual(country_label(""), "")


class RecordFieldsTest(unittest.TestCase):
    def test_multi_select_gets_array(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
            trace="活动",
            country="VN",
            types={COUNTRY_FIELD: 4},
        )
        self.assertEqual(fields[COUNTRY_FIELD], ["越南 （Vietnam）"])

    def test_text_column_gets_string(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="TH",
            types={COUNTRY_FIELD: 1},
        )
        self.assertEqual(fields[COUNTRY_FIELD], "泰国 （Thailand）")

    def test_unknown_country_leaves_column_empty(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="RU",
            types={COUNTRY_FIELD: 4},
        )
        self.assertNotIn(COUNTRY_FIELD, fields)

    def test_unreadable_field_types_skip_country(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="VN",
            types={},
        )
        self.assertNotIn(COUNTRY_FIELD, fields)


if __name__ == "__main__":
    unittest.main()
