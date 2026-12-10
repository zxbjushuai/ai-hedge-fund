"""Simulation runner — run_cycle day-by-day over cached historical data."""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from hedge_fund.brokers import SimBroker
from hedge_fund.data.mock_client import MockDataClient
from hedge_fund.failures import classify_cycle_failure
from hedge_fund.features.snapshot import MIN_PERIODS
from hedge_fund.fund import (
    Fund,
    fund_spec_fingerprint,
    load_spec,
    normalize_universe,
    PersonaRefreshPolicy,
)
from hedge_fund.llm import LLMClient
from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import (
    EarningsCache,
    MetricsCache,
    PriceCache,
    SimCycleRecord,
    SimNavSnapshot,
    SimRun,
    SimTradeLog,
)
from hedge_fund.pipeline import run_cycle
from hedge_fund.pipeline.models import CorporateActionRecord
from hedge_fund.simulation.audit import persist_completed_cycle, persist_failed_cycle
from hedge_fund.simulation.cancellation import (
    SimulationCancelled,
    SimulationNotCancellable,
)
from hedge_fund.simulation.carried import CarriedBook, load_carried_book
from hedge_fund.simulation.limits import SIMULATION_TICKER_LIMIT
from hedge_fund.simulation.observation import RunObservation
from hedge_fund.simulation.persona_state import PersonaSignalEngine
from hedge_fund.simulation.resume import (
    ResumeError,
    ResumePoint,
    SimulationNotResumable,
)

logger = logging.getLogger(__name__)

_RUNNERS: dict[int, "SimRunner"] = {}
_LOCK = threading.Lock()
_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _persona_policy_payload(raw: str | None) -> dict | None:
    """Decode a persisted policy, backfilling fields added after the run."""
    if not raw:
        return None
    payload = json.loads(raw)
    payload.setdefault("minimum_history_periods", MIN_PERIODS)
    return payload


def _benchmark_closes(
    db_path: str, benchmark: str, start: str, end: str,
) -> dict[str, float]:
    """Cached benchmark closes in date order for the requested window."""
    with get_session(db_path) as session:
        rows = session.execute(
            select(PriceCache.date, PriceCache.adjusted_close).where(
                PriceCache.ticker == benchmark.upper(),
                PriceCache.date >= start, PriceCache.date <= end,
                PriceCache.price_mode == "raw",
                PriceCache.adjusted_close.is_not(None),
            )
            .order_by(PriceCache.date)
        ).all()
    return {date: float(close) for date, close in rows if close > 0}


def _trading_days(db_path: str, benchmark: str, start: str, end: str) -> list[str]:
    """Actual market days defined exclusively by cached benchmark bars."""
    return list(_benchmark_closes(db_path, benchmark, start, end))


def estimate_filing_prompt_calls(
    db_path: str,
    tickers: list[str],
    trading_days: list[str],
    persona_names: set[str],
) -> int:
    """Cold-cache calls for bootstrap snapshots plus visible filing changes.

    Signals are formed on every trading day except the final execution day.
    Exact daily prices do not enter the quarterly fundamentals prompt.
    """
    if len(trading_days) < 2 or not persona_names:
        return 0
    first_signal_day = trading_days[0]
    last_signal_day = trading_days[-2]
    snapshot_count = 0
    with get_session(db_path) as session:
        for ticker in sorted(set(t.upper() for t in tickers)):
            changes = session.execute(
                select(MetricsCache.filing_date)
                .where(
                    MetricsCache.ticker == ticker,
                    MetricsCache.filing_date > first_signal_day,
                    MetricsCache.filing_date <= last_signal_day,
                )
                .distinct()
            ).scalars().all()
            snapshot_count += 1 + len(changes)
    return snapshot_count * len(persona_names)


def estimate_persona_event_schedule(
    db_path: str,
    tickers: list[str],
    trading_days: list[str],
    persona_names: set[str],
    policy: PersonaRefreshPolicy,
) -> dict:
    """Replay a cold-cache, successful-refresh event timeline from SQLite."""
    reason_counts = {
        reason: 0 for reason in (
            "bootstrap", "new_filing", "actionable_earnings",
            "valuation_change", "max_age", "universe_entry",
        )
    }
    signal_days = trading_days[:-1]
    if not signal_days or not persona_names:
        return {
            "estimated_llm_calls": 0,
            "estimated_refresh_events": 0,
            "persona_count": len(persona_names),
            "event_reason_counts": reason_counts,
        }

    refresh_events = 0
    with get_session(db_path) as session:
        for ticker in sorted(set(t.upper() for t in tickers)):
            price_rows = session.execute(
                select(PriceCache.date, PriceCache.close).where(
                    PriceCache.ticker == ticker,
                    PriceCache.date >= (
                        date.fromisoformat(signal_days[0]) - timedelta(days=7)
                    ).isoformat(),
                    PriceCache.date <= signal_days[-1],
                ).order_by(PriceCache.date)
            ).all()
            metric_rows = session.execute(
                select(MetricsCache.id, MetricsCache.filing_date).where(
                    MetricsCache.ticker == ticker,
                    MetricsCache.filing_date <= signal_days[-1],
                ).order_by(MetricsCache.filing_date, MetricsCache.id)
            ).all()
            earnings_rows = session.execute(
                select(EarningsCache.announcement_date).where(
                    EarningsCache.ticker == ticker,
                    EarningsCache.announcement_date <= signal_days[-1],
                    EarningsCache.surprise_pct.is_not(None),
                    EarningsCache.surprise_pct != 0,
                ).order_by(EarningsCache.announcement_date)
            ).scalars().all()

            source_date: str | None = None
            anchor: float | None = None
            filing_marker: tuple | None = None
            earnings_marker: str | None = None
            for day_index, signal_day in enumerate(signal_days):
                cutoff = date.fromisoformat(signal_day) - timedelta(days=7)
                prices = [
                    (row_date, float(close)) for row_date, close in price_rows
                    if cutoff.isoformat() <= row_date <= signal_day and close > 0
                ]
                visible_metrics = [row for row in metric_rows if row.filing_date <= signal_day]
                if not prices or len(visible_metrics) < policy.minimum_history_periods:
                    continue
                current_close = prices[-1][1]
                current_filing = tuple(row.id for row in visible_metrics[-20:])
                visible_earnings = [value for value in earnings_rows if value <= signal_day]
                current_earnings = visible_earnings[-1] if visible_earnings else None
                reasons: list[str] = []
                if source_date is None:
                    reasons.append("bootstrap" if day_index == 0 else "universe_entry")
                    if current_earnings:
                        reasons.append("actionable_earnings")
                else:
                    # Cached rows prefer SEC acceptance dates and retain a
                    # conservative estimate only when no safe match exists.
                    if filing_marker != current_filing:
                        reasons.append("new_filing")
                    if current_earnings and current_earnings != earnings_marker:
                        reasons.append("actionable_earnings")
                    if (
                        anchor
                        and abs((current_close / anchor - 1) * 100) + 1e-9
                        >= policy.valuation_change_pct
                    ):
                        reasons.append("valuation_change")
                    if (
                        date.fromisoformat(signal_day) - date.fromisoformat(source_date)
                    ).days >= policy.max_age_days:
                        reasons.append("max_age")
                if not reasons:
                    continue
                refresh_events += 1
                for reason in reasons:
                    reason_counts[reason] += 1
                source_date = signal_day
                anchor = current_close
                filing_marker = current_filing
                earnings_marker = current_earnings

    return {
        "estimated_llm_calls": refresh_events * len(persona_names),
        "estimated_refresh_events": refresh_events,
        "persona_count": len(persona_names),
        "event_reason_counts": reason_counts,
    }


def validate_cached_data(
    db_path: str,
    tickers: list[str],
    benchmark: str,
    start: str,
    end: str,
    require_earnings: bool = True,
    minimum_history_periods: int = MIN_PERIODS,
) -> tuple[list[str], list[str]]:
    """Fail-fast point-in-time coverage validation shared by API and runner."""
    if not 1 <= minimum_history_periods <= 20:
        raise ValueError("minimum history periods must be between 1 and 20")
    days = _trading_days(db_path, benchmark, start, end)
    errors: list[str] = []
    warnings: list[str] = []
    if len(days) < 2:
        errors.append(
            f"{benchmark}: benchmark cache must cover at least two trading days; "
            "fetch benchmark prices in Data Cache first"
        )
    tickers_with_prices = 0
    with get_session(db_path) as session:
        benchmark_rows = session.query(PriceCache).filter(
            PriceCache.ticker == benchmark.upper(),
            PriceCache.date >= start,
            PriceCache.date <= end,
        ).all()
        if benchmark_rows and any(
            row.price_mode != "raw" or row.adjusted_close is None
            for row in benchmark_rows
        ):
            errors.append(
                f"{benchmark}: benchmark cache contains legacy or incomplete price rows; "
                "refresh benchmark prices in Data Cache"
            )
        for ticker in tickers:
            ticker_rows = session.query(PriceCache).filter(
                PriceCache.ticker == ticker, PriceCache.date >= start, PriceCache.date <= end
            ).all()
            ticker_days = len(ticker_rows)
            if ticker_days == 0:
                warnings.append(
                    f"{ticker}: no cached prices in requested range; ticker will be skipped"
                )
            else:
                tickers_with_prices += 1
                if any(row.price_mode != "raw" for row in ticker_rows):
                    errors.append(
                        f"{ticker}: cache contains legacy or mixed price modes; "
                        "refresh prices in Data Cache"
                    )
            visible_metrics = session.query(MetricsCache).filter(
                MetricsCache.ticker == ticker, MetricsCache.filing_date <= start
            ).count()
            if visible_metrics < minimum_history_periods:
                warnings.append(
                    f"{ticker}: only {visible_metrics} visible quarterly metrics at start; "
                    f"configured minimum history requires {minimum_history_periods} "
                    "(LLM models will abstain until eligible)"
                )
            earnings = session.query(EarningsCache).filter(
                EarningsCache.ticker == ticker,
                EarningsCache.announcement_date <= end,
                EarningsCache.surprise_pct.is_not(None),
                EarningsCache.surprise_pct != 0,
            ).count()
            if require_earnings and earnings == 0:
                warnings.append(f"{ticker}: no actionable EPS surprise; PEAD will be disabled if unavailable for the whole universe")
            elif earnings == 0:
                warnings.append(f"{ticker}: no earnings events; PEAD will be neutral")
    if tickers_with_prices == 0:
        errors.append("no universe ticker has cached prices in the requested range")
    return errors, warnings


def disable_unavailable_models(spec, db_path: str, tickers: list[str], end: str) -> list[str]:
    """Disable optional strategies whose cached inputs cannot produce a signal."""
    warnings: list[str] = []
    has_pead = any(model.name == "pead" for strategy in spec.strategies for model in strategy.models)
    if has_pead:
        with get_session(db_path) as session:
            actionable = session.query(EarningsCache).filter(
                EarningsCache.ticker.in_([ticker.upper() for ticker in tickers]),
                EarningsCache.announcement_date <= end,
                EarningsCache.surprise_pct.is_not(None),
                EarningsCache.surprise_pct != 0,
            ).count()
        if actionable == 0:
            for strategy in spec.strategies:
                strategy.models = [model for model in strategy.models if model.name != "pead"]
            spec.strategies = [strategy for strategy in spec.strategies if strategy.models]
            warnings.append("PEAD disabled: cached Yahoo earnings contain no actionable EPS surprise")
    if not spec.strategies:
        raise ValueError("no strategy has usable cached inputs")
    return warnings


class SimRunner:
    """Run a fund simulation day-by-day against cached price/metrics data."""

    def __init__(
        self,
        sim_run_id: int,
        tickers: list[str],
        start_date: str,
        end_date: str,
        initial_capital: float,
        benchmark: str,
        db_path: str,
        fund_spec_path: str,
        llm: LLMClient | None = None,
        fee_rate: float = 0.001,
        carried_from_run_id: int | None = None,
        resume_point: ResumePoint | None = None,
    ) -> None:
        self._id = sim_run_id
        self._tickers = tickers
        self._start = start_date
        self._end = end_date
        self._capital = initial_capital
        self._benchmark = benchmark
        self._db_path = db_path
        self._fund_spec_path = fund_spec_path
        self._llm = llm
        self._fee_rate = fee_rate
        self._carried_from_run_id = carried_from_run_id
        self._resume_point = resume_point
        self._thread: threading.Thread | None = None
        self._concurrency = 1
        self.observer = None
        self._cancel_event = threading.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls,
        tickers: list[str],
        start_date: str,
        end_date: str,
        initial_capital: float,
        db_path: str,
        fund_spec_path: str,
        benchmark: str = "SPY",
        name: str = "",
        fee_rate: float = 0.001,
        llm: LLMClient | None = None,
        llm_provider: str | None = None,
        llm_protocol: str | None = None,
        llm_model: str | None = None,
        llm_connection_id: int | None = None,
        llm_connection_name: str | None = None,
        llm_base_url: str | None = None,
        llm_concurrency: int = 1,
        preflight_summary: dict | None = None,
        carried_from_run_id: int | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        """Create a SimRun row and return its id. Call start() to run."""
        tickers = normalize_universe(tickers)
        if len(tickers) > SIMULATION_TICKER_LIMIT:
            raise ValueError(
                f"simulation supports at most {SIMULATION_TICKER_LIMIT} tickers; "
                f"received {len(tickers)}"
            )
        init_db(db_path)
        if type(llm_concurrency) is not int or not 1 <= llm_concurrency <= 8:
            raise ValueError("llm_concurrency must be an integer between 1 and 8")
        spec_path = Path(fund_spec_path)
        configured_spec = load_spec(fund_spec_path) if spec_path.exists() else None
        configured_policy = (
            configured_spec.persona_refresh
            if configured_spec is not None else PersonaRefreshPolicy()
        )
        fund_spec_hash = (
            fund_spec_fingerprint(configured_spec)
            if configured_spec is not None else None
        )
        benchmark = benchmark.strip().upper()
        if not benchmark:
            raise ValueError("benchmark is empty")
        if carried_from_run_id is not None:
            carried_book = load_carried_book(
                db_path,
                carried_from_run_id,
                expected_start=start_date,
                expected_tickers=tickers,
                expected_benchmark=benchmark,
            )
            initial_capital = carried_book.nav
        if llm is not None:
            client_protocol = getattr(llm, "protocol", None)
            if llm_provider is not None and llm_provider != llm.provider:
                raise ValueError("persisted LLM provider does not match the injected client")
            if (
                llm_protocol is not None
                and client_protocol is not None
                and llm_protocol != client_protocol
            ):
                raise ValueError("persisted LLM protocol does not match the injected client")
            if llm_model is not None and llm_model != llm.model:
                raise ValueError("persisted LLM model does not match the injected client")
            llm_provider, llm_protocol, llm_model = (
                llm.provider,
                client_protocol or llm_protocol,
                llm.model,
            )
        session = get_session(db_path)
        observation = None
        try:
            days = _trading_days(db_path, benchmark, start_date, end_date)
            if len(days) < 2:
                raise ValueError(
                    f"{benchmark}: benchmark cache must cover at least two trading days"
                )
            run = SimRun(
                name=name,
                tickers=json.dumps(tickers),
                benchmark=benchmark,
                llm_provider=llm_provider,
                llm_protocol=llm_protocol,
                llm_model=llm_model,
                llm_connection_id=llm_connection_id,
                llm_connection_name=llm_connection_name,
                llm_base_url=llm_base_url,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                fee_rate=fee_rate,
                fund_spec_hash=fund_spec_hash,
                idempotency_key=idempotency_key,
                carried_from_run_id=carried_from_run_id,
                status="pending",
                total_days=len(days),
                persona_refresh_policy=configured_policy.model_dump_json(),
                execution_config=json.dumps({"llm_concurrency": llm_concurrency,
                                             "preflight": preflight_summary}),
            )
            session.add(run)
            session.flush()
            observation = RunObservation(run.id, llm_concurrency,
                                         Path(db_path).resolve().parent / "logs" / "simulations")
            session.commit()
            sim_id = run.id
        except Exception:
            if observation is not None:
                observation.close()
            raise
        finally:
            session.close()

        with _LOCK:
            runner = cls(
                sim_run_id=sim_id,
                tickers=tickers,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                benchmark=benchmark,
                db_path=db_path,
                fund_spec_path=fund_spec_path,
                llm=llm,
                fee_rate=fee_rate,
                carried_from_run_id=carried_from_run_id,
            )
            _RUNNERS[sim_id] = runner
            runner._concurrency = llm_concurrency
            runner.observer = observation
            observation.emit("created", connection_id=llm_connection_id,
                             provider=llm_provider, protocol=llm_protocol, model=llm_model,
                             execution_config={"llm_concurrency": llm_concurrency,
                                               "preflight": preflight_summary})
        return sim_id

    @classmethod
    def resume(
        cls,
        point: ResumePoint,
        db_path: str,
        fund_spec_path: str,
        llm: LLMClient | None = None,
    ) -> int:
        """Attach a new worker to a failed run from its last committed cycle."""
        init_db(db_path)
        if not point.fund_spec_hash:
            raise ResumeError("run has no persisted fund-spec fingerprint")
        try:
            current_spec = load_spec(fund_spec_path)
        except (OSError, ValueError) as exc:
            raise ResumeError(f"could not load the fund specification: {exc}") from exc
        if fund_spec_fingerprint(current_spec) != point.fund_spec_hash:
            raise ResumeError("fund specification changed since the run started")
        if llm is not None:
            provider = getattr(llm, "provider", None)
            protocol = getattr(llm, "protocol", None)
            model = getattr(llm, "model", None)
            if point.llm_provider in (None, "none"):
                raise ResumeError("this run has no persisted LLM client")
            if provider != point.llm_provider:
                raise ResumeError(
                    "persisted LLM provider does not match the injected client"
                )
            if (
                point.llm_protocol is not None
                and protocol is not None
                and point.llm_protocol != protocol
            ):
                raise ResumeError(
                    "persisted LLM protocol does not match the injected client"
                )
            if point.llm_model not in (None, "none") and model != point.llm_model:
                raise ResumeError(
                    "persisted LLM model does not match the injected client"
                )
        elif point.llm_provider not in (None, "none"):
            raise ResumeError("resume requires the persisted LLM client")

        observation = RunObservation(
            point.run_id,
            point.llm_concurrency,
            Path(db_path).resolve().parent / "logs" / "simulations",
        )
        claimed = False
        runner: SimRunner | None = None
        try:
            with _LOCK:
                if _RUNNERS.get(point.run_id) is not None:
                    raise SimulationNotResumable(
                        f"simulation {point.run_id} still has an attached worker"
                    )
                with get_session(db_path) as session:
                    updated = session.execute(
                        update(SimRun)
                        .where(
                            SimRun.id == point.run_id,
                            SimRun.status == "failed",
                        )
                        .values(
                            status="running",
                            current_day=point.next_cycle_number,
                            final_nav=None,
                            completed_at=None,
                            error_message=None,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if not updated.rowcount:
                        session.rollback()
                        current = session.get(SimRun, point.run_id)
                        if current is None:
                            raise LookupError(
                                f"simulation {point.run_id} does not exist"
                            )
                        raise SimulationNotResumable(
                            f"simulation {point.run_id} is {current.status}, not failed"
                        )
                    session.commit()
                claimed = True
                runner = cls(
                    sim_run_id=point.run_id,
                    tickers=list(point.tickers),
                    start_date=point.start_date,
                    end_date=point.end_date,
                    initial_capital=point.initial_capital,
                    benchmark=point.benchmark,
                    db_path=db_path,
                    fund_spec_path=fund_spec_path,
                    llm=llm,
                    fee_rate=point.fee_rate,
                    carried_from_run_id=point.carried_from_run_id,
                    resume_point=point,
                )
                runner._concurrency = point.llm_concurrency
                runner.observer = observation
                _RUNNERS[point.run_id] = runner
                observation.emit(
                    "resumed",
                    connection_id=point.llm_connection_id,
                    provider=point.llm_provider,
                    protocol=point.llm_protocol,
                    model=point.llm_model,
                    resume_from_cycle=point.book.cycle_number,
                    resume_from_date=point.book.valuation_date,
                    execution_config={
                        "llm_concurrency": point.llm_concurrency,
                        "resume_from_cycle": point.book.cycle_number,
                    },
                )
        except Exception:
            observation.close()
            if runner is not None:
                with _LOCK:
                    if _RUNNERS.get(point.run_id) is runner:
                        _RUNNERS.pop(point.run_id, None)
            if claimed:
                try:
                    with get_session(db_path) as session:
                        session.execute(
                            update(SimRun)
                            .where(
                                SimRun.id == point.run_id,
                                SimRun.status == "running",
                            )
                            .values(
                                status="failed",
                                error_message=(
                                    "Could not attach a resume worker; retry after "
                                    "checking backend logs."
                                ),
                            )
                            .execution_options(synchronize_session=False)
                        )
                        session.commit()
                except Exception:
                    logger.exception("could not roll back resume claim for sim %s",
                                     point.run_id)
            raise
        return point.run_id

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def request_cancel(self) -> None:
        """Ask the process-local worker to stop at its next checkpoint."""
        self._cancel_event.set()

    def _check_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise SimulationCancelled("simulation cancelled by user")

    @classmethod
    def cancel(cls, sim_id: int, db_path: str) -> dict | None:
        """Request cancellation and return the resulting persisted status."""
        init_db(db_path)
        stamp = datetime.now(timezone.utc).isoformat()
        with _LOCK:
            runner = _RUNNERS.get(sim_id)
        owns_run = (
            runner is not None
            and Path(runner._db_path).resolve() == Path(db_path).resolve()
        )
        with get_session(db_path) as session:
            run = session.execute(select(SimRun).where(SimRun.id == sim_id)).scalar_one_or_none()
            if run is None:
                return None
            if run.status in _TERMINAL_STATUSES:
                raise SimulationNotCancellable(
                    f"simulation {sim_id} is already {run.status}"
                )
            if owns_run:
                runner.request_cancel()
                values = {"status": "cancelling"}
            else:
                values = {
                    "status": "cancelled",
                    "completed_at": stamp,
                    "error_message": "Cancelled before an active worker was attached.",
                }
            updated = session.execute(
                update(SimRun)
                .where(
                    SimRun.id == sim_id,
                    SimRun.status.in_(("pending", "running", "cancelling")),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if not updated.rowcount:
                session.rollback()
                current = session.execute(select(SimRun).where(SimRun.id == sim_id)).scalar_one()
                if current.status == "cancelling" or (
                    owns_run and current.status == "cancelled"
                ):
                    return get_sim_status(sim_id, db_path)
                raise SimulationNotCancellable(
                    f"simulation {sim_id} is already {current.status}"
                )
            session.commit()
        return get_sim_status(sim_id, db_path)

    @staticmethod
    def _get(sim_id: int) -> SimRunner | None:
        with _LOCK:
            return _RUNNERS.get(sim_id)

    @classmethod
    def recover_orphaned_runs(
        cls,
        db_path: str,
        *,
        recovered_at: datetime | None = None,
    ) -> list[int]:
        """Recover persisted runs that no process-local worker can still own.

        Orphaned ``pending`` and ``running`` rows become ``failed``; rows
        already in ``cancelling`` become ``cancelled`` because the user request
        is known.
        """
        init_db(db_path)
        stamp = (recovered_at or datetime.now(timezone.utc)).isoformat()
        with get_session(db_path) as session:
            runs = session.execute(
                select(SimRun)
                .where(SimRun.status.in_(("pending", "running", "cancelling")))
                .order_by(SimRun.id)
            ).scalars().all()
            recovered_ids = [run.id for run in runs]
            for run in runs:
                was_cancelling = run.status == "cancelling"
                was_pending = run.status == "pending"
                run.status = "cancelled" if was_cancelling else "failed"
                run.completed_at = stamp
                if was_cancelling:
                    nav_row = session.execute(
                        select(SimNavSnapshot.nav)
                        .where(SimNavSnapshot.sim_run_id == run.id)
                        .order_by(SimNavSnapshot.cycle_date.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                    run.final_nav = float(nav_row) if nav_row is not None else None
                    message = (
                        "Cancelled: backend restart recovered stale cancelling state "
                        f"at {stamp}; no active worker remains."
                    )
                elif was_pending:
                    message = (
                        "Interrupted: backend restart recovered stale pending state "
                        f"before any cycle ran at {stamp}; no active worker remains."
                    )
                else:
                    message = (
                        "Interrupted: backend restart recovered stale running state "
                        f"at {stamp}; no active worker remains."
                    )
                run.error_message = message[:4000]
            if recovered_ids:
                session.commit()
        with _LOCK:
            for sim_id in recovered_ids:
                _RUNNERS.pop(sim_id, None)
        return recovered_ids

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run(self) -> None:
        if self.observer is None:
            self.observer = RunObservation(self._id, self._concurrency,
                                           Path(self._db_path).resolve().parent / "logs" / "simulations")
        try:
            self._check_cancel()
            self._set_status("running")
            self._check_cancel()
            self.observer.phase("simulation_started")
            spec = load_spec(self._fund_spec_path)
            spec = spec.model_copy(deep=True, update={"capital": self._capital})
            if (
                self._resume_point is not None
                and fund_spec_fingerprint(spec) != self._resume_point.fund_spec_hash
            ):
                raise ResumeError("fund specification changed since the run started")
            require_earnings = any(m.name == "pead" for s in spec.strategies for m in s.models)
            errors, warnings = validate_cached_data(
                self._db_path, self._tickers, self._benchmark,
                self._start, self._end, require_earnings,
                minimum_history_periods=spec.persona_refresh.minimum_history_periods,
            )
            if errors:
                raise ValueError("; ".join(errors))
            warnings.extend(disable_unavailable_models(spec, self._db_path, self._tickers, self._end))
            enabled_models = [m.name for s in spec.strategies for m in s.models]
            logger.info(
                "sim %d started: tickers=%s range=%s..%s capital=%.2f llm=%s models=%s warnings=%s",
                self._id, self._tickers, self._start, self._end, self._capital,
                self._llm.identity if self._llm is not None else "none",
                enabled_models, warnings,
            )
            with get_session(self._db_path) as session:
                run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
                run.warnings = json.dumps(warnings)
                run.models = json.dumps(enabled_models)
                run.persona_refresh_policy = spec.persona_refresh.model_dump_json()
                session.commit()
            benchmark_closes = _benchmark_closes(
                self._db_path, self._benchmark, self._start, self._end,
            )
            days = list(benchmark_closes)
            self._set_total_days(len(days))
            data_client = MockDataClient(self._db_path)
            if self._resume_point is None:
                carried_book = self._load_carried_book()
                if carried_book is None:
                    broker = SimBroker(cash=self._capital, fee_rate=self._fee_rate)
                    initial_cash = self._capital
                    initial_positions: dict[str, int] = {}
                else:
                    broker = SimBroker(
                        cash=carried_book.cash,
                        positions=carried_book.positions,
                        fee_rate=self._fee_rate,
                    )
                    initial_cash = carried_book.cash
                    initial_positions = carried_book.positions
                first_cycle_index = 1
                self._save_nav_snapshot(
                    get_session(self._db_path), days[0], self._capital,
                    initial_cash, self._capital - initial_cash, self._capital,
                    initial_positions,
                )
                self._set_progress(1)
            else:
                point = self._resume_point
                first_cycle_index = self._resume_start_index(days)
                broker = SimBroker(
                    cash=point.book.cash,
                    positions=point.book.positions,
                    fee_rate=self._fee_rate,
                )
                self._set_progress(first_cycle_index)
            initial_nav = self._capital
            benchmark_base = benchmark_closes[days[0]]
            fund = Fund(spec, llm=self._llm)  # one immutable client for this run
            persona_engine = PersonaSignalEngine(
                spec.persona_refresh,
                self._concurrency,
                self.observer,
                cancel_event=self._cancel_event,
            )
            if self._resume_point is not None:
                restored = persona_engine.restore_state(self._db_path, self._id)
                logger.info(
                    "sim %d resumed from cycle %d (%s): restored %d persona states",
                    self._id, point.book.cycle_number, point.book.valuation_date,
                    restored,
                )
            for i in range(first_cycle_index, len(days)):
                day = days[i]
                self._check_cancel()
                signal_day = days[i - 1]
                self.observer.phase("cycle_started", cycle_number=i,
                                    signal_date=signal_day, execution_date=day)
                opens, closes = self._prices_for_day(day)
                try:
                    corporate_actions = self._apply_corporate_actions(broker, day, opens)
                    persona_engine.begin_cycle(i)
                    self.observer.phase("signals")
                    record = run_cycle(
                        fund, signal_day, broker, data_client,
                        execution_prices=opens, valuation_prices=closes, execution_date=day,
                        universe=self._tickers,
                        persona_engine=persona_engine,
                        sizing_split_ratios={
                            action.ticker: action.value
                            for action in corporate_actions
                            if action.action_type == "split"
                        },
                        cancel_event=self._cancel_event,
                    )
                    record.corporate_actions = corporate_actions
                    self._check_cancel()
                except SimulationCancelled:
                    raise
                except Exception as exc:
                    try:
                        persist_failed_cycle(
                            self._db_path,
                            self._id,
                            i,
                            signal_day,
                            day,
                            self._tickers,
                            exc,
                        )
                    except Exception:
                        logger.exception("could not persist failed cycle audit for sim %s", self._id)
                    raise

                benchmark_nav = (
                    initial_nav * benchmark_closes[day] / benchmark_base
                )

                self.observer.phase("persisting")
                persist_completed_cycle(
                    self._db_path, self._id, i, record, benchmark_nav,
                )
                if record.fills:
                    logger.info(
                        "sim %d trades on %s: count=%d nav=%.2f cash=%.2f",
                        self._id, day, len(record.fills), record.nav, record.cash,
                    )
                broker._last_trades = []
                self._set_progress(i + 1)
                self.observer.phase("cycle_committed")
            self._check_cancel()
            self._finish(days)
            self.observer.phase("completed")
        except SimulationCancelled:
            self._cancelled()
            self.observer.emit("simulation_cancelled", reason="cancelled by user")
            self.observer.phase("cancelled")
        except Exception as exc:
            logger.exception("simulation %s failed", self._id)
            failure = classify_cycle_failure(exc)
            self._fail(failure.message)
            self.observer.emit("simulation_failed", category=failure.category, reason=failure.message)
            self.observer.phase("failed")
        finally:
            self.observer.close()
            with _LOCK:
                if _RUNNERS.get(self._id) is self:
                    _RUNNERS.pop(self._id, None)

    def _prices_for_day(self, day: str) -> tuple[dict[str, float], dict[str, float]]:
        with get_session(self._db_path) as session:
            rows = session.execute(select(PriceCache).where(
                PriceCache.ticker.in_(self._tickers), PriceCache.date == day
            )).scalars().all()
        return ({r.ticker: r.open for r in rows}, {r.ticker: r.close for r in rows})

    def _resume_start_index(self, days: list[str]) -> int:
        """Map the last committed execution date onto the current calendar."""
        point = self._resume_point
        assert point is not None
        if not days:
            raise ResumeError("cached benchmark range is empty")
        if point.opening_date != days[0]:
            raise ResumeError(
                "cached benchmark calendar start changed since the run began"
            )
        try:
            last_index = days.index(point.book.valuation_date)
        except ValueError as exc:
            raise ResumeError(
                "last committed execution date is missing from the cached benchmark calendar"
            ) from exc
        if last_index != point.book.cycle_number:
            raise ResumeError(
                "cached trading calendar shifted before the last committed cycle"
            )
        return last_index + 1

    def _load_carried_book(self) -> CarriedBook | None:
        if self._carried_from_run_id is None:
            return None
        return load_carried_book(
            self._db_path,
            self._carried_from_run_id,
            expected_start=self._start,
            expected_tickers=self._tickers,
            expected_benchmark=self._benchmark,
        )

    def _apply_corporate_actions(self, broker: SimBroker, day: str, opens: dict[str, float]) -> list[CorporateActionRecord]:
        """Apply actions to positions carried from the preceding close."""
        with get_session(self._db_path) as session:
            rows = session.execute(select(PriceCache).where(
                PriceCache.ticker.in_(self._tickers),
                PriceCache.date == day,
                PriceCache.price_mode == "raw",
            )).scalars().all()
        actions: list[CorporateActionRecord] = []
        for row in rows:
            if row.split_ratio and row.split_ratio > 0 and row.split_ratio != 1:
                if row.ticker not in opens:
                    raise ValueError(f"cannot settle {row.ticker} split without execution-day open")
                action = broker.apply_split(row.ticker, row.split_ratio, opens[row.ticker])
                if action:
                    actions.append(CorporateActionRecord.model_validate(action))
            if row.dividend:
                action = broker.apply_dividend(row.ticker, row.dividend)
                if action:
                    actions.append(CorporateActionRecord.model_validate(action))
        return actions

    def _set_status(self, status: str) -> None:
        session = get_session(self._db_path)
        try:
            run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            if status == "running" and run.status == "cancelling":
                return
            run.status = status
            session.commit()
        finally:
            session.close()

    def _set_progress(self, day: int) -> None:
        session = get_session(self._db_path)
        try:
            run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            run.current_day = day
            session.commit()
        finally:
            session.close()

    def _set_total_days(self, total: int) -> None:
        with get_session(self._db_path) as session:
            run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            if run.total_days != total:
                run.total_days = total
                session.commit()

    def _save_nav_snapshot(
        self,
        session: Session,
        cycle_date: str,
        nav: float,
        cash: float,
        equity: float,
        benchmark_nav: float,
        positions: dict[str, int],
    ) -> None:
        try:
            snap = SimNavSnapshot(
                sim_run_id=self._id,
                cycle_date=cycle_date,
                nav=nav,
                cash=cash,
                equity=equity,
                benchmark_nav=benchmark_nav,
                positions_json=json.dumps(positions, sort_keys=True),
            )
            session.add(snap)
            session.commit()
        finally:
            session.close()

    def _finish(self, days: list[str]) -> None:
        final_session = get_session(self._db_path)
        try:
            run2 = final_session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            nav_row = final_session.execute(
                select(SimNavSnapshot.nav)
                .where(SimNavSnapshot.sim_run_id == self._id)
                .order_by(SimNavSnapshot.cycle_date.desc())
                .limit(1)
            ).scalar_one_or_none()
            run2.final_nav = float(nav_row) if nav_row is not None else None
            run2.status = "completed"
            run2.current_day = len(days)
            run2.total_days = len(days)
            run2.completed_at = datetime.now(timezone.utc).isoformat()
            final_session.commit()
        finally:
            final_session.close()

        logger.info("sim %d complete: final nav $%.2f", self._id, run2.final_nav)

    def _fail(self, message: str) -> None:
        with get_session(self._db_path) as session:
            run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            run.status = "failed"
            run.error_message = message[:4000]
            run.completed_at = datetime.now(timezone.utc).isoformat()
            session.commit()

    def _cancelled(self) -> None:
        with get_session(self._db_path) as session:
            run = session.execute(select(SimRun).where(SimRun.id == self._id)).scalar_one()
            if run.status in _TERMINAL_STATUSES:
                return
            nav_row = session.execute(
                select(SimNavSnapshot.nav)
                .where(SimNavSnapshot.sim_run_id == self._id)
                .order_by(SimNavSnapshot.cycle_date.desc())
                .limit(1)
            ).scalar_one_or_none()
            run.status = "cancelled"
            run.final_nav = float(nav_row) if nav_row is not None else None
            run.completed_at = datetime.now(timezone.utc).isoformat()
            run.error_message = "Cancelled by user."
            session.commit()


def get_sim_status(sim_id: int, db_path: str) -> dict | None:
    init_db(db_path)
    session = get_session(db_path)
    try:
        run = session.execute(select(SimRun).where(SimRun.id == sim_id)).scalar_one_or_none()
        if run is None:
            return None
        runner = SimRunner._get(sim_id)
        activity = (
            runner.observer.snapshot()
            if runner is not None
            and runner.observer is not None
            and Path(runner._db_path).resolve() == Path(db_path).resolve()
            else {"available": False}
        )
        return {
            "id": run.id,
            "status": run.status,
            "current_day": run.current_day,
            "activity": activity,
            "execution_config": json.loads(run.execution_config) if run.execution_config else None,
            "total_days": run.total_days,
            "final_nav": run.final_nav,
            "carried_from_run_id": run.carried_from_run_id,
            "provider": run.llm_provider,
            "protocol": run.llm_protocol,
            "model": run.llm_model,
            "llm_connection_id": run.llm_connection_id,
            "llm_connection_name": run.llm_connection_name,
            "llm_base_url": run.llm_base_url,
            "error_message": run.error_message,
            "completed_at": run.completed_at,
            "warnings": json.loads(run.warnings or "[]"),
            "models": json.loads(run.models or "[]"),
            "persona_refresh_policy": _persona_policy_payload(
                run.persona_refresh_policy,
            ),
        }
    finally:
        session.close()


def get_sim_result(sim_id: int, db_path: str) -> dict | None:
    init_db(db_path)
    session = get_session(db_path)
    try:
        run = session.execute(select(SimRun).where(SimRun.id == sim_id)).scalar_one_or_none()
        if run is None:
            return None

        nav_rows = (
            session.execute(
                select(SimNavSnapshot)
                .where(SimNavSnapshot.sim_run_id == sim_id)
                .order_by(SimNavSnapshot.cycle_date.asc())
            )
            .scalars()
            .all()
        )

        trade_rows = (
            session.execute(
                select(SimTradeLog)
                .where(SimTradeLog.sim_run_id == sim_id)
                .order_by(SimTradeLog.cycle_date.asc())
            )
            .scalars()
            .all()
        )

        nav_curve = [
            {
                "date": n.cycle_date,
                "nav": n.nav,
                "cash": n.cash,
                "equity": n.equity,
                "benchmark_nav": n.benchmark_nav,
                "positions": json.loads(n.positions_json or "{}"),
            }
            for n in nav_rows
        ]

        trades = [
            {
                "id": t.id,
                "date": t.cycle_date,
                "ticker": t.ticker,
                "side": t.side,
                "quantity": t.quantity,
                "price": t.price,
                "fee": t.fee,
                "total_amount": t.total_amount,
            }
            for t in trade_rows
        ]

        initial_nav = run.initial_capital
        final_nav = (run.final_nav if run.status == "completed" and run.final_nav is not None
                     else nav_rows[-1].nav if nav_rows else None)
        total_return = (final_nav - initial_nav) / initial_nav if final_nav is not None else None
        benchmark_values = [n.benchmark_nav for n in nav_rows]
        has_benchmark_curve = bool(benchmark_values) and all(
            value is not None for value in benchmark_values
        )
        benchmark_return = (
            float(benchmark_values[-1]) / initial_nav - 1
            if has_benchmark_curve else None
        )
        excess_return = (
            total_return - benchmark_return
            if benchmark_return is not None and total_return is not None else None
        )

        nav_values = [n.nav for n in nav_rows]
        peak = initial_nav
        max_drawdown = 0.0
        for v in nav_values:
            if v > peak:
                peak = v
            dd = (peak - v) / peak if peak > 0 else 0.0
            if dd > max_drawdown:
                max_drawdown = dd

        returns = []
        for i in range(1, len(nav_values)):
            if nav_values[i - 1] > 0:
                returns.append((nav_values[i] - nav_values[i - 1]) / nav_values[i - 1])
        sharpe = 0.0
        if returns:
            mean_ret = sum(returns) / len(returns)
            variance = sum((r - mean_ret) ** 2 for r in returns) / len(returns)
            if variance > 0:
                sharpe = (mean_ret / (variance ** 0.5)) * (252 ** 0.5)

        buy_count = sum(1 for t in trade_rows if t.side == "BUY")
        sell_count = sum(1 for t in trade_rows if t.side == "SELL")
        audit_available = session.scalar(
            select(SimCycleRecord.id)
            .where(SimCycleRecord.sim_run_id == sim_id)
            .limit(1)
        ) is not None

        return {
            "id": run.id,
            "name": run.name,
            "tickers": json.loads(run.tickers),
            "start_date": run.start_date,
            "end_date": run.end_date,
            "initial_capital": run.initial_capital,
            "carried_from_run_id": run.carried_from_run_id,
            "benchmark": run.benchmark,
            "provider": run.llm_provider,
            "protocol": run.llm_protocol,
            "model": run.llm_model,
            "llm_connection_id": run.llm_connection_id,
            "llm_connection_name": run.llm_connection_name,
            "llm_base_url": run.llm_base_url,
            "final_nav": round(final_nav, 2) if final_nav is not None else None,
            "valuation_date": nav_rows[-1].cycle_date if nav_rows else None,
            "execution_config": json.loads(run.execution_config) if run.execution_config else None,
            "total_return_pct": round(total_return * 100, 2) if total_return is not None else None,
            "benchmark_return_pct": (
                round(benchmark_return * 100, 2)
                if benchmark_return is not None else None
            ),
            "excess_return_pct": (
                round(excess_return * 100, 2)
                if excess_return is not None else None
            ),
            "max_drawdown_pct": round(max_drawdown * 100, 2) if nav_rows else None,
            "sharpe_ratio": round(sharpe, 4) if nav_rows else None,
            "nav_curve": nav_curve,
            "trades": trades,
            "trade_count": len(trades),
            "buy_count": buy_count,
            "sell_count": sell_count,
            "total_days": run.total_days,
            "status": run.status,
            "error_message": run.error_message,
            "completed_at": run.completed_at,
            "warnings": json.loads(run.warnings or "[]"),
            "models": json.loads(run.models or "[]"),
            "audit_available": audit_available,
            "persona_refresh_policy": _persona_policy_payload(
                run.persona_refresh_policy,
            ),
        }
    finally:
        session.close()


def _run_summaries(session: Session, rows: list[SimRun]) -> list[dict]:
    """Build the compact history payload for an explicit set of runs.

    Lookups outside the 50-newest history window reuse this helper so parent
    and child links stay small and bounded.
    """
    run_ids = [r.id for r in rows]
    valuation_dates = {
        sim_run_id: cycle_date
        for sim_run_id, cycle_date in session.execute(
            select(
                SimNavSnapshot.sim_run_id,
                func.max(SimNavSnapshot.cycle_date),
            )
            .where(SimNavSnapshot.sim_run_id.in_(run_ids))
            .group_by(SimNavSnapshot.sim_run_id)
        ).all()
    } if run_ids else {}
    latest_cycle_payload = {
        sim_run_id: payload
        for sim_run_id, payload in session.execute(
            select(SimCycleRecord.sim_run_id, SimCycleRecord.payload)
            .where(
                SimCycleRecord.sim_run_id.in_(run_ids),
                SimCycleRecord.status == "completed",
            )
            .order_by(SimCycleRecord.sim_run_id, SimCycleRecord.cycle_number)
        ).all()
    } if run_ids else {}
    return [
        {
            "id": r.id,
            "name": r.name,
            "tickers": json.loads(r.tickers),
            "start_date": r.start_date,
            "end_date": r.end_date,
            "valuation_date": valuation_dates.get(r.id),
            "carryable": (
                r.status == "completed"
                and r.final_nav is not None
                and valuation_dates.get(r.id) is not None
                and latest_cycle_payload.get(r.id) is not None
            ),
            "resumable": (
                r.status == "failed"
                and r.fee_rate is not None
                and r.fund_spec_hash is not None
                and latest_cycle_payload.get(r.id) is not None
            ),
            "initial_capital": r.initial_capital,
            "carried_from_run_id": r.carried_from_run_id,
            "benchmark": r.benchmark,
            "provider": r.llm_provider,
            "protocol": r.llm_protocol,
            "model": r.llm_model,
            "llm_connection_id": r.llm_connection_id,
            "llm_connection_name": r.llm_connection_name,
            "llm_base_url": r.llm_base_url,
            "status": r.status,
            "current_day": r.current_day,
            "total_days": r.total_days,
            "final_nav": r.final_nav,
            "created_at": r.created_at,
            "completed_at": r.completed_at,
            "error_message": r.error_message,
            "warnings": json.loads(r.warnings or "[]"),
            "models": json.loads(r.models or "[]"),
            "persona_refresh_policy": _persona_policy_payload(
                r.persona_refresh_policy,
            ),
        }
        for r in rows
    ]


def list_sim_runs(db_path: str) -> list[dict]:
    init_db(db_path)
    session = get_session(db_path)
    try:
        rows = session.execute(
            select(SimRun).order_by(SimRun.created_at.desc()).limit(50)
        ).scalars().all()
        return _run_summaries(session, rows)
    finally:
        session.close()


def find_sim_by_idempotency_key(db_path: str, idempotency_key: str) -> int | None:
    """Return the run id already associated with a submission key."""
    init_db(db_path)
    session = get_session(db_path)
    try:
        return session.scalar(
            select(SimRun.id)
            .where(SimRun.idempotency_key == idempotency_key)
            .limit(1)
        )
    finally:
        session.close()


def get_sim_lineage(
    db_path: str, sim_id: int, *, max_children: int = 50,
) -> dict | None:
    """Resolve one run's parent and children without the history window.

    The parent is fetched by id, so a child whose parent fell out of the
    50-newest list still gets a link target. Children are capped and the
    response reports truncation instead of growing with the run history.
    """
    init_db(db_path)
    session = get_session(db_path)
    try:
        run = session.get(SimRun, sim_id)
        if run is None:
            return None
        parent_rows: list[SimRun] = []
        if run.carried_from_run_id is not None:
            parent = session.get(SimRun, run.carried_from_run_id)
            if parent is not None:
                parent_rows.append(parent)
        child_rows = session.execute(
            select(SimRun)
            .where(SimRun.carried_from_run_id == sim_id)
            .order_by(SimRun.created_at.desc(), SimRun.id.desc())
            .limit(max_children + 1)
        ).scalars().all()
        truncated = len(child_rows) > max_children
        child_rows = child_rows[:max_children]
        summaries = {
            item["id"]: item
            for item in _run_summaries(session, parent_rows + child_rows)
        }
        return {
            "run_id": sim_id,
            "parent": summaries.get(run.carried_from_run_id),
            "children": [summaries[row.id] for row in child_rows],
            "children_truncated": truncated,
            "max_children": max_children,
        }
    finally:
        session.close()
