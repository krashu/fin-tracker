# ADR-0021: Shared reference pricing (Market NAV History) & the Time-Weighted Return (TWR) engine

**Status**: Accepted
**Date**: 2026-11-21 (decided) · **Revised**: 2026-12-06
**Scope**: PRD §F7 (Investment tracking), §F8 (Dashboards views 4–6), §F9 (Live updates) ·
`backend/app/models/market_pricing.py`, `backend/app/services/market_pricing/` (`store`, `query`,
`symbols`), `backend/alembic/versions/0001_baseline.py`
**Supersedes / Related**: ADR-0001 (SQLite/Postgres portability), ADR-0003 (Tenant isolation & global tables),
ADR-0016 (FX stamped at transaction date), ADR-0018 (Foreign return waterfall), ADR-0022 (price
refresh and valuation reads)

---

## Context & Problem

Generating historical portfolio valuation curves, time-weighted returns (TWR), and moving alpha charts
against benchmarks requires daily pricing history across all held instruments over multi-year horizons
(typically 3–10 years).

If historical NAV/prices were stored per-user on individual `instruments`:
1. **Massive Storage Duplication**: Common mutual funds (e.g., Parag Parikh Flexi Cap `INF879O01027`,
   Nifty 50 Index funds) and equities (`NSE:TCS`, `NASDAQ:AAPL`) held across multiple household users
   would each store identical multi-year time-series of thousands of price points, causing 10x–100x redundant DB bloat.
2. **Floating-point Imprecision**: Storing NAV prices as floating-point numbers causes rounding drift in
   compound returns and valuation sweeps. Indian mutual funds publish official NAVs with 4 decimal places
   (e.g., ₹245.6789).
3. **Storage & Fetch Waste**: Storing synthetic rows for non-trading days (weekends, exchange holidays) in the
   database wastes disk I/O and creates artificial database bulk.

---

## Decision

1. **Global Reference Pricing Tables (`market_instruments`, `market_price_history`)**:
   Establish global, system-wide tables with no `user_id`. `market_instruments` holds one row for each
   price key, and `market_price_history` holds its daily prices. All users who hold the same price key
   read the same rows.
2. **Integer Micro-Units ($10^{-4}$ Precision)**:
   Store prices as 64-bit `BigInteger` (`nav_micros`) in $10^{-4}$ currency minor units.
   - 100 micro-units = 1 paise (or 1 cent).
   - 10,000 micro-units = 1 whole currency unit (₹1.0000 or $1.0000).
   - Zero floating-point columns.
3. **Sparse Storage Policy**:
   Only actual trading days with published market quotes are persisted in `market_price_history`.
   Weekend and holiday valuations are never populated as duplicate DB rows.
4. **In-Memory LOCF (Last Observation Carried Forward)**:
   Downstream valuation services (e.g., forward-sweep TWR engine) apply LOCF in-memory across calendar date
   windows in $O(N)$ linear time.

---

## Rules

1. **The `market_*` tables are global-by-design (ADR-0003 exception).**
   Like `benchmarks` and `fx_rates`, the market tables (`market_instruments`, `market_price_history`,
   `market_corporate_actions`, `price_sync_runs`) do not carry `user_id`.
   They are registered in `GLOBAL_TABLES` in `tests/owned_tables.py`. Teardown of a user never deletes
   market rows.
2. **`market_instruments.price_key` is unique, and a price row is keyed by `(instrument_id, nav_date)`.**
   The primary key of `market_price_history` enforces the second part. `price_key_for` (ADR-0022) is the
   only map from an instrument to its key. `price_key` is standardized as:
   - 12-character ISIN for Indian mutual funds (e.g., `INF879O01027`), or `AMFI:<scheme code>` for a fund
     without an ISIN.
   - `EXCHANGE:SYMBOL` for exchange-traded securities (e.g., `NSE:TCS`, `BSE:500180`, `NASDAQ:AAPL`).
   - `YAHOO:<ticker>` for a US security on an exchange other than NASDAQ or NYSE.
   - `INDEX:<symbol>` for a price index (e.g., `INDEX:NSEI`).
3. **NAV precision is strictly integer micro-units (`nav_micros`).**
   $\text{nav\_micros} = \text{round}(\text{Decimal}(\text{nav}) \times 10{,}000)$.
   Example: NAV ₹245.6789 $\to$ `2456789` micro-units $\to$ `24568` paise.
4. **Sparse storage; no synthetic calendar days.**
   Rows exist only for dates with published closing prices from upstream feeds (`amfi`, `mfapi`, `yahoo`).
5. **LOCF applied in-memory at read/evaluation time.**
   When pricing an instrument for a date without a direct quote (e.g., Sunday), the latest quote on or before
   that date is carried forward in memory. If no quote exists on or prior to the date, the price is resolved
   as missing.
6. **Ingestion is an upsert that overwrites a changed price.**
   A fetch upserts on `(instrument_id, nav_date)`. A new date inserts a row, a changed price overwrites
   the stored price, and an identical price writes nothing. Retried or overlapping fetches never raise
   unique constraint errors. The overwrite lets a corrected price from the source replace the stored
   one.

---

## Consequences

- **Deduplicated Cache**: All users holding the same fund or stock benefit immediately from backfills executed by any other user or system job.
- **High Computational Precision**: Integer micro-units eliminate float inaccuracies across long-running compounding and valuation sweeps.
- **Storage Efficiency**: 10 years of trading days for an instrument requires only ~2,500 integer rows.
- **Portability**: Schema adheres strictly to ADR-0001 (SQLite/Postgres cross-compatibility with standard `BigInteger`, `Date`, and `DateTime`).

---

## History

- 2026-11-21 — Accepted.
- 2026-12-06 — Table names, the price key, the feed list and the ingestion rule now match the code.
  ADR-0022 owns the refresh and the valuation reads.
