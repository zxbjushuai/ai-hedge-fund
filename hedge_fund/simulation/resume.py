"""Validate and describe restart-safe continuation of an interrupted run."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

from sqlalchemy import select

from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import SimCycleRecord, SimNavSnapshot, SimRun
from hedge_fund.simulation.carried import CarriedBook


class ResumeError(ValueError):
    """A run cannot be resumed without breaking ledger continuity."""


class SimulationNotResumable(ResumeError):
    """The persisted run status or audit does not permit a resume."""


@dataclass(frozen=True)
class ResumePoint:
    """Immutable inputs captured from a failed run's last committed cycle."""

    run_id: int
    tickers: tuple[str, ...]
    benchmark: str
    start_date: str
    end_date: str
    initial_capital: float
    fee_rate: float
    fund_spec_hash: str
    carried_from_run_id: int | None
    llm_provider: str | None
    llm_protocol: str | None
    llm_model: str | None
    llm_connection_id: int | None
    llm_concurrency: int
    opening_date: str
    book: CarriedBook

    @property
    def next_cycle_number(self) -> int:
        return self.book.cycle_number + 1


def load_resume_point(db_path: str, sim_run_id: int) -> ResumePoint:
    """Return the exact committed book and identity for a failed run.

    The run must have at least one completed cycle. Its completed cycles must be
    contiguous from 1, and the latest completed cycle must agree with its audit
    row and NAV snapshot. This deliberately reads only committed rows; neither
    ``current_day`` nor an uncommitted in-memory broker is trusted.
    """
    init_db(db_path)
    with get_session(db_path) as session:
        run = session.get(SimRun, sim_run_id)
        if run is None:
            raise LookupError(f"simulation {sim_run_id} does not exist")
        if run.status != "failed":
            raise SimulationNotResumable(
                f"simulation {sim_run_id} is {run.status}, not failed"
            )
        try:
            tickers = tuple(json.loads(run.tickers))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ResumeError("run ticker metadata is invalid") from exc
        if not tickers:
            raise ResumeError("run has no persisted universe")
        benchmark = (run.benchmark or "").strip().upper()
        if not benchmark:
            raise ResumeError("run has no persisted benchmark")

        completed = session.execute(
            select(SimCycleRecord)
            .where(
                SimCycleRecord.sim_run_id == sim_run_id,
                SimCycleRecord.status == "completed",
            )
            .order_by(SimCycleRecord.cycle_number)
        ).scalars().all()
        if not completed:
            raise SimulationNotResumable(
                f"simulation {sim_run_id} has no committed cycle to resume from"
            )
        numbers = [row.cycle_number for row in completed]
        if numbers != list(range(1, len(numbers) + 1)):
            raise ResumeError("completed cycles are not contiguous from 1")

        cycle = completed[-1]
        if cycle.payload is None:
            raise ResumeError("last committed cycle has no serialized book")
        try:
            payload = json.loads(cycle.payload)
            positions = {
                str(ticker).upper(): int(shares)
                for ticker, shares in payload.get("positions", {}).items()
                if int(shares) != 0
            }
            cash = float(payload["cash"])
            nav = float(payload["nav"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ResumeError("last committed cycle book is invalid") from exc

        nav_row = session.execute(
            select(SimNavSnapshot)
            .where(SimNavSnapshot.sim_run_id == sim_run_id)
            .order_by(SimNavSnapshot.cycle_date.desc())
            .limit(1)
        ).scalar_one_or_none()
        if nav_row is None:
            raise ResumeError("run has no NAV history")
        if nav_row.cycle_date != cycle.execution_date:
            raise ResumeError(
                "latest NAV date does not match the last committed cycle"
            )
        if cycle.cash is None or cycle.nav is None:
            raise ResumeError("last committed cycle has no cash or NAV summary")
        if not math.isclose(float(cycle.cash), cash, abs_tol=0.01):
            raise ResumeError("last committed cycle payload cash is inconsistent")
        if not math.isclose(float(cycle.nav), nav, abs_tol=0.01):
            raise ResumeError("last committed cycle payload NAV is inconsistent")
        if not math.isclose(float(nav_row.cash), cash, abs_tol=0.01):
            raise ResumeError("last committed cycle cash is inconsistent with NAV")
        if not math.isclose(float(nav_row.nav), nav, abs_tol=0.01):
            raise ResumeError("last committed cycle NAV is inconsistent")

        opening = session.execute(
            select(SimNavSnapshot)
            .where(SimNavSnapshot.sim_run_id == sim_run_id)
            .order_by(SimNavSnapshot.cycle_date)
            .limit(1)
        ).scalar_one_or_none()
        if opening is None:
            raise ResumeError("run has no opening NAV snapshot")
        if opening.cycle_date >= cycle.execution_date:
            raise ResumeError("opening NAV snapshot is not before the last cycle")
        if not math.isclose(float(opening.nav), float(run.initial_capital), abs_tol=0.01):
            raise ResumeError("opening NAV does not match the original capital")

        if run.fee_rate is None:
            raise ResumeError(
                "run predates persisted fee rates and cannot be resumed safely"
            )
        if not run.fund_spec_hash:
            raise ResumeError(
                "run has no persisted fund-spec fingerprint and cannot be resumed safely"
            )

        try:
            execution_config = json.loads(run.execution_config or "{}")
        except (TypeError, ValueError) as exc:
            raise ResumeError("persisted execution config is invalid") from exc
        concurrency = execution_config.get("llm_concurrency", 1)
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ResumeError("persisted LLM concurrency is invalid")

        return ResumePoint(
            run_id=sim_run_id,
            tickers=tickers,
            benchmark=benchmark,
            start_date=run.start_date,
            end_date=run.end_date,
            initial_capital=float(run.initial_capital),
            fee_rate=float(run.fee_rate),
            fund_spec_hash=run.fund_spec_hash,
            carried_from_run_id=run.carried_from_run_id,
            llm_provider=run.llm_provider,
            llm_protocol=run.llm_protocol,
            llm_model=run.llm_model,
            llm_connection_id=run.llm_connection_id,
            llm_concurrency=concurrency,
            opening_date=opening.cycle_date,
            book=CarriedBook(
                run_id=sim_run_id,
                valuation_date=cycle.execution_date,
                cycle_number=cycle.cycle_number,
                nav=nav,
                cash=cash,
                positions=positions,
                tickers=tickers,
                benchmark=benchmark,
            ),
        )
