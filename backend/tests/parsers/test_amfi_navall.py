"""Tests for the AMFI NAVAll parser (PRD §F7 NAV snapshot).

* Snapshot test parses a committed trimmed NAVAll excerpt (header + category/AMC
  headers + blank lines + scheme rows) against frozen expected JSON — exercising the
  data-row filter, both ISIN columns, and date/NAV parsing in one shot.
* Unit tests cover header/AMC/blank skipping, the reinvest column, the N.A.-NAV and
  bad-date skip-with-warning paths, bad encoding, and the empty-body guard.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from app.parsers import AmfiParseError, build_isin_index, parse_navall

FIXTURES = Path(__file__).parent.parent / "fixtures" / "amfi_navall"

_HEADER = (
    "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;"
    "Scheme Name;Net Asset Value;Date"
)


def _serialize(rows: list[Any]) -> list[dict[str, Any]]:
    """Render AmfiNavRow rows into the JSON-snapshot shape (Decimal/ date as str)."""
    out: list[dict[str, Any]] = []
    for r in rows:
        d = asdict(r)
        d["nav"] = str(r.nav)
        d["nav_date"] = r.nav_date.isoformat()
        out.append(d)
    return out


def _navall(*data_rows: str) -> bytes:
    return ("\n".join([_HEADER, *data_rows]) + "\n").encode("utf-8")


def test_navall_snapshot() -> None:
    raw = (FIXTURES / "navall_sample.txt").read_bytes()
    expected = json.loads((FIXTURES / "navall_sample.expected.json").read_text("utf-8"))
    rows, warnings = parse_navall(raw)
    assert warnings == []
    assert _serialize(rows) == expected


def test_skips_header_category_amc_and_blank_lines() -> None:
    raw = (
        f"{_HEADER}\n"
        "\n"
        "Open Ended Schemes(Equity Scheme - Index Funds)\n"
        "\n"
        "Some AMC Mutual Fund\n"
        "\n"
        "120503;INF179KC1979;-;HDFC Index Fund;245.6789;20-Jun-2026\n"
    ).encode()
    rows, warnings = parse_navall(raw)
    assert warnings == []
    assert [r.scheme_code for r in rows] == ["120503"]
    assert rows[0].isin_growth == "INF179KC1979"
    assert rows[0].isin_reinvest is None  # '-' → None


def test_both_isin_columns_captured() -> None:
    rows, _ = parse_navall(
        _navall("119551;INF209KA12Z1;INF209KA13Z9;ABSL Fund;105.9219;20-Jun-2026")
    )
    assert rows[0].isin_growth == "INF209KA12Z1"
    assert rows[0].isin_reinvest == "INF209KA13Z9"


def test_non_numeric_nav_skipped_with_warning() -> None:
    rows, warnings = parse_navall(
        _navall(
            "120503;INF179KC1979;-;HDFC Index Fund;245.6789;20-Jun-2026",
            "999999;INF000000001;-;No NAV Fund;N.A.;20-Jun-2026",
        )
    )
    assert [r.scheme_code for r in rows] == ["120503"]
    assert warnings == ["scheme 999999: non-numeric NAV"]


@pytest.mark.parametrize("nav", ["0.0000", "-5.1000", "NaN", "Infinity"])
def test_zero_negative_or_non_finite_nav_skipped_with_warning(nav: str) -> None:
    rows, warnings = parse_navall(
        _navall(
            "120503;INF179KC1979;-;HDFC Index Fund;245.6789;20-Jun-2026",
            f"999999;INF000000001;-;Bad NAV Fund;{nav};20-Jun-2026",
        )
    )
    assert [r.scheme_code for r in rows] == ["120503"]
    assert warnings == ["scheme 999999: NAV is not a positive number"]


def test_unparseable_date_skipped_with_warning() -> None:
    rows, warnings = parse_navall(
        _navall(
            "120503;INF179KC1979;-;HDFC Index Fund;245.6789;20-Jun-2026",
            "888888;INF000000002;-;Bad Date Fund;100.0;2026-06-20",  # ISO, not DD-Mon-YYYY
        )
    )
    assert [r.scheme_code for r in rows] == ["120503"]
    assert warnings == ["scheme 888888: unparseable date"]


def test_bad_encoding_raises() -> None:
    with pytest.raises(AmfiParseError, match="UTF-8"):
        parse_navall(b"\xff\xfe;not;utf8;bytes;here;now")


def test_eight_column_amfi_layout() -> None:
    header = (
        "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;"
        "Scheme Name;Plan;Option;Net Asset Value;Date"
    )
    raw = (
        f"{header}\n"
        "135762;INF846K01WO1;-;Axis Children's Fund;Direct Plan;Growth Option;"
        "31.0558;18-Nov-2026\n"
        "135763;INF846K01WS2;INF846K01WQ6;Axis Children's Fund;Direct Plan;"
        "IDCW Option;28.6621;18-Nov-2026\n"
    ).encode()
    rows, warnings = parse_navall(raw)
    assert warnings == []
    assert len(rows) == 2
    assert rows[0].scheme_code == "135762"
    assert rows[0].isin_growth == "INF846K01WO1"
    assert rows[0].isin_reinvest is None
    assert rows[0].scheme_name == "Axis Children's Fund - Direct Plan - Growth Option"
    assert str(rows[0].nav) == "31.0558"
    assert rows[0].nav_date.isoformat() == "2026-11-18"

    assert rows[1].scheme_code == "135763"
    assert rows[1].isin_growth == "INF846K01WS2"
    assert rows[1].isin_reinvest == "INF846K01WQ6"
    assert rows[1].scheme_name == "Axis Children's Fund - Direct Plan - IDCW Option"


def test_empty_body_raises() -> None:
    with pytest.raises(AmfiParseError, match="no NAV rows"):
        parse_navall(f"{_HEADER}\n\nSome AMC Mutual Fund\n".encode())


@pytest.mark.parametrize(
    ("abbr", "month"),
    [
        ("Jan", 1),
        ("Feb", 2),
        ("Mar", 3),
        ("Apr", 4),
        ("May", 5),
        ("Jun", 6),
        ("Jul", 7),
        ("Aug", 8),
        ("Sep", 9),
        ("Oct", 10),
        ("Nov", 11),
        ("Dec", 12),
    ],
)
@pytest.mark.parametrize("case", [str, str.upper, str.lower])
def test_every_month_abbreviation_parses_in_any_case(abbr: str, month: int, case) -> None:
    rows, warnings = parse_navall(_navall(f"120503;INF179KC1979;-;Fund;10.0;07-{case(abbr)}-2026"))
    assert warnings == []
    assert rows[0].nav_date.month == month
    assert rows[0].nav_date.day == 7


def test_month_name_that_is_not_an_abbreviation_is_unparseable() -> None:
    rows, warnings = parse_navall(
        _navall(
            "120503;INF179KC1979;-;Fund;10.0;07-Jun-2026",
            "120504;INF179KC1980;-;Other;10.0;07-Xyz-2026",
        )
    )
    assert [r.scheme_code for r in rows] == ["120503"]
    assert warnings == ["scheme 120504: unparseable date"]


def test_ambiguous_isin_skipped() -> None:
    rows, _ = parse_navall(
        _navall(
            "119551;INFDUP0000001;-;Fund A;100.0000;20-Jun-2026",
            "119552;INFDUP0000001;-;Fund B;200.0000;20-Jun-2026",
            "119553;INFOK00000001;-;Fund C;50.0000;20-Jun-2026",
        )
    )
    index = build_isin_index(rows)
    assert "INFDUP0000001" not in index.by_isin
    assert index.ambiguous == frozenset({"INFDUP0000001"})
    assert index.by_isin["INFOK00000001"].scheme_code == "119553"
    # Withholding the ISIN does not drop the schemes themselves.
    assert {"119551", "119552"} <= index.by_code.keys()


def test_same_isin_on_two_scheme_codes_is_ambiguous_even_with_equal_navs() -> None:
    rows, _ = parse_navall(
        _navall(
            "119551;INFDUP0000001;-;Fund A;100.0000;20-Jun-2026",
            "119552;INFDUP0000001;-;Fund B;100.0000;20-Jun-2026",
        )
    )
    index = build_isin_index(rows)
    assert "INFDUP0000001" not in index.by_isin
    assert index.ambiguous == frozenset({"INFDUP0000001"})


def test_same_scheme_code_repeated_keeps_one_row() -> None:
    rows, _ = parse_navall(
        _navall(
            "119551;INFDUP0000001;-;Fund A;100.0000;19-Jun-2026",
            "119551;INFDUP0000001;-;Fund A;100.0000;20-Jun-2026",
        )
    )
    index = build_isin_index(rows)
    assert index.by_isin["INFDUP0000001"].nav_date.isoformat() == "2026-06-20"
    assert index.ambiguous == frozenset()


def test_same_isin_in_both_columns_of_one_scheme_is_not_ambiguous() -> None:
    rows, _ = parse_navall(_navall("119551;INFDUP0000001;INFDUP0000001;Fund A;100.0;20-Jun-2026"))
    index = build_isin_index(rows)
    assert index.by_isin["INFDUP0000001"].scheme_code == "119551"
    assert index.ambiguous == frozenset()


def test_index_covers_both_isin_columns_and_scheme_code() -> None:
    rows, _ = parse_navall(
        _navall("119551;INF209KA12Z1;INF209KA13Z9;ABSL Fund;105.9219;20-Jun-2026")
    )
    index = build_isin_index(rows)
    assert index.by_isin["INF209KA12Z1"] is index.by_isin["INF209KA13Z9"]
    assert index.by_code["119551"].scheme_name == "ABSL Fund"
    assert "000000" not in index.by_code
