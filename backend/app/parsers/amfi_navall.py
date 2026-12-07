"""AMFI NAVAll parser (PRD §F7 — mutual-fund NAV snapshot).

Pure: ``bytes`` → ``list[AmfiNavRow]`` + per-row skip warnings. No DB, no logging,
no network — the caller (the price sync's AMFI source) fetches the file and owns I/O.

AMFI publishes every open-/closed-ended scheme's latest NAV as one semicolon-delimited
text file (``portal.amfiindia.com/spages/NAVAll.txt``). The layout is hierarchical:

    Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date
    <blank>
    Open Ended Schemes(Debt Scheme - ...)        <- category header (no ';')
    <blank>
    Aditya Birla Sun Life Mutual Fund            <- AMC header (no ';')
    <blank>
    119551;INF209KA12Z1;INF209KA13Z9;... ;105.9219;19-Jun-2026   <- data row (6 ';' fields)

A **data row** is the only thing we keep: a ``;``-separated line (6 or 8 fields) whose first
field is a numeric scheme code. The header, blank lines, category headers, and AMC-name
headers all fail that test and are skipped — no fragile section-state machine needed.

**Two ISIN columns.** Field 2 is the growth/payout ISIN, field 3 the dividend-reinvestment
ISIN (often ``-``). A holding's ISIN may be either, so the index covers both.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from app.parsers.base import ParserError

_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}


class AmfiParseError(ParserError):
    """File-level AMFI NAVAll failure: bad encoding or zero usable NAV rows.

    The price sync's AMFI source treats it like a fetch failure, distinct from a
    per-row skip warning.
    """


@dataclass(frozen=True, slots=True)
class AmfiNavRow:
    """One scheme's latest NAV. ``isin_growth`` = the growth/payout ISIN (field 2),
    ``isin_reinvest`` = the dividend-reinvestment ISIN (field 3); either may be ``None``."""

    scheme_code: str
    isin_growth: str | None
    isin_reinvest: str | None
    scheme_name: str
    nav: Decimal
    nav_date: date


@dataclass(frozen=True, slots=True)
class AmfiIndex:
    """NAVAll rows looked up by ISIN or scheme code.

    ``ambiguous`` holds the ISINs withheld from ``by_isin`` because more than one scheme
    code carries them.
    """

    by_isin: dict[str, AmfiNavRow]
    by_code: dict[str, AmfiNavRow]
    ambiguous: frozenset[str]


def _parse_nav_date(raw: str) -> date | None:
    """``06-Mar-2026`` -> date. By hand, because ``%b`` follows the process locale."""
    parts = raw.strip().split("-")
    if len(parts) != 3:
        return None
    day, month, year = parts
    if len(year) != 4 or month.lower() not in _MONTHS:
        return None
    try:
        return date(int(year), _MONTHS[month.lower()], int(day))
    except ValueError:
        return None


def _isin_or_none(cell: str) -> str | None:
    """Normalise an ISIN cell — ``-`` / blank → ``None``, else upper-cased."""
    s = cell.strip().upper()
    return None if not s or s == "-" else s


def parse_navall(raw: bytes) -> tuple[list[AmfiNavRow], list[str]]:
    """Parse an AMFI NAVAll body into rows + PII-safe skip warnings.

    Warnings are ``"scheme <code>: <reason>"`` — code + reason only, never the raw
    line (scheme codes / ISINs are public reference data, but keep the shape uniform
    with the other parsers).

    Raises:
        AmfiParseError: the bytes aren't UTF-8, or no usable NAV rows were found
            (empty / garbage body — the caller treats this as a source failure).
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise AmfiParseError("AMFI NAVAll is not valid UTF-8 text") from e

    rows: list[AmfiNavRow] = []
    warnings: list[str] = []
    for line in text.splitlines():
        fields = line.split(";")
        # A data row is 6 or 8 ';'-fields with a numeric scheme code. AMFI publishes
        # both layouts (historical 6 fields: Scheme Code, ISIN Growth, ISIN Reinvest,
        # Scheme Name, NAV, Date; newer 8 fields: Scheme Code, ISIN Growth, ISIN Reinvest,
        # Scheme Name, Plan, Option, NAV, Date). The header, blank lines, category
        # headers and AMC names all fail this.
        if len(fields) not in (6, 8):
            continue
        scheme_code = fields[0].strip()
        if not scheme_code.isdigit():
            continue

        if len(fields) == 6:
            scheme_name = fields[3].strip()
            nav_raw = fields[4].strip().replace(",", "")
            date_raw = fields[5].strip()
        else:
            parts = [
                p.strip()
                for p in (fields[3], fields[4], fields[5])
                if p.strip() and p.strip() != "-"
            ]
            scheme_name = " - ".join(parts) if parts else fields[3].strip()
            nav_raw = fields[6].strip().replace(",", "")
            date_raw = fields[7].strip()

        try:
            nav = Decimal(nav_raw)
        except InvalidOperation:
            warnings.append(f"scheme {scheme_code}: non-numeric NAV")
            continue
        # Check is_finite first: ordering comparisons on a NaN Decimal raise.
        if not nav.is_finite() or nav <= 0:
            warnings.append(f"scheme {scheme_code}: NAV is not a positive number")
            continue

        nav_date = _parse_nav_date(date_raw)
        if nav_date is None:
            warnings.append(f"scheme {scheme_code}: unparseable date")
            continue

        rows.append(
            AmfiNavRow(
                scheme_code=scheme_code,
                isin_growth=_isin_or_none(fields[1]),
                isin_reinvest=_isin_or_none(fields[2]),
                scheme_name=scheme_name,
                nav=nav,
                nav_date=nav_date,
            )
        )

    if not rows:
        raise AmfiParseError("no NAV rows found in AMFI NAVAll body")
    return rows, warnings


def build_isin_index(rows: list[AmfiNavRow]) -> AmfiIndex:
    """Index rows by ISIN over BOTH ISIN columns, and by scheme code.

    A holding's ISIN can be either. If one ISIN maps to two or more distinct scheme codes,
    whatever their NAVs, withhold it from ``by_isin`` and list it in ``ambiguous``: a holding
    matching it gets no price rather than a coin-flip one (ADR-0022 rule 21). The same scheme
    code repeated, or listed under both ISIN columns, keeps one row.
    """
    by_isin: dict[str, AmfiNavRow] = {}
    ambiguous: set[str] = set()
    for row in rows:
        for isin in (row.isin_growth, row.isin_reinvest):
            if isin is None:
                continue
            existing = by_isin.get(isin)
            if existing is not None and existing.scheme_code != row.scheme_code:
                ambiguous.add(isin)
            else:
                by_isin[isin] = row
    for isin in ambiguous:
        del by_isin[isin]
    return AmfiIndex(
        by_isin=by_isin,
        by_code={row.scheme_code: row for row in rows},
        ambiguous=frozenset(ambiguous),
    )
