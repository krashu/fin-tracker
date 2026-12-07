# ADR-0022: A daily sync fills one shared store of closing prices, and every valuation reads it through `PriceBook`

**Status**: Accepted
**Date**: 2026-12-06 (decided)
**Scope**: PRD §F7, §F8, §F9 · `app/services/market_pricing/` (`symbols.price_key_for`,
`sessions`, `sync.sync_prices`, `scheduler`, `book.PriceBook`, `store`),
`app/models/market_pricing.py`, `app/models/instrument.py` (`Instrument.pricing_mode`,
`class_has_feed`),
`app/parsers/`, `app/services/fx_service.py` (`resolve_fx_rate_to_inr`), `app/api/v1/prices.py`,
`app/main.py` (`lifespan`), `app/services/holdings_service.py`, `app/services/rebalancing_service.py`,
`app/services/performance_service.py`, `app/services/portfolio_analytics_service.py`,
`app/services/net_worth_service.py`, `app/services/demo_seed.py`
**Supersedes / Related**: ADR-0021 (shared price store), ADR-0016 (stamped FX rate), ADR-0003
(global tables), ADR-0001 (portability)

## Decision

One in-process sync fetches the close of each closed session into `market_price_history`. It runs at
boot when a daily slot was missed, at the slot, and when a user asks. Each instrument has a pricing
mode, and every reader gets prices and FX rates through `PriceBook`, so each page shows one value per
day.

## Rules

1. `market_price_history` is the only store for market prices: one as-traded close for each price key
   and closed session. No feed writes `Instrument.current_nav`. — *Enforced by*: service ·
   *Locked by*: `tests/services/test_price_sync.py::test_sync_writes_no_instrument_nav`
2. `price_key_for` in `market_pricing/symbols.py` is the only map from an instrument to its price key.
   It returns `None` when no feed exists, when the key is not valid, or when the currency of the key
   is not the currency of the instrument. The asset class and exchange select the key:
   - An Indian mutual fund uses its ISIN, or `AMFI:<scheme code>` when only the scheme code is known.
     An `INF` code in `symbol` counts as an ISIN.
   - A share, ETF or `gold` on NSE or BSE uses `EXCHANGE:SYMBOL`, also with an `INF` ISIN.
   - A US class uses `EXCHANGE:SYMBOL` on NASDAQ or NYSE, and `YAHOO:<ticker>` on any other
     exchange, with the ticker as the user typed it. Record a US share class such as `BRK.B` on
     NASDAQ or NYSE: only those keys change the dot to the Yahoo dash.
   - `bond`, `fd`, `nps`, `other`, and `gold` off an exchange get no key. —
   *Enforced by*: service · *Locked by*: `tests/services/test_price_keys.py::test_routing_table`
3. Each instrument has a pricing mode, `market` or `manual`. A new instrument gets `market` when its
   class has a feed. The API refuses `market` for an instrument without a feed (422). A `market`
   instrument without a price key, such as a fund without its ISIN, has no market price, and rule 4
   values it from the next source. — *Enforced by*: schema validation, route ·
   *Locked by*: `tests/api/test_instruments.py::test_pricing_mode_rules`
4. `PriceBook` values a `market` position with the market price, then the manual valuation, then the
   trade price. It values a `manual` position with the manual valuation, then the trade price. The
   trade price is the native price of the last trade, scaled by later bonus and split transactions,
   at the FX rate of the day. Each value carries its source and its as-of date. —
   *Enforced by*: service · *Locked by*: `tests/services/test_price_book.py::test_source_order`
5. `PriceBook` reads FX from `fx_rates` and carries the last rate forward. Before the first rate, it
   uses the stamped FX rate of the trade. No reader uses a fixed FX rate, a 1:1 FX fallback, or ₹1
   for a missing price. — *Enforced by*: service ·
   *Locked by*: `tests/services/test_price_book.py::test_fx_from_fx_rates`
6. Before the app stamps a new USD transaction, it fetches `fx_rates` for each transaction date whose
   carried-forward rate is stale. A rate is stale when it is missing, or when it is older than the
   date and is the newest rate or more than 4 days older. An import fetches once for all its dates.
   When the fetch fails and the rate is missing or more than 4 days older than the date, the API
   refuses the transaction (422). — *Enforced by*: service ·
   *Locked by*: `tests/services/test_fx_service.py::test_stamp_fetches_missing_range`,
   `::test_stale_carried_rate_is_fetched_before_it_can_be_stamped`
7. Readers key positions by instrument id and leave out transactions dated after the valuation day.
   Each reader values a position with `Valuation.value_paise`, which rounds once. So the holdings
   total, the last TWR point and the investments in today's net worth are equal for each position. —
   *Enforced by*: service · *Locked by*:
   `tests/services/test_price_book.py::test_holdings_twr_net_worth_agree`,
   `::test_usd_sub_cent_close_agrees_exactly`, `::test_buy_dated_after_the_valuation_day_is_in_no_reader`
8. The sync tracks each `market` instrument with a transaction (archived included), each active
   benchmark as `AMFI:<scheme code>`, and `INDEX:NSEI` only when no benchmark is active. —
   *Enforced by*: service · *Locked by*: `tests/services/test_price_sync.py::test_tracked_keys`
9. A key is due for session S when S is newer than its last stored close, the source publishes S by
   now, and `last_attempt_for` is older than S. The sync sets `last_attempt_for` to S when it gets a
   close for S or later, when the source does not find the key, or when the deadline for S has passed.
   The deadlines are NSE/BSE 18:00 IST on S, AMFI 10:00 IST on S+1, and US 06:00 IST on S+1. A
   network, TLS, rate-limit or upstream failure does not set it. A closed position is due only up to
   its last activity date. — *Enforced by*: service · *Locked by*:
   `tests/services/test_price_sync.py::test_due_rules`, `::test_a_network_failure_does_not_settle_the_session`
10. The first fetch of a key gets its full upstream history. Each run fetches a capped number of new
    keys: open positions first, then benchmarks, then closed positions. A not-found answer counts once
    for each session, and a key that is not found in 3 sessions becomes `dead`. Slot, boot and nudge
    runs skip a dead key, and a `POST /prices/refresh` run tries it again. A close for the key, or
    its row in the AMFI file, makes a dead key live again. — *Enforced by*: service · *Locked by*:
    `tests/services/test_price_sync.py::test_backfill_cap_and_order`,
    `::test_not_found_in_three_sessions_goes_dead`,
    `::test_a_manual_run_retries_dead_keys_and_a_success_revives_them`
11. A run fetches FX first, then each due key in sequence with a pause between requests to one host.
    A nudge run skips FX, because stamping a trade already fetched the dates it needs (rule 6).
    It commits each key in its own transaction and checks its stop event between keys. —
    *Enforced by*: service · *Locked by*: `tests/services/test_price_sync.py::test_stop_between_keys`
12. A 429 or 403 response stops the host until the next daily slot, a `POST /prices/refresh`, or a
    restart: the stop is kept in memory. A network or TLS failure stops the host until the end of the
    run. — *Enforced by*: service ·
    *Locked by*: `tests/services/test_price_sync.py::test_host_stops`
13. One run happens at a time, behind an in-process lock. Triggers that arrive during a run wait for
    it, and the scheduler takes them in this order: one manual run, one nudge run, then a slot that
    passed in the meantime. Repeated triggers of one kind merge into one run. — *Enforced by*:
    service · *Locked by*: `tests/services/test_price_scheduler.py::test_a_nudge_during_a_run_triggers_exactly_one_follow_up_run`
14. `PRICE_REFRESH_MODE=auto` runs the sync about 5 s after boot when no `ok` run other than a nudge
    started after the latest slot. It also runs at the daily slot `PRICE_REFRESH_AT` (10:30 IST), 15
    minutes after a run that hit the cap, and as a nudge after a commit that adds investment
    transactions, gives an instrument its first ISIN, or switches it to `market`. A nudge fetches
    only keys never fetched. `manual` runs it only on `POST /prices/refresh`.
    `off` never runs it. `NAV_AUTO_REFRESH_ENABLED=false` means `manual` when `PRICE_REFRESH_MODE` is
    not set. — *Enforced by*: settings · *Locked by*: `tests/test_config.py::test_refresh_modes`
15. A GET never fetches or writes prices. `POST /prices/refresh` returns 202 and starts a run, at most
    once in 10 minutes for the process. — *Enforced by*: route ·
    *Locked by*: `tests/api/test_prices.py::test_refresh_returns_202_then_429_with_retry_after`
16. Each analytics cache key includes `_PRICES_VERSION`. A run that writes a row increments it. No
    table stores derived valuations. — *Enforced by*: service ·
    *Locked by*: `tests/services/test_portfolio_timeseries_service.py::test_cache_misses_on_new_prices`
17. `GET /prices/status` returns `running`, which is true from the moment a run is owed until it
    ends. It also returns the last finished run that is not a nudge, host problems as categories
    (`rate_limited`, `network`, `tls`), and the instruments of the caller with mode, as-of date,
    error and unmatched splits. It returns no instrument of another user and no raw upstream error. —
    *Enforced by*: route · *Locked by*: `tests/api/test_prices.py::test_status_is_tenant_scoped`
18. The portfolio chart and the performance page use the key of the selected benchmark. —
    *Enforced by*: route · *Locked by*: `tests/api/test_portfolio_timeseries.py::test_chart_and_performance_use_same_benchmark`
19. The API refuses to archive an instrument that holds units (409). — *Enforced by*: route ·
    *Locked by*: `tests/api/test_instruments.py::test_archive_refused_with_units`
20. Seed code for the demo account and guest sandboxes writes no row to a global table. —
    *Enforced by*: service · *Locked by*: `tests/services/test_demo_seed.py::test_seed_writes_no_global_rows`
21. Feed payloads parse in `app/parsers/`. The Yahoo parser drops a bar whose session has not closed,
    and drops the bars of today and later when the payload has no trading period. The AMFI index
    withholds an ISIN that NAVAll lists under two scheme codes. The sync then keeps an error on the
    key and does not count it as not found. When mfapi does not find a fund that NAVAll lists, the
    NAVAll row is the close. — *Enforced by*: parser, service · *Locked by*:
    `tests/parsers/test_amfi_navall.py::test_same_isin_on_two_scheme_codes_is_ambiguous_even_with_equal_navs`,
    `tests/parsers/test_yahoo_chart.py::test_without_trading_period_today_and_later_bars_are_dropped`,
    `tests/services/test_price_sync.py::test_an_ambiguous_isin_is_recorded_without_counting_towards_dead`
22. Run, attempt and host-stop instants are naive UTC from `app/core/clock.py` and compare at sub-day
    precision. They are the one exception to the day-granularity rule in `backend/AGENTS.md`. —
    *Enforced by*: review · *Locked by*: none (by choice)

## Out of bounds

- An intraday or provisional price. The store holds closes of closed sessions only.
- A worker process, a job queue, a DB lease, or a scheduler library.
- A synthetic price or FX rate in a global table, for the demo or for a test.
- A dated history of manual valuations. Each instrument keeps one current manual valuation.
- An FX rate in `market_price_history`. FX rates live in `fx_rates` (ADR-0016).
- A `split` transaction. Users record a market split as a bonus until a later change adds it.

## Why

The shared store from ADR-0021 had no writer, so TWR and net-worth history used trade prices and
stayed flat. A legacy loop wrote only the latest NAV to `Instrument.current_nav`, and holdings, TWR
and net worth read FX from two sources. The app runs as one process, often on a laptop that the user
starts only to add transactions. A household tracks tens of keys, about 22 requests a day.

Each source publishes one final close a day, and the feeds return ranged history. So one daily slot,
plus a catch-up at boot, gets each close without a gap, and more frequent runs only add requests.
Yahoo has no published limit and blocks clients that send too much, so the sync runs in sequence and
stops a host at the first block.

## Alternatives rejected

- **A DB job queue with a worker thread, leases and persisted host pauses** — the queue copies state
  that the stored closes already hold, for a workload of tens of requests a day.
- **An hourly refresh** — each source publishes once a day, so extra runs add requests and no data.
- **A refresh on page GET** — the GET gets side effects, and the ranged fetch already fills gaps.
- **A manual refresh only** — each chart depends on the user; this stays as `manual` mode.
- **A sidecar process or OS cron** — an extra deployment unit for a single-process app.
- **FX as an `FX:USDINR` price key** — a second FX source next to the stamped FX rates.
- **The newer of the market price and the manual valuation wins** — values from the old feed then
  show as manual, and the user cannot tell which source applies.

## Consequences

- Each page shows one value per day, and the sync fills the days that the app was off.
- Prices are the closes of the last closed session. The first view after time away shows old prices
  for some minutes, with an "updating" label.
- A position without a market price or manual valuation counts at its trade price, with the source
  `trade`, in totals and in XIRR.
- The demo needs the network for market prices. Offline, it shows trade prices.
- A `current_nav` that the old feed wrote stays on a `market` instrument. It shows as `manual` until
  the store has a close for the key.
- After the upgrade, the benchmark legs show no data until the sync fetches the benchmark keys. With
  `PRICE_REFRESH_MODE=off`, they stay empty.
- Reopen this decision when more than one process shares a database, when one run cannot fetch the
  due keys in a few minutes, or when Yahoo blocks the daily volume.

## History

- 2026-12-06 — Proposed.
- 2026-12-06 — Accepted. Rules 2, 3, 6 to 10, 12 to 14, 17 and 21 restated to match the code after
  review.
