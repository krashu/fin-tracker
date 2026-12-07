"""Service tests for the FX backfill + lookup (PRD §F7 FX layer).

Exercises ``refresh_fx_rates`` against an in-memory session with frankfurter mocked via
``httpx.MockTransport`` (no network), plus the ``rate_on`` / ``latest_rate`` reads. Covers:
``/latest`` caches one row; a range caches business days; idempotent re-run inserts nothing;
only missing dates inserted; rate scaled exactly through ``FxRate``; a source failure
counted-not-raised; ``rate_on`` exact / weekend carry-forward / before-earliest→None / gap;
``latest_rate`` newest / empty→None. ``ensure_fx_rates`` + the stale-rate refusal in
``resolve_fx_rate_to_inr`` (ADR-0022 rule 6) are driven through a recording fetcher.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import FxRateQuote
from app.services.fx_service import (
    FxFetcher,
    FxRefreshResult,
    ensure_fx_rates,
    latest_rate,
    latest_rate_date,
    rate_on,
    refresh_fx_rates,
    resolve_fx_rate_to_inr,
)

_FX_URL = "https://fx.test"


def _single_body(rate_date: str, inr: object) -> bytes:
    return json.dumps({"date": rate_date, "rates": {"INR": inr}}).encode("utf-8")


def _range_body(sel: dict[str, object]) -> bytes:
    return json.dumps({"rates": {d: {"INR": r} for d, r in sel.items()}}).encode("utf-8")


def _v2_single_body(rate_date: str, inr: object) -> bytes:
    return json.dumps({"date": rate_date, "base": "USD", "quote": "INR", "rate": inr}).encode(
        "utf-8"
    )


def _v2_range_body(sel: dict[str, object]) -> bytes:
    items = [{"date": d, "base": "USD", "quote": "INR", "rate": r} for d, r in sel.items()]
    return json.dumps(items).encode("utf-8")


def _serving(rates: dict[str, object], *, down: bool = False):  # type: ignore[no-untyped-def]
    """MockTransport handler that serves v2 and v1 frankfurter endpoints from ``rates``.

    Date strings are ISO so lexicographic comparison matches chronological.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            return httpx.Response(503)
        path = request.url.path
        if path.startswith("/v2/rates") or "/v2/rates" in path:
            start = request.url.params.get("from", "")
            end = request.url.params.get("to", "")
            sel = {d: r for d, r in rates.items() if start <= d <= end}
            return httpx.Response(200, content=_v2_range_body(sel))
        if path.startswith("/v2/rate") or "/v2/rate" in path:
            dt = request.url.params.get("date")
            if dt:
                candidates = [d for d in rates if d <= dt]
                if not candidates:
                    return httpx.Response(404)
                d = max(candidates)
                return httpx.Response(200, content=_v2_single_body(d, rates[d]))
            d = max(rates)
            return httpx.Response(200, content=_v2_single_body(d, rates[d]))

        seg = path.rsplit("/", 1)[-1]
        if seg == "latest":
            d = max(rates)
            return httpx.Response(200, content=_single_body(d, rates[d]))
        if ".." in seg:
            start, end = seg.split("..")
            sel = {d: r for d, r in rates.items() if start <= d <= end}
            return httpx.Response(200, content=_range_body(sel))
        if seg in rates:
            return httpx.Response(200, content=_single_body(seg, rates[seg]))
        candidates = [d for d in rates if d <= seg]
        if candidates:
            d = max(candidates)
            return httpx.Response(200, content=_single_body(d, rates[d]))
        return httpx.Response(404)

    return handler


def _run(session: Session, handler, **kw):  # type: ignore[no-untyped-def]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return refresh_fx_rates(session, client=client, base_url=_FX_URL, **kw)


def _cached(session: Session) -> dict[date, Decimal]:
    rows = session.scalars(select(FxRateQuote))
    return {r.date: r.rate for r in rows}


def _seed(session: Session, rates: dict[date, str]) -> None:
    for d, r in rates.items():
        session.add(
            FxRateQuote(
                date=d, from_currency="USD", to_currency="INR", rate=Decimal(r), source="seed"
            )
        )
    session.flush()


def test_latest_caches_one_row(session: Session) -> None:
    handler = _serving({"2026-06-22": 83.4, "2026-06-23": 83.5})

    result = _run(session, handler)  # no start ⇒ /latest

    assert result.rates_inserted == 1
    assert result.fetch_errors == 0
    assert result.range_start == result.range_end == date(2026, 6, 23)
    assert _cached(session) == {date(2026, 6, 23): Decimal("83.5")}


def test_range_caches_business_days_and_scales_rate(session: Session) -> None:
    # 6dp rate must round-trip exactly through the FxRate scaled-int type.
    handler = _serving({"2026-06-22": 83.512345, "2026-06-23": 83.6, "2026-06-24": 83.62})

    result = _run(session, handler, start=date(2026, 6, 22), end=date(2026, 6, 24))

    assert result.rates_inserted == 3
    assert result.range_start == date(2026, 6, 22)
    assert result.range_end == date(2026, 6, 24)
    assert _cached(session)[date(2026, 6, 22)] == Decimal("83.512345")


def test_idempotent_rerun_inserts_zero(session: Session) -> None:
    handler = _serving({"2026-06-22": 83.4, "2026-06-23": 83.5})

    first = _run(session, handler, start=date(2026, 6, 22), end=date(2026, 6, 23))
    second = _run(session, handler, start=date(2026, 6, 22), end=date(2026, 6, 23))

    assert first.rates_inserted == 2
    assert second.rates_inserted == 0
    assert len(_cached(session)) == 2


def test_only_missing_dates_inserted(session: Session) -> None:
    _run(session, _serving({"2026-06-22": 83.4}), start=date(2026, 6, 22))  # cache one
    result = _run(
        session,
        _serving({"2026-06-22": 83.4, "2026-06-23": 83.5}),
        start=date(2026, 6, 22),
        end=date(2026, 6, 23),
    )

    assert result.rates_inserted == 1
    assert set(_cached(session)) == {date(2026, 6, 22), date(2026, 6, 23)}


def test_source_failure_counted_not_raised(session: Session) -> None:
    result = _run(session, _serving({}, down=True))

    assert result.fetch_errors == 1
    assert result.rates_inserted == 0
    assert result.warnings  # carries the trimmed cause (the 503)
    assert _cached(session) == {}


def test_rate_on_exact_hit(session: Session) -> None:
    _seed(session, {date(2026, 6, 23): "83.5"})
    assert rate_on(session, on=date(2026, 6, 23)) == Decimal("83.5")


def test_rate_on_carry_forward_over_weekend(session: Session) -> None:
    # Friday cached; a Sunday lookup carries Friday's rate forward (date <= on).
    _seed(session, {date(2026, 6, 19): "83.4"})  # Friday
    assert rate_on(session, on=date(2026, 6, 21)) == Decimal("83.4")  # Sunday


def test_rate_on_before_earliest_is_none(session: Session) -> None:
    _seed(session, {date(2026, 6, 19): "83.4"})
    assert rate_on(session, on=date(2026, 6, 18)) is None


def test_rate_on_picks_prior_in_gap(session: Session) -> None:
    _seed(session, {date(2026, 6, 19): "83.4", date(2026, 6, 24): "83.9"})
    # A date in the gap resolves to the most recent prior cached date, not the later one.
    assert rate_on(session, on=date(2026, 6, 22)) == Decimal("83.4")


def test_latest_rate_newest(session: Session) -> None:
    _seed(session, {date(2026, 6, 19): "83.4", date(2026, 6, 24): "83.9"})
    assert latest_rate(session) == Decimal("83.9")


def test_latest_rate_empty_is_none(session: Session) -> None:
    assert latest_rate(session) is None


def test_latest_rate_date_newest(session: Session) -> None:
    _seed(session, {date(2026, 6, 19): "83.4", date(2026, 6, 24): "83.9"})
    assert latest_rate_date(session) == date(2026, 6, 24)


def test_latest_rate_date_empty_is_none(session: Session) -> None:
    assert latest_rate_date(session) is None


def test_resolve_inr_is_exact_one_without_cache(session: Session) -> None:
    # INR → exact Decimal(1) with no fx_rates row (the byte-identical no-op for INR holdings).
    assert resolve_fx_rate_to_inr(session, currency="INR", on=date(2026, 6, 23)) == Decimal(1)


def test_resolve_usd_uses_cached_rate(session: Session) -> None:
    _seed(session, {date(2026, 6, 23): "83.5"})
    got = resolve_fx_rate_to_inr(session, currency="USD", on=date(2026, 6, 23))
    assert got == Decimal("83.5")


def test_resolve_usd_without_rate_is_none(session: Session) -> None:
    # No cached rate at-or-before the date → None (the caller rejects / 422s, never mis-stamps).
    assert resolve_fx_rate_to_inr(session, currency="USD", on=date(2026, 6, 23)) is None


def test_build_url_v2_and_v1() -> None:
    from app.services.fx_service import _build_url

    # v2 endpoints (default)
    assert _build_url("https://api.frankfurter.dev/v2/", None, None) == (
        "https://api.frankfurter.dev/v2/rate/USD/INR"
    )
    assert _build_url("https://api.frankfurter.dev/v2/", date(2026, 6, 23), None) == (
        "https://api.frankfurter.dev/v2/rate/USD/INR?date=2026-06-23"
    )
    assert (
        _build_url("https://api.frankfurter.dev/v2/", date(2026, 6, 20), date(2026, 6, 23))
        == "https://api.frankfurter.dev/v2/rates?base=USD&quotes=INR&from=2026-06-20&to=2026-06-23"
    )

    # v1 backwards compatibility
    assert _build_url("https://api.frankfurter.dev/v1/", None, None) == (
        "https://api.frankfurter.dev/v1/latest?from=USD&to=INR"
    )
    assert _build_url("https://api.frankfurter.dev/v1/", date(2026, 6, 23), None) == (
        "https://api.frankfurter.dev/v1/2026-06-23?from=USD&to=INR"
    )
    assert (
        _build_url("https://api.frankfurter.dev/v1/", date(2026, 6, 20), date(2026, 6, 23))
        == "https://api.frankfurter.dev/v1/2026-06-20..2026-06-23?from=USD&to=INR"
    )


def test_refresh_fx_rates_v1_legacy_compatibility(session: Session) -> None:
    handler = _serving({"2026-06-23": 83.5})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = refresh_fx_rates(session, client=client, base_url="https://api.frankfurter.dev/v1")

    assert result.rates_inserted == 1
    assert result.fetch_errors == 0
    assert _cached(session) == {date(2026, 6, 23): Decimal("83.5")}


def test_refresh_fx_rates_follows_redirects(session: Session) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "old.test":
            return httpx.Response(
                301,
                headers={"Location": f"https://new.test{request.url.raw_path.decode()}"},
            )
        return httpx.Response(200, content=_v2_single_body("2026-06-23", 83.5))

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = refresh_fx_rates(session, client=client, base_url="https://old.test")

    assert result.rates_inserted == 1
    assert result.fetch_errors == 0
    assert _cached(session) == {date(2026, 6, 23): Decimal("83.5")}


# --------------------------------------------------------------------------- #
# ADR-0022 rule 6 — fetch the missing dates before stamping, refuse a stale rate
# --------------------------------------------------------------------------- #
_MON = date(2026, 6, 1)  # a Monday
_FRI = date(2026, 6, 19)
_SUN = date(2026, 6, 21)


def _weekday_rates(first: date, last: date) -> dict[str, object]:
    """One distinct rate per weekday in ``first..last``, as the frankfurter fake serves them."""
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return {d.isoformat(): 80 + d.day for d in days if d.weekday() < 5}


def _http_fetcher(handler, calls: list[tuple[date, date]]) -> FxFetcher:  # type: ignore[no-untyped-def]
    """A fetcher that records its range, then fetches through a MockTransport."""

    def fetcher(session: Session, start: date, end: date) -> FxRefreshResult:
        calls.append((start, end))
        return _run(session, handler, start=start, end=end)

    return fetcher


def _fixed_fetcher(result: FxRefreshResult, calls: list[tuple[date, date]]) -> FxFetcher:
    def fetcher(session: Session, start: date, end: date) -> FxRefreshResult:
        calls.append((start, end))
        return result

    return fetcher


def _stamp(session: Session, on: date, fetcher: FxFetcher) -> Decimal | None:
    ok = ensure_fx_rates(session, dates=[on], fetcher=fetcher)
    return resolve_fx_rate_to_inr(session, currency="USD", on=on, fetch_failed=not ok)


def test_stamp_fetches_missing_range(session: Session) -> None:
    # Newest rate is 3 weeks old; a trade dated three weeks later fetches the one missing
    # range, from the day after the newest rate through the trade date, and stamps its rate.
    trade = _MON + timedelta(weeks=3)
    _seed(session, {_MON: "81"})
    calls: list[tuple[date, date]] = []
    handler = _serving(_weekday_rates(_MON, trade))

    rate = _stamp(session, trade, _http_fetcher(handler, calls))

    assert calls == [(_MON + timedelta(days=1), trade)]
    assert rate == Decimal(80 + trade.day)
    assert latest_rate_date(session) == trade


def test_failed_fetch_with_gap_over_4_days_refuses(session: Session) -> None:
    _seed(session, {_MON: "81"})
    calls: list[tuple[date, date]] = []
    handler = _serving({}, down=True)

    # 5 days on: a weekend plus a holiday is not 5 days, so this is refused.
    assert _stamp(session, _MON + timedelta(days=5), _http_fetcher(handler, calls)) is None
    assert len(calls) == 1
    # Exactly 4 days is still a carried-forward rate.
    assert _stamp(session, _MON + timedelta(days=4), _http_fetcher(handler, calls)) == Decimal("81")


def test_stale_carried_rate_is_fetched_before_it_can_be_stamped(session: Session) -> None:
    # A rate 21 days old is never stamped unchecked: the carried date is the newest cached
    # rate, so the trade date is stale and is fetched. Only when that fetch succeeds and the
    # source has nothing newer is the carried rate stamped (no failed fetch, no refusal).
    _seed(session, {_MON: "81"})
    calls: list[tuple[date, date]] = []
    trade = _MON + timedelta(days=21)

    rate = _stamp(session, trade, _fixed_fetcher(FxRefreshResult(), calls))

    assert calls == [(_MON + timedelta(days=1), trade)]
    assert rate == Decimal("81")


def test_weekend_gap_stamps_friday_rate(session: Session) -> None:
    _seed(session, {_FRI: "83.4"})

    failed: list[tuple[date, date]] = []
    down = _http_fetcher(_serving({}, down=True), failed)
    assert _stamp(session, _SUN, down) == Decimal("83.4")
    assert failed == [(_FRI + timedelta(days=1), _SUN)]

    nothing_new: list[tuple[date, date]] = []
    quiet = _fixed_fetcher(FxRefreshResult(), nothing_new)
    assert _stamp(session, _SUN, quiet) == Decimal("83.4")
    assert nothing_new == [(_FRI + timedelta(days=1), _SUN)]


def test_no_fetch_when_rates_are_current(session: Session) -> None:
    _seed(session, {_FRI: "83.4"})
    calls: list[tuple[date, date]] = []

    ok = ensure_fx_rates(session, dates=[_FRI], fetcher=_fixed_fetcher(FxRefreshResult(), calls))

    assert ok is True
    assert calls == []


def test_trade_before_first_stored_rate_fetches_back(session: Session) -> None:
    _seed(session, {_FRI: "83.4"})
    trade = _FRI - timedelta(days=14)  # before the first stored rate
    calls: list[tuple[date, date]] = []
    handler = _serving(_weekday_rates(trade - timedelta(days=10), trade))

    rate = _stamp(session, trade, _http_fetcher(handler, calls))

    assert calls == [(trade - timedelta(days=10), trade)]
    assert rate == Decimal(80 + trade.day)


def test_empty_cache_fetches_back_and_a_failed_fetch_refuses(session: Session) -> None:
    calls: list[tuple[date, date]] = []
    fetcher = _fixed_fetcher(FxRefreshResult(fetch_errors=1), calls)

    assert _stamp(session, _SUN, fetcher) is None
    assert calls == [(_SUN - timedelta(days=10), _SUN)]


def test_date_inside_a_hole_fetches_from_the_hole(session: Session) -> None:
    # Rates before and after a hole: the old check saw both ends and fetched nothing, so a
    # trade inside the hole was stamped with the rate from before it, permanently.
    hole_end = _MON + timedelta(weeks=4)
    trade = _MON + timedelta(days=16)  # a Wednesday, 16 days after the last rate before the hole
    _seed(session, {_MON: "81", hole_end: "90"})
    calls: list[tuple[date, date]] = []
    handler = _serving(_weekday_rates(_MON, hole_end))

    rate = _stamp(session, trade, _http_fetcher(handler, calls))

    assert calls == [(_MON + timedelta(days=1), trade)]
    assert rate == Decimal(80 + trade.day)


def test_a_second_backdated_trade_between_the_first_and_the_old_earliest_rate(
    session: Session,
) -> None:
    earliest = date(2026, 6, 19)
    _seed(session, {earliest: "83", earliest + timedelta(days=7): "84"})
    handler = _serving(_weekday_rates(date(2026, 1, 1), earliest))
    calls: list[tuple[date, date]] = []
    fetcher = _http_fetcher(handler, calls)
    first, second = date(2026, 3, 16), date(2026, 5, 15)

    assert _stamp(session, first, fetcher) == Decimal(80 + first.day)
    assert _stamp(session, second, fetcher) == Decimal(80 + second.day)

    assert calls == [
        (first - timedelta(days=10), first),
        (first + timedelta(days=1), second),
    ]


def test_several_dates_fetch_once_from_the_oldest_stale_one(session: Session) -> None:
    _seed(session, {_MON: "81", _MON + timedelta(weeks=8): "90"})
    calls: list[tuple[date, date]] = []
    handler = _serving(_weekday_rates(_MON, _MON + timedelta(weeks=8)))
    dates = [_MON + timedelta(days=30), _MON + timedelta(days=16), _MON + timedelta(days=16)]

    ok = ensure_fx_rates(session, dates=dates, fetcher=_http_fetcher(handler, calls))

    assert ok is True
    assert calls == [(_MON + timedelta(days=1), _MON + timedelta(days=30))]


def test_dates_within_the_gap_of_a_non_newest_rate_fetch_nothing(session: Session) -> None:
    # A weekend after a Friday rate that is not the newest cached rate is a plain carry-forward.
    _seed(session, {_FRI: "83.4", _FRI + timedelta(days=7): "84"})
    calls: list[tuple[date, date]] = []

    ok = ensure_fx_rates(session, dates=[_SUN], fetcher=_fixed_fetcher(FxRefreshResult(), calls))

    assert ok is True
    assert calls == []


def test_a_date_near_date_min_clamps_the_fetch_back(session: Session) -> None:
    calls: list[tuple[date, date]] = []
    on = date(1, 1, 5)

    assert _stamp(session, on, _fixed_fetcher(FxRefreshResult(), calls)) is None
    assert calls == [(date.min, on)]
