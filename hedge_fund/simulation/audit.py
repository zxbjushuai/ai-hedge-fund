"""Atomic cycle audit persistence and read models for simulations."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from hedge_fund.failures import classify_cycle_failure
from hedge_fund.persistence.database import get_session, init_db
from hedge_fund.persistence.models import (
    SimCycleRecord,
    SimCycleTickerIndex,
    SimNavSnapshot,
    SimPersonaState,
    SimCorporateAction,
    SimRun,
    SimTradeLog,
)
from hedge_fund.pipeline.models import CycleRecord


def persist_completed_cycle(
    db_path: str,
    sim_run_id: int,
    cycle_number: int,
    record: CycleRecord,
    benchmark_nav: float,
) -> int:
    """Commit audit, ticker indexes, NAV, and fills as one unit."""
    session = get_session(db_path)
    try:
        row = session.execute(select(SimCycleRecord).where(
            SimCycleRecord.sim_run_id == sim_run_id,
            SimCycleRecord.cycle_number == cycle_number,
        )).scalar_one_or_none()
        if row is not None and row.status == "completed":
            raise ValueError(
                f"cycle {cycle_number} is already committed for run {sim_run_id}"
            )
        if row is None:
            row = SimCycleRecord(
                sim_run_id=sim_run_id,
                cycle_number=cycle_number,
            )
            session.add(row)
        row.signal_date = record.as_of
        row.execution_date = record.execution_date or record.as_of
        row.status = "completed"
        row.universe = json.dumps(record.universe)
        row.payload = record.model_dump_json()
        row.error_category = None
        row.error_message = None
        row.cash = record.cash
        row.nav = record.nav
        session.flush()
        _upsert_cycle_ticker_index(session, row, _ticker_summaries(record))
        cycle_date = record.execution_date or record.as_of
        existing_nav = session.execute(select(SimNavSnapshot.id).where(
            SimNavSnapshot.sim_run_id == sim_run_id,
            SimNavSnapshot.cycle_date == cycle_date,
        ).limit(1)).scalar_one_or_none()
        if existing_nav is not None:
            raise ValueError(
                f"NAV snapshot {cycle_date} is already committed for run {sim_run_id}"
            )
        existing_trade = session.execute(select(SimTradeLog.id).where(
            SimTradeLog.sim_run_id == sim_run_id,
            SimTradeLog.cycle_date == cycle_date,
        ).limit(1)).scalar_one_or_none()
        if existing_trade is not None:
            raise ValueError(
                f"trades for {cycle_date} are already committed for run {sim_run_id}"
            )
        session.add(SimNavSnapshot(
            sim_run_id=sim_run_id,
            cycle_date=cycle_date,
            nav=record.nav,
            cash=record.cash,
            equity=record.nav - record.cash,
            benchmark_nav=benchmark_nav,
            positions_json=json.dumps(record.positions, sort_keys=True),
        ))
        for fill in record.fills:
            session.add(SimTradeLog(
                sim_run_id=sim_run_id,
                ticker=fill.ticker,
                side=fill.side.upper(),
                quantity=fill.quantity,
                price=fill.price,
                fee=fill.fee,
                total_amount=(
                    fill.total_amount
                    if fill.total_amount is not None
                    else fill.quantity * fill.price
                ),
                cycle_date=cycle_date,
            ))
        for action in record.corporate_actions:
            session.add(SimCorporateAction(
                sim_run_id=sim_run_id,
                cycle_number=cycle_number,
                action_date=record.execution_date or record.as_of,
                ticker=action.ticker,
                action_type=action.action_type,
                value=action.value,
                shares_before=action.shares_before,
                shares_after=action.shares_after,
                cash_amount=action.cash_amount,
            ))
        _upsert_persona_states(session, sim_run_id, record)
        session.commit()
        return row.id
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def persist_failed_cycle(
    db_path: str,
    sim_run_id: int,
    cycle_number: int,
    signal_date: str,
    execution_date: str,
    universe: list[str],
    exc: Exception,
) -> int:
    failure = classify_cycle_failure(exc)
    with get_session(db_path) as session:
        row = session.execute(select(SimCycleRecord).where(
            SimCycleRecord.sim_run_id == sim_run_id,
            SimCycleRecord.cycle_number == cycle_number,
        )).scalar_one_or_none()
        if row is not None and row.status == "completed":
            raise ValueError(
                f"cycle {cycle_number} is already committed for run {sim_run_id}"
            )
        if row is None:
            row = SimCycleRecord(
                sim_run_id=sim_run_id,
                cycle_number=cycle_number,
            )
            session.add(row)
        row.signal_date = signal_date
        row.execution_date = execution_date
        row.status = "failed"
        row.universe = json.dumps(universe)
        row.payload = None
        row.cash = None
        row.nav = None
        row.error_category = failure.category
        row.error_message = failure.message
        session.flush()
        existing_tickers = set(session.execute(
            select(SimCycleTickerIndex.ticker).where(
                SimCycleTickerIndex.sim_cycle_record_id == row.id,
            )
        ).scalars().all())
        for ticker in sorted(set(universe)):
            if ticker in existing_tickers:
                continue
            session.add(SimCycleTickerIndex(
                sim_cycle_record_id=row.id,
                sim_run_id=sim_run_id,
                ticker=ticker,
            ))
        session.commit()
        return row.id


def _upsert_cycle_ticker_index(
    session: Session, row: SimCycleRecord, summaries: list[dict],
) -> None:
    """Reconcile compact indexes when a failed cycle attempt is retried."""
    existing = {
        item.ticker: item
        for item in session.execute(
            select(SimCycleTickerIndex).where(
                SimCycleTickerIndex.sim_cycle_record_id == row.id,
            )
        ).scalars().all()
    }
    wanted = {summary["ticker"]: summary for summary in summaries}
    for ticker, item in existing.items():
        if ticker in wanted:
            continue
        item.produced_count = 0
        item.neutral_count = 0
        item.abstained_count = 0
        item.failed_count = 0
        item.refresh_failed_count = 0
        item.target_weight = None
        item.final_weight = None
        item.order_count = 0
        item.fill_count = 0
    for ticker, summary in wanted.items():
        item = existing.get(ticker)
        if item is None:
            session.add(SimCycleTickerIndex(
                sim_cycle_record_id=row.id,
                sim_run_id=row.sim_run_id,
                **summary,
            ))
            continue
        for key, value in summary.items():
            setattr(item, key, value)


def list_cycle_audits(
    sim_run_id: int,
    db_path: str,
    *,
    date: str | None = None,
    signal_date: str | None = None,
    execution_date: str | None = None,
    ticker: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict | None:
    init_db(db_path)
    with get_session(db_path) as session:
        if session.get(SimRun, sim_run_id) is None:
            return None
        query = select(SimCycleRecord).where(SimCycleRecord.sim_run_id == sim_run_id)
        if date:
            query = query.where(or_(
                SimCycleRecord.signal_date == date,
                SimCycleRecord.execution_date == date,
            ))
        if signal_date:
            query = query.where(SimCycleRecord.signal_date == signal_date)
        if execution_date:
            query = query.where(SimCycleRecord.execution_date == execution_date)
        if ticker:
            query = query.join(
                SimCycleTickerIndex,
                SimCycleTickerIndex.sim_cycle_record_id == SimCycleRecord.id,
            ).where(SimCycleTickerIndex.ticker == ticker.strip().upper())
        rows = session.execute(
            query.order_by(SimCycleRecord.cycle_number).offset(offset).limit(limit)
        ).scalars().all()
        items = [_summary(session, row) for row in rows]
        return {
            "sim_run_id": sim_run_id,
            "audit_available": bool(session.scalar(
                select(SimCycleRecord.id)
                .where(SimCycleRecord.sim_run_id == sim_run_id)
                .limit(1)
            )),
            "items": items,
            "limit": limit,
            "offset": offset,
        }


def get_cycle_audit(sim_run_id: int, cycle_id: int, db_path: str) -> dict | None:
    init_db(db_path)
    with get_session(db_path) as session:
        row = session.execute(select(SimCycleRecord).where(
            SimCycleRecord.id == cycle_id,
            SimCycleRecord.sim_run_id == sim_run_id,
        )).scalar_one_or_none()
        if row is None:
            return None
        result = _summary(session, row)
        result["record"] = json.loads(row.payload) if row.payload else None
        return result


def _ticker_summaries(record: CycleRecord) -> list[dict]:
    tickers = set(record.universe) | set(record.positions)
    tickers |= set(record.target_weights) | set(record.final_weights)
    tickers |= {item.ticker for item in record.orders}
    tickers |= {item.ticker for item in record.fills}
    tickers |= {item.ticker for item in record.skipped}
    signals = [signal for strategy in record.strategies for signal in strategy.signals]
    tickers |= {signal.ticker for signal in signals}

    result = []
    for ticker in sorted(tickers):
        ticker_signals = [signal for signal in signals if signal.ticker == ticker]
        statuses = [_effective_status(signal) for signal in ticker_signals]
        produced = [
            signal for signal, status in zip(ticker_signals, statuses)
            if status == "produced"
        ]
        result.append({
            "ticker": ticker,
            "produced_count": len(produced),
            "neutral_count": sum(signal.value == 0 for signal in produced),
            "abstained_count": statuses.count("abstained"),
            "failed_count": statuses.count("failed"),
            "refresh_failed_count": sum(
                event.ticker == ticker and event.attempt_status == "failed"
                for event in record.persona_events
            ),
            "target_weight": record.target_weights.get(ticker),
            "final_weight": record.final_weights.get(ticker),
            "order_count": sum(item.ticker == ticker for item in record.orders),
            "fill_count": sum(item.ticker == ticker for item in record.fills),
        })
    return result


def _effective_status(signal) -> str:
    """Honor pre-Workstream-3 metadata while new producers adopt typed status."""
    if signal.status != "produced":
        return signal.status
    if signal.metadata.get("failed") is True:
        return "failed"
    if signal.metadata.get("abstained") is True:
        return "abstained"
    return "produced"


def _summary(session: Session, row: SimCycleRecord) -> dict:
    tickers = session.execute(
        select(SimCycleTickerIndex)
        .where(SimCycleTickerIndex.sim_cycle_record_id == row.id)
        .order_by(SimCycleTickerIndex.ticker)
    ).scalars().all()
    return {
        "id": row.id,
        "sim_run_id": row.sim_run_id,
        "cycle_number": row.cycle_number,
        "signal_date": row.signal_date,
        "execution_date": row.execution_date,
        "status": row.status,
        "universe": json.loads(row.universe or "[]"),
        "error_category": row.error_category,
        "error_message": row.error_message,
        "cash": row.cash,
        "nav": row.nav,
        "tickers": [
            {
                "ticker": item.ticker,
                "produced_count": item.produced_count,
                "neutral_count": item.neutral_count,
                "abstained_count": item.abstained_count,
                "failed_count": item.failed_count,
                "refresh_failed_count": item.refresh_failed_count,
                "target_weight": item.target_weight,
                "final_weight": item.final_weight,
                "order_count": item.order_count,
                "fill_count": item.fill_count,
            }
            for item in tickers
        ],
    }


def _upsert_persona_states(
    session: Session, sim_run_id: int, record: CycleRecord,
) -> None:
    """Apply state transitions inside the completed-cycle transaction."""
    for event in record.persona_events:
        row = session.execute(select(SimPersonaState).where(
            SimPersonaState.sim_run_id == sim_run_id,
            SimPersonaState.ticker == event.ticker,
            SimPersonaState.persona == event.persona,
            SimPersonaState.model_identity == event.model_identity,
            SimPersonaState.prompt_identity == event.prompt_identity,
        )).scalar_one_or_none()
        if row is None:
            row = SimPersonaState(
                sim_run_id=sim_run_id,
                ticker=event.ticker,
                persona=event.persona,
                model_identity=event.model_identity,
                prompt_identity=event.prompt_identity,
            )
            session.add(row)
        if event.provenance == "refreshed" and event.effective_signal is not None:
            row.signal_payload = event.effective_signal.model_dump_json()
            row.source_signal_date = event.source_signal_date
            row.snapshot_hash = event.snapshot_hash
            row.prompt_key = event.prompt_key
            row.valuation_anchor = event.valuation_anchor
            row.latest_filing_date = event.latest_filing_date
            row.latest_earnings_date = event.latest_earnings_date
        if event.initial_refresh_reason is not None:
            row.initial_refresh_reason = event.initial_refresh_reason
        row.pending_event_fingerprint = (
            event.event_fingerprint if event.failure_count > 0 else None
        )
        row.failure_count = event.failure_count
        row.next_retry_cycle = event.next_retry_cycle
        row.last_failure_category = (
            str(event.failure.get("category")) if event.failure else None
        )
        row.last_failure_message = (
            str(event.failure.get("message"))[:500] if event.failure else None
        )
        row.updated_at = datetime.now(timezone.utc).isoformat()
