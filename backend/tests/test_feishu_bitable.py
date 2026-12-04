"""飞书回传的列值拼装：国家/地区列按真实类型写。

默认这一列回的是语言码（en / vi / th），只有把 FEISHU_COUNTRY_FIELD_KIND 切回
country 才走旧的「ISO 码 → 中文选项名」映射。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest import mock

from app.config import settings
from app.services.feishu_bitable import country_label, language_field, record_fields

COUNTRY_FIELD = "国家/地区 - Team / Country"
LANGUAGE_FIELD = "语言 - Language"


class _KindCase(unittest.TestCase):
    """每个用例都把列语义恢复成默认的 language，避免被别的用例改脏。"""

    def setUp(self) -> None:
        self._kind = mock.patch.object(settings, "feishu_country_field_kind", "language")
        self._kind.start()
        self.addCleanup(self._kind.stop)
        self._language = mock.patch.object(settings, "feishu_field_language", "")
        self._language.start()
        self.addCleanup(self._language.stop)
        self._sent_at = datetime(2026, 12, 3, tzinfo=timezone.utc)


class CountryLabelTest(_KindCase):
    def test_known_code_maps_to_option_name(self) -> None:
        self.assertEqual(country_label("vn"), "越南 （Vietnam）")
        self.assertEqual(country_label(" AE "), "中东 （Mena）")

    def test_unknown_code_is_empty(self) -> None:
        self.assertEqual(country_label("RU"), "")
        self.assertEqual(country_label(""), "")


class LanguageColumnTest(_KindCase):
    def test_text_column_gets_language_code(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=self._sent_at,
            trace="活动",
            language="vi",
            types={COUNTRY_FIELD: 1},
        )
        self.assertEqual(fields[COUNTRY_FIELD], "vi")

    def test_language_code_falls_back_to_configured_name(self) -> None:
        # 列清单读不到时没有真实列名可用，退回配置里的基名（与实际表格不符时这行会被拒，
        # 但这时时间/链接列也一样退回基名，整行本来就是写不进去的）
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            language="en",
            types={},
        )
        self.assertEqual(fields["国家/地区"], "en")

    def test_multi_select_drops_language_code(self) -> None:
        # 多选列只认已有选项：语言码写进去整行会被拒，宁可不写
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            language="vi",
            types={COUNTRY_FIELD: 4},
        )
        self.assertNotIn(COUNTRY_FIELD, fields)

    def test_blank_language_leaves_column_empty(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            language="",
            types={COUNTRY_FIELD: 1},
        )
        self.assertNotIn(COUNTRY_FIELD, fields)

    def test_missing_language_falls_back_to_country_label(self) -> None:
        # 同列时语言判不出来就写国家名，不让已经拿到的国家信息丢在空单元格里
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="VN",
            language="",
            types={COUNTRY_FIELD: 1},
        )
        self.assertEqual(fields[COUNTRY_FIELD], "越南 （Vietnam）")


class SeparateLanguageColumnTest(_KindCase):
    """表格后面加了独立语言列（FEISHU_FIELD_LANGUAGE）时的写入位置。"""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(settings, "feishu_field_language", "语言")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_language_field_defaults_to_country_column(self) -> None:
        self.assertEqual(settings.feishu_field_language, "语言")
        self.assertEqual(language_field("language"), "语言")
        self.assertEqual(language_field("country"), "")

    def test_language_goes_to_its_own_column(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="VN",
            language="vi",
            types={COUNTRY_FIELD: 1, LANGUAGE_FIELD: 1},
        )
        self.assertEqual(fields[LANGUAGE_FIELD], "vi")
        self.assertEqual(fields[COUNTRY_FIELD], "越南 （Vietnam）")

    def test_empty_language_leaves_its_column_alone(self) -> None:
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="TH",
            language="",
            types={COUNTRY_FIELD: 1, LANGUAGE_FIELD: 1},
        )
        self.assertNotIn(LANGUAGE_FIELD, fields)
        self.assertEqual(fields[COUNTRY_FIELD], "泰国 （Thailand）")


class CountryCompatTest(_KindCase):
    def _use_country_kind(self) -> None:
        patcher = mock.patch.object(settings, "feishu_country_field_kind", "country")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_multi_select_gets_array(self) -> None:
        self._use_country_kind()
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=self._sent_at,
            trace="活动",
            country="VN",
            types={COUNTRY_FIELD: 4},
        )
        self.assertEqual(fields[COUNTRY_FIELD], ["越南 （Vietnam）"])

    def test_text_column_gets_string(self) -> None:
        self._use_country_kind()
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="TH",
            types={COUNTRY_FIELD: 1},
        )
        self.assertEqual(fields[COUNTRY_FIELD], "泰国 （Thailand）")

    def test_unknown_country_leaves_column_empty(self) -> None:
        self._use_country_kind()
        fields = record_fields(
            link="https://t.me/x/1",
            sent_at=None,
            trace="活动",
            country="RU",
            types={COUNTRY_FIELD: 4},
        )
        self.assertNotIn(COUNTRY_FIELD, fields)

    def test_unreadable_field_types_skip_country(self) -> None:
        self._use_country_kind()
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
