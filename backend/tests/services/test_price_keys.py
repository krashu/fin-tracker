"""``price_key_for``: the one map from an instrument to its price key (ADR-0022 rule 2).

The routing table is the spec. The property tests tie it to the rest of the system: every
key it emits is one ``resolve_price_key`` accepts, and wherever the class has a feed
(``class_has_feed``, the model-level rule the pricing-mode default also uses) an instrument with
an identifier gets a key.
"""

from __future__ import annotations

from typing import get_args

import pytest

from app.models import Instrument
from app.models.instrument import AssetClassStr, ExchangeStr, class_has_feed
from app.services.market_pricing.symbols import price_key_for, resolve_price_key

_INF_ISIN = "INF209KA12Z1"
_OTHER_INF_ISIN = "INF879O01027"

# (asset_class, exchange, symbol, isin, amfi_code) -> expected key
_ROUTING: list[tuple[str, str, str, str | None, str | None, str | None]] = [
    # Indian mutual funds: ISIN first, then an INF symbol, then the AMFI code.
    ("indian_mf", "MFCentral", "HDFCNIFTY", _INF_ISIN, None, _INF_ISIN),
    ("indian_mf", "MFCentral", "HDFCNIFTY", f" {_INF_ISIN.lower()} ", None, _INF_ISIN),
    ("indian_mf", "MFCentral", "HDFCNIFTY", _INF_ISIN, "119551", _INF_ISIN),
    ("indian_mf", "MFCentral", _OTHER_INF_ISIN, None, None, _OTHER_INF_ISIN),
    ("indian_mf", "MFCentral", _OTHER_INF_ISIN, None, "119551", _OTHER_INF_ISIN),
    ("indian_mf", "MFCentral", "HDFCNIFTY", None, "119551", "AMFI:119551"),
    ("indian_mf", "MFCentral", "HDFCNIFTY", "US0378331005", "119551", "AMFI:119551"),
    ("indian_mf", "MFCentral", "HDFCNIFTY", None, None, None),
    ("indian_mf", "OTHER", "HDFCNIFTY", _INF_ISIN, None, _INF_ISIN),
    # Indian shares and gold ETFs: exchange-qualified, only on NSE or BSE.
    ("indian_equity", "NSE", "RELIANCE", None, None, "NSE:RELIANCE"),
    ("indian_equity", "BSE", "500325", None, None, "BSE:500325"),
    ("indian_equity", "OTHER", "RELIANCE", None, None, None),
    ("indian_equity", "NASDAQ", "RELIANCE", None, None, None),
    ("indian_equity", "NSE", "NIFTYBEES", _INF_ISIN, None, "NSE:NIFTYBEES"),
    ("gold", "NSE", "GOLDBEES", None, None, "NSE:GOLDBEES"),
    ("gold", "BSE", "GOLDBEES", None, None, "BSE:GOLDBEES"),
    ("gold", "NSE", "GOLDBEES", _INF_ISIN, None, "NSE:GOLDBEES"),
    ("gold", "OTHER", "SGB", None, None, None),
    # Classes with no feed, on any exchange.
    ("bond", "NSE", "GSEC", None, None, None),
    ("bond", "OTHER", "GSEC", None, None, None),
    ("fd", "OTHER", "SBIFD", None, None, None),
    ("fd", "NSE", "SBIFD", None, None, None),
    ("nps", "OTHER", "NPSTIER1", None, None, None),
    ("other", "OTHER", "THING", None, None, None),
    ("other", "NSE", "THING", None, None, None),
    # US classes: NASDAQ/NYSE are exchange-qualified, anything else goes through Yahoo.
    ("us_equity", "NASDAQ", "NVDA", None, None, "NASDAQ:NVDA"),
    ("us_equity", "NYSE", "KO", None, None, "NYSE:KO"),
    ("us_etf", "NYSE", "SPY", None, None, "NYSE:SPY"),
    ("us_etf", "NASDAQ", "QQQ", None, None, "NASDAQ:QQQ"),
    ("us_equity", "OTHER", "AAPL", None, None, "YAHOO:AAPL"),
    ("us_equity", "OTHER", "brk.b", None, None, "YAHOO:BRK.B"),
    # A ticker typed under OTHER is kept verbatim: a USD-traded LSE ETF is CSPX.L, not CSPX-L.
    ("us_etf", "OTHER", "CSPX.L", None, None, "YAHOO:CSPX.L"),
    # Symbols are trimmed and upper-cased.
    ("indian_equity", "NSE", "  reliance ", None, None, "NSE:RELIANCE"),
    ("us_equity", "NASDAQ", " nvda\t", None, None, "NASDAQ:NVDA"),
]


def _instrument(
    asset_class: str,
    exchange: str,
    symbol: str,
    isin: str | None = None,
    amfi_code: str | None = None,
    currency: str | None = None,
) -> Instrument:
    """A transient instrument: ``price_key_for`` reads attributes only, so no session.

    ``currency`` defaults to the one the class fixes (USD for the US classes, else INR).
    """
    if currency is None:
        currency = "USD" if asset_class in ("us_equity", "us_etf") else "INR"
    return Instrument(
        symbol=symbol,
        currency=currency,  # ty: ignore[invalid-argument-type]
        name="Test instrument",
        asset_class=asset_class,  # ty: ignore[invalid-argument-type]
        exchange=exchange,  # ty: ignore[invalid-argument-type]
        isin=isin,
        amfi_code=amfi_code,
    )


@pytest.mark.parametrize(
    ("asset_class", "exchange", "symbol", "isin", "amfi_code", "expected"), _ROUTING
)
def test_routing_table(
    asset_class: str,
    exchange: str,
    symbol: str,
    isin: str | None,
    amfi_code: str | None,
    expected: str | None,
) -> None:
    inst = _instrument(asset_class, exchange, symbol, isin, amfi_code)

    assert price_key_for(inst) == expected


def test_every_key_resolves() -> None:
    keys = [
        key
        for asset_class, exchange, symbol, isin, amfi_code, _ in _ROUTING
        if (key := price_key_for(_instrument(asset_class, exchange, symbol, isin, amfi_code)))
    ]

    assert keys
    for key in keys:
        resolve_price_key(key)  # raises UnsupportedPriceKey on a key no provider can route


@pytest.mark.parametrize("asset_class", get_args(AssetClassStr))
@pytest.mark.parametrize("exchange", get_args(ExchangeStr))
def test_feed_with_identifiers_implies_a_resolvable_key(asset_class: str, exchange: str) -> None:
    # An ISIN and an AMFI code are both present, so only the class and exchange can say no.
    inst = _instrument(asset_class, exchange, "SYM1", _INF_ISIN, "119551")

    key = price_key_for(inst)

    if class_has_feed(asset_class, exchange):
        assert key is not None
        assert resolve_price_key(key).currency == inst.currency
    else:
        assert key is None


def test_a_key_in_another_currency_than_the_instrument_is_refused() -> None:
    # NSE:GOLDBEES is an INR price; a USD instrument would be valued at that INR number.
    usd_gold = _instrument("gold", "NSE", "GOLDBEES", currency="USD")

    assert price_key_for(usd_gold) is None
    assert price_key_for(_instrument("gold", "NSE", "GOLDBEES", currency="INR")) == "NSE:GOLDBEES"


def test_a_symbol_too_long_for_a_key_has_no_key() -> None:
    # resolve_price_key caps a key at 64 characters; price_key_for must not raise for callers
    # (status.py reads it without a guard).
    assert price_key_for(_instrument("indian_equity", "NSE", "X" * 70)) is None
