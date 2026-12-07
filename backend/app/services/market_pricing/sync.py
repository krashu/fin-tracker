"""The daily price sync (ADR-0022): which keys it tracks, which are due, and the run itself.

Pure decisions plus two reads. :func:`tracked_keys` implements rule 8, :func:`due` rules 9 and
10, and :func:`attempt_for` is the value the sync stores in ``last_attempt_for`` (rule 9).
:func:`sync_prices` is one run (rules 1 and 9 to 13): FX first (except on a nudge), then each
due key in sequence, one commit per key. Instants are compared at sub-day precision (rule 22).
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Literal

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import clock
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.log_config import get_logger
from app.models import Benchmark, Instrument, InvestmentTransaction, MarketInstrument
from app.models.investment_transaction import UNIT_SIGN
from app.models.market_pricing import (
    PriceErrorCategoryStr,
    PriceSyncOutcomeStr,
    PriceSyncRun,
    PriceSyncTriggerStr,
)
from app.parsers import AmfiNavRow
from app.services.fx_service import refresh_fx_rates

from .money import to_micros
from .providers import (
    AmfiBulkClient,
    FetchResult,
    InstrumentNotFound,
    MfApiProvider,
    PricePoint,
    PriceProvider,
    ProviderError,
    RateLimited,
    YahooChartProvider,
    price_client,
)
from .providers.base import _is_tls_failure
from .ratelimit import HostGate, default_host_policies
from .sessions import (
    AMFI,
    as_utc,
    calendar_for,
    deadline,
    latest_session,
    session_on_or_before,
)
from .store import (
    apply_fetch_result,
    ensure_instrument,
    latest_dates,
    mark_error,
    mark_not_found,
    record_point,
)
from .symbols import ResolvedKey, UnsupportedPriceKey, is_isin, price_key_for, resolve_price_key
from .version import bump_prices_version

logger = get_logger(__name__)

KeyRole = Literal["open", "benchmark", "closed"]

BACKFILL_CAP = 25
_FALLBACK_INDEX = "INDEX:NSEI"
_ROLE_RANK: dict[KeyRole, int] = {"open": 0, "benchmark": 1, "closed": 2}


@dataclass(frozen=True, slots=True)
class TrackedKey:
    price_key: str  # canonical (resolve_price_key(...).price_key)
    role: KeyRole
    last_activity: date | None  # newest transaction date; set only when role == "closed"


@dataclass(frozen=True, slots=True)
class KeyState:
    key: TrackedKey
    latest_close: date | None  # newest market_price_history date, None when nothing is stored
    last_attempt_for: date | None
    dead: bool  # MarketInstrument.upstream_dead


@dataclass(frozen=True, slots=True)
class DueKey:
    state: KeyState
    session_date: date  # the target session S
    backfill: bool  # latest_close is None: the fetch takes the full history


@dataclass(frozen=True, slots=True)
class DuePlan:
    keys: list[DueKey]  # fetch order
    capped: bool  # the cap left out at least one backfill key


def _canonical(price_key: str) -> str | None:
    try:
        return resolve_price_key(price_key).price_key
    except UnsupportedPriceKey:
        logger.warning("price_sync_unsupported_key", price_key=price_key)
        return None


def tracked_keys(session: Session) -> list[TrackedKey]:
    """Every price key the sync keeps current (ADR-0022 rule 8), in two queries.

    Cross-tenant on purpose: the sync is system-wide and its output holds only price keys,
    which are global reference data (ADR-0003). The instrument read therefore has no
    ``user_id`` filter.

    A ``market`` instrument with any transaction counts, archived included. A key is ``open``
    when the net units of any instrument under it are positive, else ``closed`` with the
    newest transaction date. Each active benchmark adds ``AMFI:<scheme code>``, and
    ``INDEX:NSEI`` stands in only while no benchmark is active. One key gets one role:
    open, then benchmark, then closed.
    """
    rows = session.execute(
        select(
            Instrument,
            InvestmentTransaction.transaction_type,
            func.sum(InvestmentTransaction.units),
            func.max(InvestmentTransaction.date),
        )
        .join(InvestmentTransaction, InvestmentTransaction.instrument_id == Instrument.id)
        .where(Instrument.pricing_mode == "market")
        .group_by(Instrument.id, InvestmentTransaction.transaction_type)
    ).all()

    net_units: dict[int, Decimal] = defaultdict(Decimal)
    last_activity: dict[int, date] = {}
    instruments: dict[int, Instrument] = {}
    for inst, txn_type, units, newest in rows:
        instruments[inst.id] = inst
        net_units[inst.id] += UNIT_SIGN.get(txn_type, 0) * (units or Decimal(0))
        last_activity[inst.id] = max(newest, last_activity.get(inst.id, newest))

    held: dict[str, TrackedKey] = {}
    for inst_id, inst in instruments.items():
        raw = price_key_for(inst)
        key = _canonical(raw) if raw else None
        if key is None:
            continue
        is_open = net_units[inst_id] > 0
        previous = held.get(key)
        if is_open or (previous is not None and previous.role == "open"):
            held[key] = TrackedKey(key, "open", None)
        else:
            newest = last_activity[inst_id]
            if previous is not None and previous.last_activity is not None:
                newest = max(newest, previous.last_activity)
            held[key] = TrackedKey(key, "closed", newest)

    tracked = dict(held)
    amfi_codes = session.scalars(
        select(Benchmark.amfi_code).where(Benchmark.archived_at.is_(None))
    ).all()
    benchmark_keys = [k for code in amfi_codes if (k := _canonical(f"AMFI:{code}"))]
    for key in benchmark_keys if amfi_codes else [_FALLBACK_INDEX]:
        if key not in tracked or tracked[key].role == "closed":
            tracked[key] = TrackedKey(key, "benchmark", None)
    return sorted(tracked.values(), key=lambda k: k.price_key)


def key_states(session: Session, tracked: Sequence[TrackedKey]) -> list[KeyState]:
    """What the store holds for each tracked key. Creates no rows (the sync does that)."""
    rows = {
        row.price_key: row
        for row in session.scalars(
            select(MarketInstrument).where(
                MarketInstrument.price_key.in_([k.price_key for k in tracked])
            )
        )
    }
    latest = latest_dates(session, [row.id for row in rows.values()])
    states = []
    for key in tracked:
        row = rows.get(key.price_key)
        if row is None:
            states.append(KeyState(key, None, None, False))
        else:
            states.append(
                KeyState(key, latest.get(row.id), row.last_attempt_for, row.upstream_dead)
            )
    return states


def due(
    states: Sequence[KeyState],
    now: datetime,
    *,
    cap: int = BACKFILL_CAP,
    include_dead: bool = False,
) -> DuePlan:
    """The keys to fetch at ``now``, in fetch order (ADR-0022 rules 9 and 10).

    A key is due for session S when S is newer than its newest stored close and it was not
    attempted for S. S is the newest session the source should have published, and for a
    closed position no later than its last activity. Dead keys are skipped unless
    ``include_dead`` (an explicit refresh retries them under the same rules). Order is role
    (open, benchmark, closed), then refresh before backfill, then price key. Backfills past
    ``cap`` are left out and ``capped`` says so; refreshes are never capped.
    """
    candidates: list[DueKey] = []
    for state in states:
        if state.dead and not include_dead:
            continue
        cal = calendar_for(resolve_price_key(state.key.price_key))
        target = latest_session(cal, now)
        if state.key.role == "closed" and state.key.last_activity is not None:
            target = min(target, session_on_or_before(cal, state.key.last_activity))
        if state.latest_close is not None and state.latest_close >= target:
            continue
        if state.last_attempt_for is not None and state.last_attempt_for >= target:
            continue
        candidates.append(DueKey(state, target, backfill=state.latest_close is None))

    candidates.sort(key=lambda d: (_ROLE_RANK[d.state.key.role], d.backfill, d.state.key.price_key))
    keys: list[DueKey] = []
    backfills = 0
    capped = False
    for candidate in candidates:
        if candidate.backfill:
            if backfills >= cap:
                capped = True
                continue
            backfills += 1
        keys.append(candidate)
    return DuePlan(keys, capped)


def attempt_for(
    price_key: str, session_date: date, newest_close: date | None, now: datetime
) -> date | None:
    """The ``last_attempt_for`` to store after a successful fetch (ADR-0022 rule 9).

    ``session_date`` when the fetch returned a close for it or later, or when its deadline
    has passed (a holiday). Otherwise ``None``: the source may still publish it.
    """
    if newest_close is not None and newest_close >= session_date:
        return session_date
    cal = calendar_for(resolve_price_key(price_key))
    if as_utc(now) >= deadline(cal, session_date):
        return session_date
    return None


# ---------------------------------------------------------------------------
# The run (ADR-0022 rules 1 and 9 to 13)
# ---------------------------------------------------------------------------

_FX_FALLBACK_DAYS = 30
_LOGGED_ERROR_CHARS = 200
_AMBIGUOUS_ISIN = "ISIN is listed under more than one AMFI scheme"

# One gate for the process, so pacing carries over from one run to the next.
_GATE = HostGate(default_host_policies())
_RUN_LOCK = threading.Lock()  # rule 13: one run at a time

_STOPS_LOCK = threading.Lock()
_RATE_LIMITED: set[str] = set()  # hosts that answered 429/403, until the next slot or manual run


def clear_rate_limit_stops() -> None:
    """Let every host be called again. A ``slot`` or ``manual`` run does this first (rule 12)."""
    with _STOPS_LOCK:
        _RATE_LIMITED.clear()


@dataclass(frozen=True, slots=True)
class PriceSources:
    """Everything a run talks to. Tests inject fakes; production builds it from settings."""

    yahoo: PriceProvider
    mfapi: PriceProvider
    amfi: AmfiBulkClient
    fx_client: httpx.Client
    fx_base_url: str
    gate: HostGate


class _RunStopped(Exception):
    """The run's stop event was set while it waited for a host. Unwinds to the key loop."""


def _amfi_pace(gate: HostGate, stop: threading.Event | None) -> Callable[[], None]:
    """The AMFI client's pause before each URL. A stop ends the wait and skips the download."""

    def pace() -> None:
        gate.wait_turn("amfi", stop)
        if stop is not None and stop.is_set():
            raise _RunStopped

    return pace


@contextmanager
def price_sources_from_settings(
    gate: HostGate = _GATE, stop: threading.Event | None = None
) -> Generator[PriceSources]:
    """The real feeds. Closes the HTTP clients when the run ends."""
    settings = get_settings()

    with (
        price_client(settings) as client,
        httpx.Client(timeout=settings.fx_fetch_timeout_secs, follow_redirects=True) as fx_client,
    ):
        yield PriceSources(
            yahoo=YahooChartProvider(client, settings.yahoo_quote_base_url),
            mfapi=MfApiProvider(client, settings.mfapi_base_url),
            amfi=AmfiBulkClient(
                client,
                [settings.amfi_navall_url, settings.amfi_navall_fallback_url],
                pace=_amfi_pace(gate, stop),
            ),
            fx_client=fx_client,
            fx_base_url=settings.frankfurter_base_url,
            gate=gate,
        )


@dataclass(frozen=True, slots=True)
class SyncResult:
    run_id: int | None  # None when another run held the lock and this one did nothing
    outcome: PriceSyncOutcomeStr | None
    keys_due: int = 0
    keys_fetched: int = 0
    rows_written: int = 0
    capped: bool = False
    error_categories: list[PriceErrorCategoryStr] = field(default_factory=list)
    already_running: bool = False


@dataclass(slots=True)
class _Tally:
    categories: set[PriceErrorCategoryStr] = field(default_factory=set)
    due: int = 0
    fetched: int = 0
    rows: int = 0
    capped: bool = False
    stopped: bool = False

    def outcome(self) -> PriceSyncOutcomeStr:
        if self.stopped:
            return "stopped"
        return "partial" if self.categories or self.capped else "ok"

    def sorted_categories(self) -> list[PriceErrorCategoryStr]:
        return sorted(self.categories)


def _naive(instant: datetime) -> datetime:
    return as_utc(instant).replace(tzinfo=None)


class _Run:
    """One run's working state: the session, the tally, and what it has learned about hosts."""

    def __init__(
        self,
        session: Session,
        sources: PriceSources,
        now: Callable[[], datetime],
        stop: threading.Event | None,
        tally: _Tally,
    ) -> None:
        self.session = session
        self.sources = sources
        self.now = now
        self.stop = stop
        self.tally = tally
        self.overlap = timedelta(days=get_settings().price_refresh_overlap_days)
        self.run_stops: dict[str, PriceErrorCategoryStr] = {}  # network/tls: this run only
        self.bulk: bool | None = None  # None: not tried, True: loaded, False: failed this run
        self.died: set[str] = set()  # keys marked dead in this run: nothing revives them in it

    # -- orchestration ------------------------------------------------------

    def run(self, trigger: PriceSyncTriggerStr, cap: int) -> None:
        if self._stopping():
            return
        if trigger != "nudge":  # stamping a new USD write already ensured its FX dates
            self._sync_fx()
        plan = self._plan(trigger, cap)
        self.tally.due = len(plan.keys)
        self.tally.capped = plan.capped
        for due_key in plan.keys:
            if self._stopping():
                break
            self._sync_key(due_key)
        self._revive_dead()

    def _stopping(self) -> bool:
        if self.stop is not None and self.stop.is_set():
            self.tally.stopped = True
        return self.tally.stopped

    def _plan(self, trigger: PriceSyncTriggerStr, cap: int) -> DuePlan:
        states = key_states(self.session, tracked_keys(self.session))
        plan = due(states, self.now(), cap=cap, include_dead=trigger == "manual")
        if trigger == "nudge":  # a new key was added: fetch only keys never fetched
            return DuePlan([k for k in plan.keys if k.backfill], plan.capped)
        return plan

    # -- FX -----------------------------------------------------------------

    def _sync_fx(self) -> None:
        """Fill ``fx_rates`` from the first USD trade to today (cross-tenant by design)."""
        end = as_utc(self.now()).astimezone(clock.BUSINESS_TZ).date()
        earliest = self.session.scalar(
            select(func.min(InvestmentTransaction.date))
            .join(Instrument, Instrument.id == InvestmentTransaction.instrument_id)
            .where(Instrument.currency == "USD")
        )
        result = refresh_fx_rates(
            self.session,
            client=self.sources.fx_client,
            base_url=self.sources.fx_base_url,
            # Every USD trade may be dated after today; the range must not run backwards.
            start=min(earliest or end - timedelta(days=_FX_FALLBACK_DAYS), end),
            end=end,
        )
        self.session.commit()
        if result.fetch_errors:
            tls = result.error is not None and _is_tls_failure(result.error)
            self.tally.categories.add("tls" if tls else "upstream")
        if result.rates_inserted:
            bump_prices_version()

    # -- one key ------------------------------------------------------------

    def _sync_key(self, due_key: DueKey) -> None:
        key = due_key.state.key.price_key
        resolved = resolve_price_key(key)
        instrument = ensure_instrument(self.session, key)
        # A new row's INSERT opens SQLite's write transaction. Commit it now, so the lock is not
        # held through the pacing wait, the AMFI download and the fetch (autoflush is off, so
        # everything after this stays in memory until the commit below).
        self.session.commit()
        try:
            if resolved.asset_class == "mf":
                written = self._mutual_fund(instrument, resolved, due_key)
            else:
                written = self._yahoo(instrument, resolved, due_key)
        except _RunStopped:  # the stop arrived while the AMFI client was pausing
            self._stopping()
            written = 0
        self.session.commit()
        self.tally.rows += written
        if written:
            bump_prices_version()

    def _yahoo(self, inst: MarketInstrument, resolved: ResolvedKey, due_key: DueKey) -> int:
        if resolved.provider_symbol is None or self._blocked("yahoo"):
            return 0
        fetch = partial(
            self.sources.yahoo.fetch_history, resolved.provider_symbol, self._start(due_key)
        )
        return self._apply(inst, due_key, self._fetch("yahoo", inst, due_key, fetch))

    def _mutual_fund(self, inst: MarketInstrument, resolved: ResolvedKey, due_key: DueKey) -> int:
        latest = due_key.state.latest_close
        if latest is not None:
            before_target = session_on_or_before(AMFI, due_key.session_date - timedelta(days=1))
            if latest >= before_target and self._load_bulk():
                return self._from_bulk(inst, resolved, due_key)
        return self._from_mfapi(inst, resolved, due_key)

    def _from_bulk(self, inst: MarketInstrument, resolved: ResolvedKey, due_key: DueKey) -> int:
        """The bulk file's row alone closes a one-session gap: no per-scheme request."""
        row = self._bulk_row(resolved.price_key, resolved.provider_symbol or inst.provider_symbol)
        if row is None or row.nav_date > due_key.session_date:
            # The file does not list the scheme, or is already past the session this run closes
            # (it would skip that session). Not served: mfapi has the history, with the overlap.
            return self._from_mfapi(inst, resolved, due_key)
        if not inst.provider_symbol:
            inst.provider_symbol = row.scheme_code
        written = record_point(self.session, inst, PricePoint(row.nav_date, to_micros(row.nav)))
        self._attempted(inst, due_key, row.nav_date)
        return written

    def _from_mfapi(self, inst: MarketInstrument, resolved: ResolvedKey, due_key: DueKey) -> int:
        if self._blocked("mfapi"):
            return 0
        code = resolved.provider_symbol or inst.provider_symbol
        if code is None:  # an ISIN key: its scheme code comes from the bulk file
            if not self._load_bulk():
                return 0  # the bulk's failure is already in the run's categories
            code = self.sources.amfi.scheme_code_for(resolved.price_key)
            if code is None:
                if self.sources.amfi.is_ambiguous(resolved.price_key):
                    return self._ambiguous_isin(inst, due_key)
                self._not_found(inst, due_key, "ISIN not in AMFI NAVAll")
                return 0
            inst.provider_symbol = code
        fetch = partial(self.sources.mfapi.fetch_history, code, self._start(due_key))
        outcome = self._request("mfapi", inst, fetch)
        if isinstance(outcome, InstrumentNotFound):
            return self._listed_or_not_found(inst, resolved, due_key, code, str(outcome))
        return self._apply(inst, due_key, outcome)

    def _listed_or_not_found(
        self, inst: MarketInstrument, resolved: ResolvedKey, due_key: DueKey, code: str, why: str
    ) -> int:
        """mfapi lags on new schemes. When NAVAll lists the fund, its row is the close."""
        if not self._load_bulk():
            return 0  # cannot tell: the bulk's failure is already in the run's categories
        row = self._bulk_row(resolved.price_key, code)
        if row is None:
            self._not_found(inst, due_key, why)
            return 0
        if row.nav_date > due_key.session_date:
            return 0  # listed, but not yet for this session's close: no answer, no count
        written = record_point(self.session, inst, PricePoint(row.nav_date, to_micros(row.nav)))
        self._attempted(inst, due_key, row.nav_date)
        return written

    def _ambiguous_isin(self, inst: MarketInstrument, due_key: DueKey) -> int:
        """NAVAll lists the ISIN under several schemes (rule 21), so no price is picked.

        Not a not-found: the source knows the fund, and counting it would kill the key.
        The reason is kept on the key and the session settled, so the file is not downloaded
        again for it on every run.
        """
        self._log_failed(inst, "upstream", _AMBIGUOUS_ISIN)
        mark_error(self.session, inst, "upstream", _AMBIGUOUS_ISIN)
        inst.last_attempt_for = due_key.session_date
        return 0

    def _start(self, due_key: DueKey) -> date | None:
        """``None`` fetches the full history, else the overlap re-reads recent corrections."""
        latest = due_key.state.latest_close
        return None if due_key.backfill or latest is None else latest - self.overlap

    def _apply(self, inst: MarketInstrument, due_key: DueKey, result: FetchResult | None) -> int:
        if result is None:
            return 0
        written = apply_fetch_result(self.session, inst, result)
        self._attempted(inst, due_key, max((p.day for p in result.points), default=None))
        return written

    def _attempted(self, inst: MarketInstrument, due_key: DueKey, newest: date | None) -> None:
        """A key got a close: store ``last_attempt_for`` when rule 9 says the session is done."""
        self.tally.fetched += 1
        attempted = attempt_for(
            due_key.state.key.price_key, due_key.session_date, newest, self.now()
        )
        if attempted is not None:
            inst.last_attempt_for = attempted

    # -- hosts --------------------------------------------------------------

    def _blocked(self, host: str) -> bool:
        """Whether ``host`` is stopped. A skipped key adds the stop's category to the run."""
        category = self.run_stops.get(host)
        if category is None:
            with _STOPS_LOCK:
                category = "rate_limited" if host in _RATE_LIMITED else None
        if category is not None:
            self.tally.categories.add(category)
        return category is not None

    def _fail_host(self, host: str, exc: ProviderError) -> None:
        self.tally.categories.add(exc.category)
        if isinstance(exc, RateLimited):
            with _STOPS_LOCK:
                _RATE_LIMITED.add(host)
            logger.warning("price_host_rate_limited", host=host)
        elif exc.category in ("network", "tls"):
            self.run_stops[host] = exc.category
            logger.warning("price_host_unreachable", host=host, category=exc.category)

    def _request(
        self, host: str, inst: MarketInstrument, call: Callable[[], FetchResult]
    ) -> FetchResult | InstrumentNotFound | None:
        """One paced request.

        The source's not-found answer comes back for the caller to settle. Any other failure is
        recorded on ``inst`` and returns ``None``, as does a stop during the wait.
        """
        self.sources.gate.wait_turn(host, self.stop)
        if self._stopping():  # the wait ended early: do not start a request
            return None
        try:
            return call()
        except InstrumentNotFound as exc:
            self._log_failed(inst, "not_found", str(exc))
            return exc
        except ProviderError as exc:
            self._log_failed(inst, exc.category, str(exc))
            self._fail_host(host, exc)
            mark_error(self.session, inst, exc.category, str(exc))
        return None

    def _fetch(
        self, host: str, inst: MarketInstrument, due_key: DueKey, call: Callable[[], FetchResult]
    ) -> FetchResult | None:
        """:meth:`_request`, counting a not-found answer against the key."""
        outcome = self._request(host, inst, call)
        if isinstance(outcome, InstrumentNotFound):
            self._not_found(inst, due_key, str(outcome))
            return None
        return outcome

    @staticmethod
    def _log_failed(inst: MarketInstrument, category: str, message: str) -> None:
        logger.warning(
            "price_fetch_failed",
            price_key=inst.price_key,
            category=category,
            error=message[:_LOGGED_ERROR_CHARS],
        )

    def _not_found(self, inst: MarketInstrument, due_key: DueKey, message: str) -> None:
        """Count one not-found answer for the session this run was closing, and settle it.

        Setting ``last_attempt_for`` makes the key not due again until the next session, so a
        nudge, a boot or a refresh in between cannot count a second answer: a key dies after
        three sessions, not three runs. A network, TLS or rate-limit failure never gets here.
        """
        self.tally.categories.add("not_found")
        inst.last_attempt_for = due_key.session_date
        if mark_not_found(self.session, inst, message):
            self.died.add(inst.price_key)
            logger.warning("price_key_dead", price_key=inst.price_key)

    # -- the AMFI bulk file -------------------------------------------------

    def _load_bulk(self) -> bool:
        """Load NAVAll at most once per run. False when the host is stopped or the load failed."""
        if self.bulk is True:
            return True
        if self._blocked("amfi") or self.bulk is False:
            return False
        try:
            self.sources.amfi.load()
        except ProviderError as exc:
            self._fail_host("amfi", exc)
            self.bulk = False
        else:
            self.bulk = True
        return self.bulk

    def _bulk_row(self, price_key: str, scheme_code: str | None) -> AmfiNavRow | None:
        amfi = self.sources.amfi
        row = amfi.by_isin(price_key) if is_isin(price_key) else None
        if row is None and scheme_code:
            row = amfi.by_code(scheme_code)
        return row

    def _revive_dead(self) -> None:
        """A dead MF key found in the file this run is alive again. Costs no request."""
        if self.bulk is not True:
            return
        dead = self.session.scalars(
            select(MarketInstrument).where(
                MarketInstrument.asset_class == "mf", MarketInstrument.upstream_dead.is_(True)
            )
        ).all()
        revived = 0
        for inst in dead:
            scheme_code = resolve_price_key(inst.price_key).provider_symbol or inst.provider_symbol
            try:
                found = self._bulk_row(inst.price_key, scheme_code) is not None
            except (ProviderError, _RunStopped):
                return  # the cached file expired and the reload failed or was stopped: next run
            if found and inst.price_key not in self.died:
                inst.upstream_dead = False
                inst.not_found_count = 0
                revived += 1
                logger.info("price_key_revived", price_key=inst.price_key)
        if revived:
            self.session.commit()


def _open_run(
    session_factory: Callable[[], AbstractContextManager[Session]],
    trigger: PriceSyncTriggerStr,
    now: Callable[[], datetime],
) -> int:
    """Insert and commit the run row first, so a killed run shows no ``finished_at``."""
    with session_factory() as session:
        run = PriceSyncRun(trigger=trigger, started_at=_naive(now()))
        session.add(run)
        session.commit()
        return run.id


def _close_run(
    session_factory: Callable[[], AbstractContextManager[Session]],
    run_id: int,
    now: Callable[[], datetime],
    outcome: PriceSyncOutcomeStr,
    tally: _Tally,
) -> None:
    with session_factory() as session:
        run = session.get(PriceSyncRun, run_id)
        if run is None:
            return
        run.finished_at = _naive(now())
        run.outcome = outcome
        run.keys_due = tally.due
        run.keys_fetched = tally.fetched
        run.rows_written = tally.rows
        run.error_categories = ",".join(tally.sorted_categories())
        session.commit()


def _run_once(
    trigger: PriceSyncTriggerStr,
    session_factory: Callable[[], AbstractContextManager[Session]],
    sources: PriceSources,
    stop: threading.Event | None,
    now: Callable[[], datetime],
    cap: int,
) -> SyncResult:
    run_id = _open_run(session_factory, trigger, now)
    tally = _Tally()
    try:
        with session_factory() as session:
            try:
                _Run(session, sources, now, stop, tally).run(trigger, cap)
            except Exception:
                session.rollback()
                raise
    except Exception:
        # A ProviderError never gets here (each key records its own), so this is a bug.
        logger.exception("price_sync_failed", run_id=run_id, trigger=trigger)
        _close_run(session_factory, run_id, now, "failed", tally)
        raise
    outcome = tally.outcome()
    _close_run(session_factory, run_id, now, outcome, tally)
    logger.info(
        "price_sync_finished",
        run_id=run_id,
        trigger=trigger,
        outcome=outcome,
        keys_due=tally.due,
        keys_fetched=tally.fetched,
        rows_written=tally.rows,
        categories=tally.sorted_categories(),
    )
    return SyncResult(
        run_id=run_id,
        outcome=outcome,
        keys_due=tally.due,
        keys_fetched=tally.fetched,
        rows_written=tally.rows,
        capped=tally.capped,
        error_categories=tally.sorted_categories(),
    )


def sync_prices(
    *,
    trigger: PriceSyncTriggerStr,
    session_factory: Callable[[], AbstractContextManager[Session]] = SessionLocal,
    sources: PriceSources | None = None,
    stop: threading.Event | None = None,
    now: Callable[[], datetime] = clock.utcnow,
    cap: int = BACKFILL_CAP,
) -> SyncResult:
    """One run: FX first, then each due key in sequence, one commit per key (rules 11 to 13).

    A ``nudge`` run skips FX: it only backfills keys never fetched, and stamping a trade already
    fetched the FX dates it needed (``fx_service.ensure_fx_rates``).

    ``sources=None`` builds the real feeds from settings and closes them at the end. A call
    while another run holds the lock returns ``already_running`` and does nothing (rerunning
    after it is the scheduler's job). A ``slot`` or ``manual`` run first clears the hosts that
    a 429/403 stopped. ``stop`` is checked between keys. Provider failures are recorded per
    key and never raise; anything else is a bug, so the run row says ``failed`` and it raises.
    """
    if not _RUN_LOCK.acquire(blocking=False):
        logger.info("price_sync_skipped", trigger=trigger, reason="already_running")
        return SyncResult(run_id=None, outcome=None, already_running=True)
    try:
        if trigger in ("slot", "manual"):
            clear_rate_limit_stops()
        if sources is not None:
            return _run_once(trigger, session_factory, sources, stop, now, cap)
        with price_sources_from_settings(stop=stop) as built:
            return _run_once(trigger, session_factory, built, stop, now, cap)
    finally:
        _RUN_LOCK.release()
