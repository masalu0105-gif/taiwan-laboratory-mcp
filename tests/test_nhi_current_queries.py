from datetime import datetime

import pytest

from taiwan_lab_mcp import server
from taiwan_lab_mcp.adapters.nhi import NHIAdapter
from taiwan_lab_mcp.config import DataContext
from taiwan_lab_mcp.importers.nhi import NHI_COLUMNS, build_nhi_snapshot
from taiwan_lab_mcp.stores import read_nhi_state


@pytest.fixture(scope="module")
def period_snapshot(tmp_path_factory):
    root = tmp_path_factory.mktemp("nhi-period-queries")
    rows = [
        "09006C,210,20270101,20270131,,新版名稱,新期備註",
        "09006C,200,20261201,20261231,,舊版名稱,舊期備註",
    ]
    build_nhi_snapshot(("\ufeff" + "\n".join([",".join(NHI_COLUMNS), *rows])).encode(), root)
    return root


@pytest.mark.parametrize(
    "instant, points, name, note, source_row",
    [
        ("2026-12-31T15:59:59+00:00", 200, "舊版名稱", "舊期備註", 3),
        ("2026-12-31T16:00:00+00:00", 210, "新版名稱", "新期備註", 2),
    ],
)
def test_registered_current_queries_select_the_taipei_period(
    period_snapshot, monkeypatch, instant, points, name, note, source_row
):
    context = DataContext(
        "official_snapshot", period_snapshot, lambda: datetime.fromisoformat(instant)
    )
    monkeypatch.setattr(server, "nhi", NHIAdapter(context))
    for result in (
        server.get_points("09006C"),
        server.get_payment_rule("09006C"),
        server.search_lab_code("09006C"),
        server.search_payment_items("版名稱"),
    ):
        assert result.total_matches == 1
        item = result.items[0]
        assert item.record.points == points and item.record.name_zh_raw == name
        assert item.evidence[0].locator.source_row_number == source_row
    assert server.get_payment_rule("09006C").items[0].record.note_raw == note
    assert len(read_nhi_state(period_snapshot).rows) == 2
    assert (
        server.get_points("09006C", as_of="2026-12-31").result_status
        == "historical_query_unsupported"
    )


@pytest.mark.parametrize("instant", ["2026-11-15T12:00:00+08:00", "2027-02-01T00:00:00+08:00"])
def test_queries_with_no_current_period_return_no_record(period_snapshot, monkeypatch, instant):
    context = DataContext(
        "official_snapshot", period_snapshot, lambda: datetime.fromisoformat(instant)
    )
    monkeypatch.setattr(server, "nhi", NHIAdapter(context))
    for result in (
        server.get_points("09006C"),
        server.get_payment_rule("09006C"),
        server.search_lab_code("09006C"),
        server.search_payment_items("版名稱"),
    ):
        assert result.total_matches == 0 and result.items == []
