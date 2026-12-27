"""Licence questions that found nothing in the 2026-10-31 to 2026-12-26 usage log.

Three different things looked the same in the log: a brand that holds no licence, a word people
say for a device the licences name another way, and a word for a different kind of device. Only
the second one may return rows.
"""

import csv
import io
import zipfile
from datetime import datetime, timezone

import pytest

from taiwan_lab_mcp.adapters.tfda import TERM_INTERSECTION_WARNING, TFDAAdapter
from taiwan_lab_mcp.config import DataContext
from taiwan_lab_mcp.importers.tfda import TFDA_COLUMNS, build_tfda_snapshot
from taiwan_lab_mcp.rules.aliases import (
    DEVICE_ALIAS_RULE_VERSION,
    AliasRulesError,
    _parse_related_entries,
    apply_device_aliases,
    load_device_aliases,
    load_related_device_terms,
    related_device_terms,
)

PRESSURE = "衛部醫器輸壹登字第040001號"
PLATFORM = "衛部醫器輸壹登字第040002號"
INSOLE = "衛部醫器製壹登字第040003號"
FOOT_PRESSURE_WORDS = (
    "足壓",
    "足壓計",
    "足壓板",
    "足壓墊",
    "足壓檢測儀",
    "足壓分析儀",
    "足底壓力計",
    "足底壓力板",
    "足底壓力分析儀",
    "腳底壓力",
    "plantar pressure",
)


def _row(**values):
    # Kept in this file: the installed-wheel check imports each test module on its own.
    base = dict.fromkeys(TFDA_COLUMNS, "")
    base.update(
        {
            "有效日期": "2027/01/31",
            "發證日期": "2020/01/01",
            "許可證種類": "09",
            "醫療器材級數": "2",
            "申請商名稱": "合成申請商股份有限公司",
            "申請商統一編號": "00012345",
            "製造商名稱": "Synthetic Maker One",
            "製造廠廠址": "1 Test Road",
            "製造廠國別": "JP",
            "異動日期": "2026/09/10",
            "醫器主類別一": "B 血液學及病理學",
            "醫器次類別一": "B.9225 合成品項",
        }
    )
    base.update(values)
    return [base[name] for name in TFDA_COLUMNS]


def _zip_bytes(rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(list(TFDA_COLUMNS))
    writer.writerows(rows)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as handle:
        handle.writestr("68_2.csv", (chr(0xFEFF) + buffer.getvalue()).encode("utf-8"))
    return archive.getvalue()


def _adapter(tmp_path, rows):
    build_tfda_snapshot(_zip_bytes(rows), tmp_path)
    when = datetime(2026, 9, 14, 17, 0, tzinfo=timezone.utc)
    return TFDAAdapter(
        DataContext(mode="official_snapshot", data_root=tmp_path, clock=lambda: when)
    )


@pytest.fixture
def feet(tmp_path):
    physical = {"醫器主類別一": "O 物理醫學科學", "醫器次類別一": "O.1575 測力板"}
    return _adapter(
        tmp_path,
        [
            _row(
                許可證字號=PRESSURE,
                中文品名="合成足底壓力檢測儀",
                英文品名="Synthetic Foot Platform",
                **physical,
            ),
            _row(
                許可證字號=PLATFORM,
                中文品名="合成測力板",
                英文品名="Synthetic Force Platform",
                **physical,
            ),
            _row(
                許可證字號=INSOLE,
                中文品名="合成醫用鞋墊",
                英文品名="Synthetic Foot Insole",
                醫器主類別一="J 一般醫院及個人使用裝置",
                醫器次類別一="J.6280 醫用鞋墊",
            ),
        ],
    )


def _licenses(result):
    return {item.record.license_no_raw for item in result.items}


def _suggestions(result):
    return [note for note in result.notes if "可改查" in note]


@pytest.mark.parametrize("word", FOOT_PRESSURE_WORDS)
def test_foot_pressure_words_find_the_registered_name(feet, word):
    result = feet.list_matching_license_records(word)

    assert result.result_status == "ok"
    assert _licenses(result) == {PRESSURE}
    assert result.items[0].record.name_zh_raw == "合成足底壓力檢測儀"
    assert result.items[0].record.matched_by == ["name_zh"]
    assert _suggestions(result) == []


def test_every_foot_pressure_alias_is_locked_and_the_v2_entries_are_kept():
    makers, products = load_device_aliases()
    assert {alias for alias, queries in products.items() if queries == ("足底壓力",)} == set(
        FOOT_PRESSURE_WORDS
    )
    assert set(makers) == {"亞培", "羅氏", "西門子", "貝克曼", "賽默飛", "希森美康"}
    assert set(products) - set(FOOT_PRESSURE_WORDS) == {
        "新冠",
        "新冠肺炎",
        "武漢肺炎",
        "嚴重特殊傳染性肺炎",
    }


@pytest.mark.parametrize(
    "word",
    [
        "足部掃描器",
        "足底掃描儀",
        "Foot Scanner",
        "foot plantar scanner",
        "足部 掃描器",
        "foot-scanner",
        "3D Foot  Scanner",
    ],
)
def test_a_foot_scanner_stays_not_found_and_names_the_nearby_words(feet, word):
    """A pressure platform is not an optical scanner, so its licence must not be the answer."""

    result = feet.list_matching_license_records(word)

    assert result.result_status == "not_found"
    assert result.total_matches == 0
    assert result.items == []
    (note,) = _suggestions(result)
    assert "「足底壓力」（1 列）" in note
    assert "「測力板」（2 列）" in note
    assert "不可當成同一種產品" in note


def test_nearby_words_are_only_named_when_they_have_rows(tmp_path):
    adapter = _adapter(tmp_path, [_row(許可證字號=INSOLE, 中文品名="合成醫用鞋墊")])

    assert _suggestions(adapter.list_matching_license_records("足部掃描器")) == []


def test_filters_makers_and_real_hits_do_not_get_the_nearby_words(feet, tmp_path_factory):
    assert _suggestions(feet.list_matching_license_records("足部掃描器", main_category="A")) == []
    assert (
        _suggestions(feet.list_matching_license_records("足部掃描器", ivd_scope="included")) == []
    )
    assert _suggestions(feet.find_manufacturer("足部掃描器")) == []

    registered = _adapter(
        tmp_path_factory.mktemp("registered"),
        [
            _row(許可證字號=PLATFORM, 中文品名="合成足部掃描器"),
            _row(許可證字號=PRESSURE, 中文品名="合成足底壓力檢測儀"),
        ],
    )
    found = registered.list_matching_license_records("足部掃描器")
    assert _licenses(found) == {PLATFORM}
    assert _suggestions(found) == []


def test_another_device_carrying_both_words_is_shown_with_the_nearby_words(tmp_path):
    """A scanner with a foot switch is not a foot scanner; the rows come back with the note."""

    adapter = _adapter(
        tmp_path,
        [
            _row(
                許可證字號=PLATFORM,
                中文品名="合成超音波掃描儀",
                英文品名="Synthetic Scanner With Foot Switch",
            ),
            _row(許可證字號=PRESSURE, 中文品名="合成足底壓力檢測儀"),
        ],
    )

    result = adapter.list_matching_license_records("foot scanner")

    assert _licenses(result) == {PLATFORM}
    assert TERM_INTERSECTION_WARNING in result.warnings
    (note,) = _suggestions(result)
    assert "「足底壓力」（1 列）" in note
    assert "不可當成同一種產品" in note


@pytest.mark.parametrize("query", ["synthbrand3d", "synthbrand3d foot", "synthbrand foot platform"])
def test_an_unregistered_brand_is_not_answered_with_somebody_elses_licence(feet, query):
    """「foot」 alone matches rows here; the brand word matching nothing must still win."""

    assert feet.list_matching_license_records("foot").total_matches == 2
    result = feet.list_matching_license_records(query)

    assert result.result_status == "not_found"
    assert result.total_matches == 0
    assert TERM_INTERSECTION_WARNING not in result.warnings
    assert _suggestions(result) == []


def test_spacing_and_hyphens_do_not_hide_a_listed_term():
    listed = related_device_terms("足部掃描器")
    assert listed is not None
    for query in ("足部 掃描器", "foot-scanner", "FOOT SCANNER", "foot_scanner"):
        assert related_device_terms(query) == listed
    assert related_device_terms("足部掃描器廠牌") is None


def test_a_scanner_word_is_never_an_alias():
    related = load_related_device_terms()
    products = load_device_aliases()[1]
    assert related
    for term, entry in related.items():
        assert term not in products
        assert apply_device_aliases(term, fields=("name_zh", "name_en")) == (term,)
        assert entry.suggest


@pytest.mark.parametrize(
    "change",
    [
        {"rule_version": "wrong"},
        {"related_entries": []},
        {"related_entries": [{"terms": ["a"], "suggest": ["b"]}]},
        {"related_entries": [{"terms": ["A"], "suggest": ["b"], "difference": "x"}]},
        {"related_entries": [{"terms": ["a"], "suggest": [], "difference": "x"}]},
        {"related_entries": [{"terms": ["a"], "suggest": ["b"], "difference": " "}]},
        {"related_entries": [{"terms": ["a", "a"], "suggest": ["b"], "difference": "x"}]},
        {"related_entries": [{"terms": ["a"], "suggest": ["a"], "difference": "x"}]},
        {"related_entries": [{"terms": ["a b", "a-b"], "suggest": ["c"], "difference": "x"}]},
        {"related_entries": [{"terms": ["a"], "suggest": ["b", "b"], "difference": "x"}]},
    ],
)
def test_a_broken_related_table_stops_the_query(change):
    good = {
        "rule_version": DEVICE_ALIAS_RULE_VERSION,
        "related_entries": [{"terms": ["a"], "suggest": ["b"], "difference": "x"}],
    }
    assert _parse_related_entries(good, DEVICE_ALIAS_RULE_VERSION)["a"].suggest == ("b",)
    with pytest.raises(AliasRulesError):
        _parse_related_entries({**good, **change}, DEVICE_ALIAS_RULE_VERSION)


def test_a_related_term_may_not_also_be_a_product_alias():
    good = {
        "rule_version": DEVICE_ALIAS_RULE_VERSION,
        "related_entries": [{"terms": ["a b"], "suggest": ["c"], "difference": "x"}],
    }
    assert _parse_related_entries(good, DEVICE_ALIAS_RULE_VERSION, {"d"})
    with pytest.raises(AliasRulesError):
        _parse_related_entries(good, DEVICE_ALIAS_RULE_VERSION, {"a-b"})


def test_a_broken_related_table_stops_every_search_not_only_the_empty_ones(monkeypatch):
    from taiwan_lab_mcp.rules import aliases

    document = aliases._document(aliases.DEVICE_ALIAS_RULE, DEVICE_ALIAS_RULE_VERSION)
    broken = {key: value for key, value in document.items() if key != "related_entries"}
    monkeypatch.setattr(aliases, "_document", lambda rule, version: broken)
    load_device_aliases.cache_clear()
    try:
        with pytest.raises(AliasRulesError):
            load_device_aliases()
    finally:
        monkeypatch.undo()
        load_device_aliases.cache_clear()
        load_related_device_terms.cache_clear()
    assert load_device_aliases()[1]
