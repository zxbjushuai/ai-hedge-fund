"""On-demand data, simulation, backtest and analysis operations.

The autonomous agent uses this instead of a pre-scheduled simulation pipeline.
All commands talk to the locally running research_app backend.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from dotenv import load_dotenv

from hedge_fund.simulation.limits import SIMULATION_TICKER_LIMIT

try:
    from scripts import aihf_retention as retention
except ImportError:  # direct `python scripts/aihf_ops.py` execution
    import aihf_retention as retention

REPO = Path(__file__).resolve().parents[1]
load_dotenv(REPO / ".env", override=False)


def resolve_fund_db_path() -> Path:
    raw = Path(os.environ.get("FUND_DB_PATH") or "fund.db").expanduser()
    return (raw if raw.is_absolute() else REPO / raw).resolve()


API = os.environ.get("AIHF_API", "http://127.0.0.1:8000")
UNIVERSE = Path(os.environ.get("AIHF_UNIVERSE_FILE", str(REPO / "docs" / "agent" / "universe.txt")))
OUT_DIR = REPO / "logs" / "ops"
LOG_DIR = REPO / "logs"
FUND_DB_PATH = resolve_fund_db_path()
BENCHMARK = os.environ.get("AIHF_BENCHMARK", "SPY")
DEFAULT_CONNECTION = os.environ.get("AIHF_CONNECTION_NAME", "sub2api opencode go")
DEFAULT_MODEL = os.environ.get("AIHF_MODEL", "deepseek-v4.1-flash")
FALLBACK_CONNECTION_ID = int(os.environ.get("AIHF_CONNECTION_ID", "1"))
CACHE_TIMEOUT = 60 * 60
SIM_TIMEOUT = 6 * 60 * 60
MATRIX_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
MATRIX_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9.\-]{1,10}$")
MATRIX_TOP_LEVEL_KEYS = {"name", "defaults", "runs"}
MATRIX_DEFAULT_KEYS = {"connection", "model", "capital", "concurrency", "benchmark"}
MATRIX_RUN_KEYS = {"name", "tickers", "start", "end"} | MATRIX_DEFAULT_KEYS
PAPER_SESSION_STATUS_SCHEMA_VERSION = 1


class SimulationMonitoringError(RuntimeError):
    """A started simulation could not be monitored to a reliable terminal state."""

    def __init__(self, sim_id: int, message: str):
        super().__init__(message)
        self.sim_id = sim_id


class SimulationSubmissionError(RuntimeError):
    """The backend may have accepted a simulation whose run ID is unknown."""


class PaperSessionBusy(RuntimeError):
    """Another paper-session workflow holds the process lock."""


class ApiError(RuntimeError):
    """The backend returned an HTTP error response."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def api(method: str, path: str, payload: dict | None = None) -> dict:
    response = requests.request(method, API + path, json=payload, timeout=60)
    if response.status_code >= 400:
        raise ApiError(
            f"{method} {path} -> {response.status_code}: {response.text[:1000]}",
            response.status_code,
        )
    return response.json()


def load_tickers(raw: str | None) -> list[str]:
    if raw:
        tickers = [item.strip().upper() for item in raw.split(",") if item.strip()]
    else:
        tickers = [line.strip().upper() for line in UNIVERSE.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    unique = list(dict.fromkeys(tickers))
    if not unique:
        raise SystemExit("no tickers")
    if len(unique) > SIMULATION_TICKER_LIMIT:
        raise SystemExit(
            f"{len(unique)} tickers requested; the limit is "
            f"{SIMULATION_TICKER_LIMIT}. Narrow the selection instead of "
            "silently dropping tickers."
        )
    return unique


def _matrix_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _matrix_name(value: object, label: str) -> str:
    name = _matrix_string(value, label)
    if not MATRIX_NAME_PATTERN.fullmatch(name):
        raise ValueError(f"{label} must be filename-safe: 1-40 letters, digits, dots, underscores, or hyphens")
    return name


def _matrix_tickers(value: object, run_name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"run {run_name!r}: tickers must be a non-empty list")
    if len(value) > SIMULATION_TICKER_LIMIT:
        raise ValueError(
            f"run {run_name!r}: more than {SIMULATION_TICKER_LIMIT} tickers are not supported"
        )
    tickers: list[str] = []
    for raw in value:
        ticker = _matrix_string(raw, f"run {run_name!r} ticker").upper()
        if not MATRIX_SYMBOL_PATTERN.fullmatch(ticker):
            raise ValueError(f"run {run_name!r}: invalid ticker {ticker!r}")
        tickers.append(ticker)
    return list(dict.fromkeys(tickers))


def _matrix_benchmark(value: object, label: str) -> str:
    benchmark = _matrix_string(value, label).upper()
    if not MATRIX_SYMBOL_PATTERN.fullmatch(benchmark):
        raise ValueError(f"{label}: invalid benchmark {benchmark!r}")
    return benchmark


def _matrix_date(value: object, label: str) -> date:
    raw = _matrix_string(value, label)
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date (YYYY-MM-DD): {raw!r}") from exc


def _matrix_capital(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{label} must be a positive number")
    return float(value)


def _matrix_concurrency(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8:
        raise ValueError(f"{label} must be an integer from 1 to 8")
    return value


def load_matrix_spec(path: str | Path) -> dict:
    """Load one fully validated, reproducible backtest matrix."""
    spec_path = Path(path)
    try:
        raw = spec_path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read matrix spec {spec_path}: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid matrix JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("matrix spec must be a JSON object")
    unknown = set(payload) - MATRIX_TOP_LEVEL_KEYS
    if unknown:
        raise ValueError(f"unknown matrix key(s): {', '.join(sorted(unknown))}")

    matrix_name = _matrix_name(payload.get("name"), "matrix name")
    defaults = payload.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("defaults must be a JSON object")
    unknown = set(defaults) - MATRIX_DEFAULT_KEYS
    if unknown:
        raise ValueError(f"unknown default key(s): {', '.join(sorted(unknown))}")

    shared = {
        "connection": _matrix_string(defaults.get("connection", DEFAULT_CONNECTION), "defaults.connection"),
        "model": _matrix_string(defaults.get("model", DEFAULT_MODEL), "defaults.model"),
        "capital": _matrix_capital(defaults.get("capital", 100000), "defaults.capital"),
        "concurrency": _matrix_concurrency(defaults.get("concurrency", 4), "defaults.concurrency"),
        "benchmark": _matrix_benchmark(defaults.get("benchmark", BENCHMARK), "defaults.benchmark"),
    }

    raw_runs = payload.get("runs")
    if not isinstance(raw_runs, list) or not raw_runs:
        raise ValueError("runs must be a non-empty list")
    runs: list[dict] = []
    seen_names: set[str] = set()
    for index, raw_run in enumerate(raw_runs, start=1):
        if not isinstance(raw_run, dict):
            raise ValueError(f"run #{index} must be a JSON object")
        unknown = set(raw_run) - MATRIX_RUN_KEYS
        if unknown:
            raise ValueError(f"run #{index}: unknown run key(s): {', '.join(sorted(unknown))}")
        run_name = _matrix_name(raw_run.get("name"), f"run #{index} name")
        if run_name in seen_names:
            raise ValueError(f"duplicate run name: {run_name!r}")
        seen_names.add(run_name)

        start = _matrix_date(raw_run.get("start"), f"run {run_name!r} start")
        end = _matrix_date(raw_run.get("end"), f"run {run_name!r} end")
        if start > end:
            raise ValueError(f"run {run_name!r}: start must be on or before end")
        if (end - start).days > 3650:
            raise ValueError(f"run {run_name!r}: date range cannot exceed 10 years")
        runs.append(
            {
                "name": run_name,
                "tickers": _matrix_tickers(raw_run.get("tickers"), run_name),
                "start": start,
                "end": end,
                "connection": _matrix_string(raw_run.get("connection", shared["connection"]), f"run {run_name!r} connection"),
                "model": _matrix_string(raw_run.get("model", shared["model"]), f"run {run_name!r} model"),
                "capital": _matrix_capital(raw_run.get("capital", shared["capital"]), f"run {run_name!r} capital"),
                "concurrency": _matrix_concurrency(raw_run.get("concurrency", shared["concurrency"]), f"run {run_name!r} concurrency"),
                "benchmark": _matrix_benchmark(raw_run.get("benchmark", shared["benchmark"]), f"run {run_name!r} benchmark"),
            }
        )
    return {
        "name": matrix_name,
        "spec_path": str(spec_path.resolve()),
        "spec_sha256": hashlib.sha256(raw).hexdigest(),
        "runs": runs,
    }


def resolve_connection(name: str) -> int:
    providers = api("GET", "/dashboard/llm/providers").get("providers", [])
    for provider in providers:
        if provider.get("name") == name:
            return int(provider["id"])
    print(
        f"warning: connection {name!r} not found; falling back to id {FALLBACK_CONNECTION_ID}",
        file=sys.stderr,
    )
    return FALLBACK_CONNECTION_ID


def wait_cache(job_id: str) -> dict:
    deadline = time.time() + CACHE_TIMEOUT
    while time.time() < deadline:
        job = api("GET", f"/dashboard/cache/jobs/{job_id}")
        status = job.get("status")
        progress = job.get("progress", {})
        print(
            f"cache {job_id}: {status} " f"{progress.get('completed', 0)}/{progress.get('total', 0)} " f"failed={progress.get('failed', 0)}",
            flush=True,
        )
        if status in {"completed", "partial", "failed", "cancelled"}:
            return job
        time.sleep(15)
    raise TimeoutError("cache job timed out")


def wait_sim(sim_id: int) -> dict:
    deadline = time.time() + SIM_TIMEOUT
    while time.time() < deadline:
        status = api("GET", f"/dashboard/sim/status/{sim_id}")
        print(
            f"sim {sim_id}: {status.get('status')} " f"day {status.get('current_day')}/{status.get('total_days')}",
            flush=True,
        )
        if status.get("status") in {"completed", "failed", "cancelled"}:
            return status
        time.sleep(20)
    raise TimeoutError("simulation timed out")


def run_simulation(
    tickers: list[str],
    start: date,
    end: date,
    name: str,
    connection: str,
    model: str,
    capital: float,
    concurrency: int,
    benchmark: str | None = None,
    carried_from_run_id: int | None = None,
    idempotency_key: str | None = None,
    connection_id: int | None = None,
) -> dict:
    if idempotency_key is not None:
        existing = lookup_idempotent_run(idempotency_key)
        if existing is not None:
            return replay_simulation(existing, name, idempotency_key)
    resolved_connection_id = connection_id if connection_id is not None else resolve_connection(connection)
    payload = {
        "tickers": tickers,
        "benchmark": benchmark or BENCHMARK,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "initial_capital": capital,
        "name": name,
        "llm_connection_id": resolved_connection_id,
        "model": model,
        "llm_concurrency": concurrency,
        "confirm_cost": True,
    }
    if carried_from_run_id is not None:
        payload["carried_from_run_id"] = carried_from_run_id
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    preflight = api("POST", "/dashboard/sim/preflight", payload)
    print("preflight:", json.dumps(preflight, ensure_ascii=False)[:1200], flush=True)
    try:
        run = api("POST", "/dashboard/sim/run", payload)
    except Exception as exc:
        raise SimulationSubmissionError(f"simulation submission outcome unknown: {exc}") from exc
    sim_id = run.get("sim_id")
    if isinstance(sim_id, bool) or not isinstance(sim_id, int) or sim_id <= 0:
        raise SimulationSubmissionError(f"simulation submission returned no usable run id: {run}")
    return _monitor_simulation(sim_id, name, payload, preflight)


def _monitor_simulation(
    sim_id: int,
    name: str,
    payload: dict,
    preflight: dict,
) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        status = wait_sim(sim_id)
    except Exception as exc:
        raise SimulationMonitoringError(sim_id, f"lost monitoring of sim {sim_id}: {exc}") from exc
    try:
        result = api("GET", f"/dashboard/sim/result/{sim_id}")
    except Exception as exc:
        raise SimulationMonitoringError(sim_id, f"sim {sim_id} result unavailable: {exc}") from exc
    record = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "sim_id": sim_id,
        "payload": payload,
        "preflight": preflight,
        "status": status,
        "result": result,
    }
    out = OUT_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{name}.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print("saved", out, flush=True)
    if status.get("status") == "completed":
        print(f"sim {sim_id} completed: final_nav={result.get('final_nav')} " f"total={result.get('total_return_pct')}% " f"excess={result.get('excess_return_pct')}% " f"maxdd={result.get('max_drawdown_pct')}%")
    else:
        print(
            f"sim {sim_id} {status.get('status')}: {status.get('error_message')}",
            file=sys.stderr,
        )
    return record


def lookup_idempotent_run(idempotency_key: str) -> int | None:
    replay = api(
        "GET",
        f"/dashboard/sim/idempotency?key={quote(idempotency_key, safe='')}",
    )
    existing = replay.get("sim_id")
    if isinstance(existing, int) and not isinstance(existing, bool) and existing > 0:
        return existing
    return None


def replay_simulation(sim_id: int, name: str, idempotency_key: str) -> dict:
    print(f"idempotent replay: sim {sim_id}", flush=True)
    return _monitor_simulation(
        sim_id,
        name,
        {"idempotency_key": idempotency_key},
        {"replayed": True},
    )


def cmd_status(args: argparse.Namespace) -> int:
    print("health:", api("GET", "/health"))
    providers = api("GET", "/dashboard/llm/providers").get("providers", [])
    for provider in providers:
        print(f"provider {provider['id']}: {provider['name']} " f"vendor={provider.get('vendor')} protocol={provider.get('protocol')} " f"enabled={provider.get('enabled')} url={provider.get('base_url')}")
    runs = api("GET", "/dashboard/sim/runs").get("runs", [])
    system = api("GET", "/dashboard/system/status")
    plan = retention.build_retention_plan(
        LOG_DIR,
        keep_days=args.keep_days,
        min_age_days=args.min_age_days,
        max_total_bytes=int(args.max_total_mb * 1024 * 1024),
    )
    for line in build_status_report(system, runs, plan):
        print(line)
    return 0


def _run_label(run: dict) -> str:
    return f"{run.get('id')} {run.get('status')} {run.get('start_date')}..{run.get('end_date')}"


def _clean_error(value: object, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def build_status_report(system: dict, runs: list[dict], plan: retention.RetentionPlan) -> list[str]:
    counts = system.get("simulations", {})
    status_order = ("completed", "failed", "running", "pending", "cancelling", "cancelled")
    status_text = " ".join(f"{status}={counts.get(status, 0)}" for status in status_order)
    lines = [
        f"last run: {_run_label(runs[0])}" if runs else "last run: none",
        f"simulations: {status_text}",
    ]
    failure = next(
        (run for run in runs if run.get("status") in {"failed", "cancelled"}),
        None,
    )
    if failure is not None:
        detail = _clean_error(failure.get("error_message"))
        lines.append(f"latest failure: run {_run_label(failure)}" + (f": {detail}" if detail else ""))
    elif counts.get("failed", 0) or counts.get("cancelled", 0):
        lines.append("latest failure: not in the recent 50 runs; see simulation history")
    else:
        lines.append("latest failure: none")
    cache = system.get("cache_jobs", {})
    lines.append(f"cache jobs: active={cache.get('active', 0)} total={cache.get('total', 0)}")
    recovery = system.get("startup_recovery", {})
    if recovery:
        lines.append("startup recovery: " f"simulations_recovered={recovery.get('orphaned_simulations_recovered', 0)} " f"simulations_failed={recovery.get('orphaned_simulations_failed', 0)} " f"cache_jobs_failed={recovery.get('orphaned_cache_jobs_failed', 0)}")
    budget_state = "OVER BUDGET " if plan.current_over_budget else "within "
    lines.append(f"retention: {len(plan.selected)} candidate(s), {retention.format_bytes(plan.selected_bytes)}; " f"managed={retention.format_bytes(plan.total_bytes)} across {len(plan.files)} file(s), " f"{budget_state}{retention.format_bytes(plan.max_total_bytes)} budget")
    return lines


def cmd_retention(args: argparse.Namespace) -> int:
    saved_plan: Path | None = None
    if args.apply:
        if not args.plan_file:
            print(
                "retention --apply requires --plan-file from an approved dry run",
                file=sys.stderr,
            )
            return 2
        try:
            plan = retention.load_plan(args.plan_file, expected_root=LOG_DIR)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            print(f"retention plan rejected: {exc}", file=sys.stderr)
            return 2
        try:
            active_simulation_ids = retention.load_active_simulation_run_ids(FUND_DB_PATH)
        except retention.RetentionStateError as exc:
            print(f"retention active-run check failed: {exc}", file=sys.stderr)
            return 2
        applied = retention.apply_retention_with_state(plan, active_simulation_ids=active_simulation_ids)
    else:
        try:
            active_simulation_ids = retention.load_active_simulation_run_ids(FUND_DB_PATH)
        except retention.RetentionStateError as exc:
            print(f"retention active-run check failed: {exc}", file=sys.stderr)
            return 2
        max_total_bytes = int(args.max_total_mb * 1024 * 1024)
        plan = retention.build_retention_plan(
            LOG_DIR,
            keep_days=args.keep_days,
            min_age_days=args.min_age_days,
            max_total_bytes=max_total_bytes,
            active_simulation_ids=active_simulation_ids,
        )
        applied = None
        if args.plan_file:
            saved_plan = retention.save_plan(plan, args.plan_file)
    if args.json:
        payload = plan.as_dict()
        if applied is not None:
            payload["apply"] = applied.as_dict()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in retention.format_plan(plan, applied):
            print(line)
        if saved_plan is not None:
            print(f"saved reviewed plan: {saved_plan}")
    if applied is not None and applied.errors:
        return 1
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    tickers = load_tickers(args.tickers)
    start = date.fromisoformat(args.start) if args.start else date.today() - timedelta(days=args.days)
    end = date.fromisoformat(args.end) if args.end else date.today()
    data_types = [item.strip() for item in args.types.split(",") if item.strip()]
    job = api(
        "POST",
        "/dashboard/cache/jobs",
        {
            "selection": {"tickers": tickers},
            "benchmark": args.benchmark,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "data_types": data_types,
            "force": args.force,
        },
    )
    final = wait_cache(job["id"])
    print("cache final:", final.get("status"), final.get("progress"))
    return 0 if final.get("status") in {"completed", "partial"} else 1


def cmd_simulate(args: argparse.Namespace) -> int:
    record = run_simulation(
        load_tickers(args.tickers),
        date.fromisoformat(args.start),
        date.fromisoformat(args.end),
        args.name or f"simulate-{args.end}",
        args.connection,
        args.model,
        args.capital,
        args.concurrency,
    )
    return 0 if record["status"].get("status") == "completed" else 1


def cmd_backtest(args: argparse.Namespace) -> int:
    end = date.fromisoformat(args.end) if args.end else date.today()
    start = end - timedelta(days=args.days)
    record = run_simulation(
        load_tickers(args.tickers),
        start,
        end,
        args.name or f"backtest-{args.days}d-{end.isoformat()}",
        args.connection,
        args.model,
        args.capital,
        args.concurrency,
    )
    return 0 if record["status"].get("status") == "completed" else 1


def cmd_cumulative(args: argparse.Namespace) -> int:
    end = date.fromisoformat(args.end) if args.end else date.today()
    record = run_simulation(
        load_tickers(args.tickers),
        date.fromisoformat(args.since),
        end,
        args.name or f"cumulative-{args.since}-{end.isoformat()}",
        args.connection,
        args.model,
        args.capital,
        args.concurrency,
    )
    return 0 if record["status"].get("status") == "completed" else 1


def cmd_analyze(args: argparse.Namespace) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    runs = api("GET", "/dashboard/sim/runs").get("runs", [])[: args.last]
    lines = [
        "# Simulation analysis",
        "",
        "generated: " + time.strftime("%Y-%m-%d %H:%M:%S"),
        "",
    ]
    for run in runs:
        sim_id = run.get("id")
        try:
            result = api("GET", f"/dashboard/sim/result/{sim_id}")
        except Exception as exc:
            lines.append(f"- run {sim_id}: result unavailable ({exc})")
            continue
        lines.append(f"- run {sim_id} {run.get('status')} " f"{run.get('start_date')}..{run.get('end_date')} " f"model={result.get('model')} conn={result.get('llm_connection_name')} " f"final_nav={result.get('final_nav')} " f"total={result.get('total_return_pct')}% " f"excess={result.get('excess_return_pct')}% " f"maxdd={result.get('max_drawdown_pct')}%")
        print(lines[-1])
    out = OUT_DIR / f"analyze-{time.strftime('%Y%m%d-%H%M%S')}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("saved", out)
    return 0


def _matrix_parameters(run: dict, sim_name: str) -> dict:
    return {
        "sim_name": sim_name,
        "tickers": run["tickers"],
        "start": run["start"].isoformat(),
        "end": run["end"].isoformat(),
        "connection": run["connection"],
        "model": run["model"],
        "capital": run["capital"],
        "concurrency": run["concurrency"],
        "benchmark": run["benchmark"],
    }


def _matrix_metrics(record: dict) -> dict:
    result = record.get("result") or {}
    return {
        "sim_id": record.get("sim_id"),
        "final_nav": result.get("final_nav"),
        "total_return_pct": result.get("total_return_pct"),
        "benchmark_return_pct": result.get("benchmark_return_pct"),
        "excess_return_pct": result.get("excess_return_pct"),
        "max_drawdown_pct": result.get("max_drawdown_pct"),
        "sharpe_ratio": result.get("sharpe_ratio"),
    }


def _matrix_markdown(payload: dict) -> str:
    completed = [run for run in payload["runs"] if run["status"] == "completed"]
    ranked = sorted(
        [run for run in completed if run["metrics"]["excess_return_pct"] is not None],
        key=lambda run: -run["metrics"]["excess_return_pct"],
    )
    rank_by_name = {run["name"]: rank for rank, run in enumerate(ranked, start=1)}

    def cell(value: object) -> str:
        return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")

    lines = [
        f"# Backtest matrix: {payload['name']}",
        "",
        f"- generated: {payload['created_at']}",
        f"- spec: `{payload['spec_path']}`",
        f"- sha256: `{payload['spec_sha256']}`",
        f"- completed: {len(completed)}/{len(payload['runs'])}",
    ]
    if payload.get("stopped_after"):
        stopped = next(run for run in payload["runs"] if run["name"] == payload["stopped_after"])
        lines.append(f"- stopped after `{payload['stopped_after']}`: {stopped['error']}")
    lines.extend(
        [
            "",
            "| Rank | Run | Status | Sim | Range | Tickers | Total | Excess | MaxDD | Sharpe | Error |",
            "| ---: | --- | --- | ---: | --- | --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    unranked = [run for run in payload["runs"] if run["name"] not in rank_by_name]
    for run in [*ranked, *unranked]:
        params = run["parameters"]
        metrics = run["metrics"]
        lines.append(
            "| "
            + " | ".join(
                [
                    cell(rank_by_name.get(run["name"], "—")),
                    cell(run["name"]),
                    cell(run["status"]),
                    cell(metrics["sim_id"]),
                    cell(f"{params['start']}..{params['end']}"),
                    cell(",".join(params["tickers"])),
                    cell(f"{metrics['total_return_pct']}%" if metrics["total_return_pct"] is not None else None),
                    cell(f"{metrics['excess_return_pct']}%" if metrics["excess_return_pct"] is not None else None),
                    cell(f"{metrics['max_drawdown_pct']}%" if metrics["max_drawdown_pct"] is not None else None),
                    cell(metrics["sharpe_ratio"]),
                    cell(run.get("error")),
                ]
            )
            + " |"
        )

    lines.extend(["", "## Ranking", ""])
    if ranked:
        best = ranked[0]["metrics"]
        lines.append(f"- best excess return: `{ranked[0]['name']}` {best['excess_return_pct']:+.2f}%")
    else:
        lines.append("- no completed runs with excess return")
    drawdown_runs = [run for run in completed if run["metrics"]["max_drawdown_pct"] is not None]
    if drawdown_runs:
        lowest = min(drawdown_runs, key=lambda run: run["metrics"]["max_drawdown_pct"])
        lines.append(f"- lowest max drawdown: `{lowest['name']}` {lowest['metrics']['max_drawdown_pct']:.2f}%")
    return "\n".join(lines) + "\n"


def cmd_matrix(args: argparse.Namespace) -> int:
    matrix = load_matrix_spec(args.spec)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    results: list[dict] = []
    stopped_after: str | None = None
    for run in matrix["runs"]:
        sim_name = f"{matrix['name']}-{run['name']}"
        parameters = _matrix_parameters(run, sim_name)
        print(f"matrix run {run['name']}: {parameters['start']}..{parameters['end']}", flush=True)
        try:
            record = run_simulation(
                tickers=run["tickers"],
                start=run["start"],
                end=run["end"],
                name=sim_name,
                connection=run["connection"],
                model=run["model"],
                capital=run["capital"],
                concurrency=run["concurrency"],
                benchmark=run["benchmark"],
            )
            status = (record.get("status") or {}).get("status", "unknown")
            results.append(
                {
                    "name": run["name"],
                    "parameters": parameters,
                    "status": status,
                    "metrics": _matrix_metrics(record),
                    "record": record,
                    "error": (record.get("status") or {}).get("error_message"),
                }
            )
        except SimulationSubmissionError as exc:
            message = str(exc)
            print(f"matrix run {run['name']} submission failed: {message}", file=sys.stderr, flush=True)
            results.append(
                {
                    "name": run["name"],
                    "parameters": parameters,
                    "status": "submission_error",
                    "metrics": _matrix_metrics({}),
                    "record": None,
                    "error": message,
                }
            )
            stopped_after = run["name"]
            break
        except SimulationMonitoringError as exc:
            message = str(exc)
            print(f"matrix run {run['name']} monitoring failed: {message}", file=sys.stderr, flush=True)
            results.append(
                {
                    "name": run["name"],
                    "parameters": parameters,
                    "status": "monitoring_error",
                    "metrics": _matrix_metrics({"sim_id": exc.sim_id}),
                    "record": None,
                    "error": message,
                }
            )
            stopped_after = run["name"]
            break
        except Exception as exc:
            message = str(exc)
            print(f"matrix run {run['name']} failed: {message}", file=sys.stderr, flush=True)
            results.append(
                {
                    "name": run["name"],
                    "parameters": parameters,
                    "status": "error",
                    "metrics": _matrix_metrics({}),
                    "record": None,
                    "error": message,
                }
            )

    payload = {
        "created_at": created_at,
        "name": matrix["name"],
        "spec_path": matrix["spec_path"],
        "spec_sha256": matrix["spec_sha256"],
        "stopped_after": stopped_after,
        "runs": results,
    }
    json_path = OUT_DIR / f"matrix-{stamp}-{matrix['name']}.json"
    markdown_path = OUT_DIR / f"matrix-{stamp}-{matrix['name']}.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    markdown_path.write_text(_matrix_markdown(payload), encoding="utf-8")
    print("matrix saved", json_path, markdown_path)
    return 0 if all(run["status"] == "completed" for run in results) else 1


def _continuation_idempotency_key(
    *,
    root_run_id: int,
    parent_run_id: int | None = None,
    end: date,
    tickers: list[str],
    benchmark: str,
    connection: str,
    model: str,
) -> str:
    material = {
        "root_run_id": root_run_id,
        "parent_run_id": parent_run_id,
        "end": end.isoformat(),
        "tickers": sorted({ticker.strip().upper() for ticker in tickers}),
        "benchmark": benchmark.strip().upper(),
        "connection": connection.strip(),
        "model": model.strip(),
    }
    digest = hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"continue:{root_run_id}:{end.isoformat()}:{digest}"


def _run_end_date(run: dict) -> date | None:
    raw = run.get("end_date")
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _continuation_chain(parent: dict, runs_by_id: dict[int, dict]) -> list[dict]:
    """Return the selected parent followed by its completed ancestors."""
    chain = [parent]
    current = parent
    seen = {parent["id"]}
    while True:
        if "carried_from_run_id" in current:
            parent_id = current.get("carried_from_run_id")
            ancestor = runs_by_id.get(parent_id) if isinstance(parent_id, int) else None
            if ancestor is None and parent_id is not None:
                lineage = api("GET", f"/dashboard/sim/lineage/{current['id']}")
                ancestor = lineage.get("parent")
        else:
            lineage = api("GET", f"/dashboard/sim/lineage/{current['id']}")
            ancestor = lineage.get("parent")
        if not ancestor:
            return chain
        ancestor_id = ancestor.get("id")
        if (
            not isinstance(ancestor_id, int)
            or isinstance(ancestor_id, bool)
            or ancestor_id <= 0
        ):
            return chain
        if ancestor_id in seen:
            raise ValueError("simulation lineage contains a cycle")
        seen.add(ancestor_id)
        chain.append(ancestor)
        current = ancestor


def _continuation_covering_run(chain: list[dict], end: date) -> dict | None:
    """Return the chain run that was submitted with exactly this end date."""
    return next((run for run in chain if _run_end_date(run) == end), None)


def _is_selected_continuation(
    existing: int,
    selected_id: int,
    chain_ids: set[int],
) -> bool:
    if existing in chain_ids:
        return True
    lineage = api("GET", f"/dashboard/sim/lineage/{existing}")
    found_parent = lineage.get("parent") or {}
    return found_parent.get("id") == selected_id


def cmd_continue(args: argparse.Namespace) -> int:
    runs = api("GET", "/dashboard/sim/runs").get("runs", [])
    if args.from_run is not None:
        parent = next((run for run in runs if run.get("id") == args.from_run), None)
        if parent is None:
            raise ValueError(f"simulation run {args.from_run} not found")
        if parent.get("status") != "completed":
            raise ValueError(f"simulation run {args.from_run} is not completed")
    else:
        parent = next((run for run in runs if run.get("status") == "completed"), None)
        if parent is None:
            raise ValueError("no completed simulation run is available to continue")
    result = api("GET", f"/dashboard/sim/result/{parent['id']}")
    valuation_date = result.get("valuation_date")
    if not valuation_date:
        raise ValueError(f"simulation run {parent['id']} has no valuation date")
    start = date.fromisoformat(valuation_date)
    end = date.fromisoformat(args.end) if args.end else date.today()
    runs_by_id = {
        run["id"]: run
        for run in runs
        if isinstance(run.get("id"), int) and not isinstance(run.get("id"), bool)
    }
    chain = _continuation_chain(parent, runs_by_id)
    root_run_id = chain[-1]["id"]
    chain_ids = {run["id"] for run in chain}
    connection = args.connection or parent.get("llm_connection_name") or DEFAULT_CONNECTION
    model = args.model or parent.get("model") or DEFAULT_MODEL
    name = args.name or f"continue-{parent['id']}-{end.isoformat()}"
    idempotency_key = _continuation_idempotency_key(
        root_run_id=root_run_id,
        parent_run_id=parent["id"],
        end=end,
        tickers=parent["tickers"],
        benchmark=parent.get("benchmark") or BENCHMARK,
        connection=connection,
        model=model,
    )
    lookup_keys = [idempotency_key]
    covering = _continuation_covering_run(chain, end)
    if covering is not None:
        covering_parent_id = covering.get("carried_from_run_id")
        if (
            isinstance(covering_parent_id, int)
            and not isinstance(covering_parent_id, bool)
            and covering_parent_id > 0
        ):
            covering_key = _continuation_idempotency_key(
                root_run_id=root_run_id,
                parent_run_id=covering_parent_id,
                end=end,
                tickers=covering.get("tickers") or parent["tickers"],
                benchmark=covering.get("benchmark")
                or parent.get("benchmark")
                or BENCHMARK,
                connection=covering.get("llm_connection_name")
                or DEFAULT_CONNECTION,
                model=covering.get("model") or DEFAULT_MODEL,
            )
            if covering_key not in lookup_keys:
                lookup_keys.append(covering_key)
    for candidate_key in lookup_keys:
        existing = lookup_idempotent_run(candidate_key)
        if existing is None:
            continue
        if not _is_selected_continuation(
            existing, parent["id"], chain_ids
        ):
            continue
        record = replay_simulation(existing, name, candidate_key)
        return 0 if record["status"].get("status") == "completed" else 1
    if end <= start:
        raise ValueError(
            f"continue end date must be after parent valuation date {start}"
        )
    record = run_simulation(
        tickers=parent["tickers"],
        start=start,
        end=end,
        name=name,
        connection=connection,
        model=model,
        capital=parent.get("initial_capital") or 100000,
        concurrency=args.concurrency,
        benchmark=parent.get("benchmark") or BENCHMARK,
        carried_from_run_id=parent["id"],
        idempotency_key=idempotency_key,
    )
    return 0 if record["status"].get("status") == "completed" else 1


def cmd_plan(args: argparse.Namespace) -> int:
    params = []
    if args.as_of:
        params.append(f"as_of={quote(args.as_of, safe='')}")
    if args.target_date:
        params.append(f"target_date={quote(args.target_date, safe='')}")
    if args.from_run is not None:
        params.append(f"parent_run_id={args.from_run}")
    if args.max_sessions is not None:
        params.append(f"max_sessions={args.max_sessions}")
    path = "/dashboard/sim/paper-session/plan"
    if params:
        path += "?" + "&".join(params)
    plan = api("GET", path)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    print(f"paper session: {plan['status']}")
    if plan.get("reason"):
        print(f"  reason: {plan['reason']}")
    parent = plan.get("parent_run") or {}
    if parent:
        print(f"  parent: run {parent.get('id')} valued {parent.get('valuation_date')}")
    session = plan.get("session") or {}
    if session.get("execution_date"):
        print(
            f"  signal {session.get('signal_date')} -> "
            f"execute/value {session.get('execution_date')}"
        )
    data = plan.get("data") or {}
    print(f"  data: {data.get('status', 'unknown')}")
    if data.get("force_refresh"):
        forced = [item["ticker"] for item in data.get("tickers", []) if item.get("fetch_force")]
        print(f"  force refresh: {', '.join(forced)}")
    catch_up = plan.get("catch_up") or {}
    if catch_up.get("eligible_sessions"):
        print(
            f"  catch-up: {catch_up.get('eligible_session_count', 0)} closed session(s), "
            f"limit {catch_up.get('max_sessions')}"
        )
    print(f"  next action: {plan.get('next_action')}")
    return 0


@contextmanager
def paper_session_lock():
    """Hold the one-shot workflow lock for the duration of the process."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = OUT_DIR / "paper-session.lock"
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PaperSessionBusy(str(lock_path)) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} started={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
        handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _paper_session_plan(args: argparse.Namespace) -> dict:
    params = []
    if args.as_of:
        params.append(f"as_of={quote(args.as_of, safe='')}")
    if args.target_date:
        params.append(f"target_date={quote(args.target_date, safe='')}")
    if args.from_run is not None:
        params.append(f"parent_run_id={args.from_run}")
    if args.max_sessions is not None:
        params.append(f"max_sessions={args.max_sessions}")
    path = "/dashboard/sim/paper-session/plan"
    if params:
        path += "?" + "&".join(params)
    return api("GET", path)


def _print_paper_session_wait(plan: dict) -> None:
    print(f"paper session: {plan.get('status')}")
    if plan.get("reason"):
        print(f"  reason: {plan['reason']}")
    print(f"  next action: {plan.get('next_action')}")


def _fetch_paper_session_data(plan: dict) -> dict:
    parent = plan.get("parent_run") or {}
    data = plan.get("data") or {}
    start = data.get("required_start")
    end = data.get("required_end")
    if not start or not end:
        raise ValueError("paper-session plan has no required price range")
    job = api(
        "POST",
        "/dashboard/cache/jobs",
        {
            "selection": {"tickers": parent.get("tickers") or []},
            "benchmark": parent.get("benchmark") or BENCHMARK,
            "start_date": start,
            "end_date": end,
            "data_types": ["prices"],
            "force": bool(data.get("force_refresh")),
        },
    )
    final = wait_cache(job["id"])
    print("cache final:", final.get("status"), final.get("progress"), flush=True)
    return final


def _paper_session_idempotency_key(
    *,
    root_run_id: int,
    start_date: str,
    execution_date: str,
    tickers: list[str],
    benchmark: str,
    connection: str,
    model: str,
) -> str:
    material = {
        "root_run_id": root_run_id,
        "start_date": start_date,
        "execution_date": execution_date,
        "tickers": sorted({ticker.strip().upper() for ticker in tickers}),
        "benchmark": benchmark.strip().upper(),
        "connection": connection.strip(),
        "model": model.strip(),
    }
    digest = hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    return f"paper:{root_run_id}:{execution_date}:{digest}"


def _normalize_base_url(value: str | None) -> str:
    return (value or "").strip().rstrip("/")


def _verify_paper_session_connection(parent: dict, connection_id: int) -> None:
    providers = api("GET", "/dashboard/llm/providers").get("providers", [])
    current = next(
        (
            provider
            for provider in providers
            if provider.get("id") == connection_id
            and not isinstance(provider.get("id"), bool)
        ),
        None,
    )
    if current is None:
        raise ValueError(
            f"parent run {parent.get('id')} references connection {connection_id}, "
            "which no longer exists; refusing to switch the paper account"
        )
    if current.get("enabled") is False:
        raise ValueError(
            f"parent run {parent.get('id')} references disabled connection {connection_id}; "
            "re-enable it or use `continue` with an explicit replacement"
        )
    expected_vendor = parent.get("llm_provider")
    expected_protocol = parent.get("llm_protocol")
    expected_base_url = parent.get("llm_base_url")
    if not expected_vendor or not expected_protocol or not expected_base_url:
        raise ValueError(
            f"parent run {parent.get('id')} has an incomplete persisted provider identity; "
            "refusing to continue without vendor, protocol, and base URL"
        )
    actual_base_url = _normalize_base_url(current.get("base_url"))
    if (
        current.get("vendor") != expected_vendor
        or current.get("protocol") != expected_protocol
        or actual_base_url != _normalize_base_url(expected_base_url)
    ):
        raise ValueError(
            f"connection {connection_id} changed since parent run {parent.get('id')} "
            f"(persisted vendor/protocol/base_url={expected_vendor}/{expected_protocol}/"
            f"{expected_base_url}, current={current.get('vendor')}/{current.get('protocol')}/"
            f"{current.get('base_url')}); refusing to switch the paper account"
        )


def _runs_by_id(runs: list[dict]) -> dict[int, dict]:
    return {run["id"]: run for run in runs if isinstance(run.get("id"), int) and not isinstance(run.get("id"), bool)}


def _run_range(run: dict) -> tuple[date, date] | None:
    try:
        start = date.fromisoformat(run.get("start_date") or "")
        end = date.fromisoformat(run.get("end_date") or "")
    except ValueError:
        return None
    if end < start:
        return None
    return start, end


def _run_overlaps_range(run: dict, start_date: str, end_date: str) -> bool:
    try:
        desired_start = date.fromisoformat(start_date)
        desired_end = date.fromisoformat(end_date)
    except ValueError:
        return False
    run_range = _run_range(run)
    # A run's start date is its signal/valuation day; cycles execute after it.
    # Excluding the shared boundary avoids treating a sibling that ends on the
    # parent valuation date as an active continuation.
    return run_range is not None and run_range[0] < desired_end and run_range[1] > desired_start


def _paper_session_existing_run(
    runs: list[dict],
    chain: list[dict],
    start_date: str,
    end_date: str,
) -> dict | None:
    parent_id = chain[0]["id"]
    chain_ids = {run["id"] for run in chain}

    def classify(items: list[dict]) -> tuple[list[dict], list[dict]]:
        continuations: list[dict] = []
        conflicts: list[dict] = []
        for run in items:
            if run.get("id") in chain_ids or not _run_overlaps_range(run, start_date, end_date):
                continue
            carried_from = run.get("carried_from_run_id")
            if carried_from == parent_id:
                continuations.append(run)
            elif carried_from in chain_ids:
                conflicts.append(run)
        return continuations, conflicts

    def conflict_error(run: dict) -> ValueError:
        return ValueError(
            f"simulation run {run.get('id')} is a sibling of parent run {parent_id} "
            f"covering {run.get('start_date')}..{run.get('end_date')}; "
            "inspect the divergent branch before continuing"
        )

    continuations: list[dict] = []
    conflicts: list[dict] = []

    def absorb(items: list[dict]) -> None:
        found_continuations, found_conflicts = classify(items)
        continuations.extend(found_continuations)
        conflicts.extend(found_conflicts)

    absorb(runs)
    for run in chain:
        lineage = api("GET", f"/dashboard/sim/lineage/{run['id']}")
        if lineage.get("children_truncated"):
            raise ValueError(
                f"cannot rule out a duplicate continuation for run {run['id']}: "
                "lineage children are truncated; inspect the run before retrying"
            )
        absorb(lineage.get("children") or [])
    if conflicts:
        raise conflict_error(conflicts[0])
    if continuations:
        return continuations[0]
    return None


def _monitor_existing_paper_session(existing: dict, args: argparse.Namespace) -> int:
    status = existing.get("status")
    sim_id = existing["id"]
    if status == "completed":
        print(f"paper session already completed as run {sim_id}", flush=True)
        return 0
    if status in {"pending", "running", "cancelling"}:
        print(f"monitoring existing paper-session run {sim_id} ({status})", flush=True)
        record = _monitor_simulation(
            sim_id,
            args.name or f"paper-session-{sim_id}",
            {"recovered_existing_run_id": sim_id},
            {"recovered_existing_run": True},
        )
        return 0 if record["status"].get("status") == "completed" else 1
    print(f"paper session {existing.get('end_date')} already has terminal run {sim_id} ({status})", flush=True)
    return 1


def _continue_planned_paper_session(
    plan: dict,
    args: argparse.Namespace,
) -> tuple[int, str | None, int | None]:
    """Submit or monitor the planned continuation.

    Returns the exit code, the valuation date the book advanced to, and the
    completed run id that can seed a follow-up catch-up, if any.
    """
    parent = plan.get("parent_run") or {}
    continuation = plan.get("continuation") or {}
    execution_date = (plan.get("session") or {}).get("execution_date")
    if not parent or not continuation or not execution_date:
        raise ValueError("paper-session plan is not actionable")

    runs = api("GET", "/dashboard/sim/runs").get("runs", [])
    runs_by_id = _runs_by_id(runs)
    chain = _continuation_chain(parent, runs_by_id)
    existing = _paper_session_existing_run(
        runs,
        chain,
        continuation.get("start_date") or parent["valuation_date"],
        continuation.get("end_date") or execution_date,
    )
    if existing is not None:
        existing_id = existing.get("id")
        advanced_id = (
            existing_id
            if isinstance(existing_id, int) and not isinstance(existing_id, bool) and existing_id > 0
            else None
        )
        return _monitor_existing_paper_session(existing, args), existing.get("end_date"), advanced_id

    persisted_connection_id = parent.get("llm_connection_id")
    connection_id = (
        persisted_connection_id
        if isinstance(persisted_connection_id, int)
        and not isinstance(persisted_connection_id, bool)
        and persisted_connection_id > 0
        else None
    )
    connection = parent.get("llm_connection_name")
    model = parent.get("llm_model")
    if not model or connection_id is None:
        raise ValueError(
            f"parent run {parent.get('id')} has no persisted LLM connection ID/model identity; "
            "refusing to switch the paper account to defaults (use `continue` with explicit "
            "--connection/--model or choose a newer parent)"
        )
    _verify_paper_session_connection(parent, connection_id)
    connection = connection or f"connection:{connection_id}"
    root_run_id = chain[-1]["id"]
    idempotency_key = _paper_session_idempotency_key(
        root_run_id=root_run_id,
        start_date=continuation["start_date"],
        execution_date=execution_date,
        tickers=continuation["tickers"],
        benchmark=continuation["benchmark"],
        connection=connection,
        model=model,
    )
    name = args.name or f"paper-{parent['id']}-{execution_date}"
    record = run_simulation(
        tickers=continuation["tickers"],
        start=date.fromisoformat(continuation["start_date"]),
        end=date.fromisoformat(continuation["end_date"]),
        name=name,
        connection=connection,
        model=model,
        capital=parent.get("initial_capital") or 100000,
        concurrency=1,
        benchmark=continuation["benchmark"],
        carried_from_run_id=parent["id"],
        idempotency_key=idempotency_key,
        connection_id=connection_id,
    )
    sim_id = record.get("sim_id")
    advanced_id = (
        sim_id
        if isinstance(sim_id, int) and not isinstance(sim_id, bool) and sim_id > 0
        else None
    )
    return (0 if record["status"].get("status") == "completed" else 1, continuation["end_date"], advanced_id)


MAX_PAPER_SESSION_ADVANCE_ROUNDS = 5


def _run_locked_paper_session(args: argparse.Namespace) -> int:
    attempts = max(1, args.max_attempts)
    advanced_rounds = 0
    while True:
        prepared_plan: dict | None = None
        for attempt in range(1, attempts + 1):
            if prepared_plan is None:
                try:
                    plan = _paper_session_plan(args)
                    status = plan.get("status")
                    if status in {"already_current", "market_closed", "waiting_for_close"}:
                        _print_paper_session_wait(plan)
                        return 0
                    if status not in {"ready", "waiting_for_data"}:
                        _print_paper_session_wait(plan)
                        return 1
                    if status == "waiting_for_data":
                        _fetch_paper_session_data(plan)
                        plan = _paper_session_plan(args)
                        status = plan.get("status")
                        if status in {"already_current", "market_closed", "waiting_for_close"}:
                            _print_paper_session_wait(plan)
                            return 0
                        if status != "ready":
                            if attempt < attempts:
                                print(
                                    f"paper session is still {status or 'unknown'} after cache refresh; retrying",
                                    file=sys.stderr,
                                    flush=True,
                                )
                                if args.retry_delay > 0:
                                    time.sleep(args.retry_delay)
                                continue
                            _print_paper_session_wait(plan)
                            return 1
                    prepared_plan = plan
                except Exception as exc:
                    if not _retryable_paper_session_error(exc) or attempt >= attempts:
                        raise
                    print(
                        f"paper-session preparation attempt {attempt} failed: {exc}; retrying",
                        file=sys.stderr,
                        flush=True,
                    )
                    if args.retry_delay > 0:
                        time.sleep(args.retry_delay)
                    continue
            try:
                print(
                    "paper session ready: "
                    f"{prepared_plan['session']['signal_date']} -> "
                    f"{prepared_plan['session']['execution_date']} "
                    f"({(prepared_plan.get('catch_up') or {}).get('selected_session_count', 1)} session(s))",
                    flush=True,
                )
                code, advanced_to, advanced_run_id = _continue_planned_paper_session(prepared_plan, args)
            except Exception as exc:
                if not _retryable_paper_session_error(exc) or attempt >= attempts:
                    raise
                print(
                    f"paper-session attempt {attempt} failed: {exc}; retrying with the same session identity",
                    file=sys.stderr,
                    flush=True,
                )
                if args.retry_delay > 0:
                    time.sleep(args.retry_delay)
                continue
            if code != 0:
                return code
            target_end = (prepared_plan.get("continuation") or {}).get("end_date")
            if not target_end or not advanced_to or advanced_to >= target_end:
                return 0
            advanced_rounds += 1
            if advanced_rounds >= MAX_PAPER_SESSION_ADVANCE_ROUNDS:
                print(
                    f"paper session advanced to {advanced_to} but is short of {target_end}; "
                    "rerun to continue the catch-up",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            print(
                f"paper session advanced to {advanced_to}; continuing toward {target_end}",
                flush=True,
            )
            if advanced_run_id is not None:
                args.from_run = advanced_run_id
            break
        else:
            return 1


def _retryable_paper_session_error(exc: Exception) -> bool:
    if isinstance(exc, ApiError):
        return exc.status_code == 429 or exc.status_code >= 500
    if isinstance(exc, (SimulationSubmissionError, SimulationMonitoringError)):
        cause = exc.__cause__
        if isinstance(cause, ApiError):
            return cause.status_code == 429 or cause.status_code >= 500
        return True
    return isinstance(
        exc,
        (
            requests.RequestException,
            TimeoutError,
        ),
    )


def cmd_paper_session(args: argparse.Namespace) -> int:
    started_at = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    command = {
        "as_of": getattr(args, "as_of", None),
        "target_date": getattr(args, "target_date", None),
        "from_run": getattr(args, "from_run", None),
        "max_sessions": getattr(args, "max_sessions", None),
        "max_attempts": getattr(args, "max_attempts", None),
        "retry_delay": float(getattr(args, "retry_delay", 0.0)),
        "name": getattr(args, "name", None),
    }
    exit_code = 1
    error: str | None = None
    try:
        try:
            with paper_session_lock():
                exit_code = _run_locked_paper_session(args)
        except PaperSessionBusy:
            print("paper-session workflow is already running", file=sys.stderr)
            exit_code = 75
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        status_file = getattr(args, "status_file", None)
        if status_file:
            payload = {
                "schema_version": PAPER_SESSION_STATUS_SCHEMA_VERSION,
                "pid": os.getpid(),
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "duration_seconds": round(max(0.0, time.monotonic() - started_monotonic), 3),
                "outcome": "succeeded" if exit_code == 0 else "busy" if exit_code == 75 else "failed",
                "exit_code": exit_code,
                "error": error,
                "api": API,
                "command": command,
            }
            try:
                _write_paper_session_status(status_file, payload)
            except Exception as exc:
                print(f"warning: could not write paper-session status file: {exc}", file=sys.stderr)
    return exit_code


def _write_paper_session_status(raw_path: str, payload: dict) -> None:
    status_path = Path(raw_path).expanduser()
    status_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = status_path.with_name(f".{status_path.name}.{os.getpid()}.tmp")
    try:
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp_path, status_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def add_sim_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--tickers", help="comma-separated; default docs/agent/universe.txt")
    parser.add_argument("--connection", default=DEFAULT_CONNECTION)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--capital", type=float, default=100000)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--name")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status")
    status.add_argument("--keep-days", type=int, default=retention.DEFAULT_KEEP_DAYS)
    status.add_argument("--min-age-days", type=int, default=retention.DEFAULT_MIN_AGE_DAYS)
    status.add_argument("--max-total-mb", type=float, default=retention.DEFAULT_MAX_TOTAL_MB)
    status.set_defaults(func=cmd_status)

    retention_parser = sub.add_parser("retention", help="inspect or apply managed-log retention")
    retention_parser.add_argument("--keep-days", type=int, default=retention.DEFAULT_KEEP_DAYS)
    retention_parser.add_argument("--min-age-days", type=int, default=retention.DEFAULT_MIN_AGE_DAYS)
    retention_parser.add_argument("--max-total-mb", type=float, default=retention.DEFAULT_MAX_TOTAL_MB)
    retention_parser.add_argument(
        "--plan-file",
        help="write a dry-run plan or load an approved plan for --apply",
    )
    retention_parser.add_argument(
        "--apply",
        action="store_true",
        help="delete only files in the approved --plan-file snapshot",
    )
    retention_parser.add_argument("--json", action="store_true")
    retention_parser.set_defaults(func=cmd_retention)

    fetch = sub.add_parser("fetch")
    fetch.add_argument("--tickers")
    fetch.add_argument("--start")
    fetch.add_argument("--end")
    fetch.add_argument("--days", type=int, default=35)
    fetch.add_argument("--types", default="prices")
    fetch.add_argument("--benchmark", default=BENCHMARK)
    fetch.add_argument("--force", action="store_true")
    fetch.set_defaults(func=cmd_fetch)

    simulate = sub.add_parser("simulate")
    add_sim_args(simulate)
    simulate.add_argument("--start", required=True)
    simulate.add_argument("--end", required=True)
    simulate.set_defaults(func=cmd_simulate)

    backtest = sub.add_parser("backtest")
    add_sim_args(backtest)
    backtest.add_argument("--days", type=int, default=365)
    backtest.add_argument("--end")
    backtest.set_defaults(func=cmd_backtest)

    cumulative = sub.add_parser("cumulative")
    add_sim_args(cumulative)
    cumulative.add_argument("--since", required=True)
    cumulative.add_argument("--end")
    cumulative.set_defaults(func=cmd_cumulative)

    analyze = sub.add_parser("analyze")
    analyze.add_argument("--last", type=int, default=5)
    analyze.set_defaults(func=cmd_analyze)

    matrix = sub.add_parser("matrix", help="run a reproducible backtest matrix from JSON")
    matrix.add_argument("--spec", required=True, help="path to the matrix JSON document")
    matrix.set_defaults(func=cmd_matrix)

    plan = sub.add_parser("plan", help="inspect the next paper-trading session without starting it")
    plan.add_argument("--as-of", help="timezone-aware timestamp; defaults to now UTC")
    plan.add_argument("--date", dest="target_date", help="New York target date (YYYY-MM-DD)")
    plan.add_argument("--from-run", type=int, help="require this completed parent run")
    plan.add_argument(
        "--max-sessions",
        type=int,
        help="stop instead of catching up more than this many closed sessions (default 20, max 250)",
    )
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=cmd_plan)

    paper = sub.add_parser(
        "paper-session",
        help="fetch missing prices and continue at most one paper-trading session",
    )
    paper.add_argument("--as-of", help="timezone-aware timestamp; defaults to now UTC")
    paper.add_argument("--date", dest="target_date", help="New York target date (YYYY-MM-DD)")
    paper.add_argument("--from-run", type=int, help="require this completed parent run")
    paper.add_argument(
        "--max-sessions",
        type=int,
        help="maximum missed XNYS sessions to process in one run (default 20, max 250)",
    )
    paper.add_argument("--max-attempts", type=int, default=2)
    paper.add_argument("--retry-delay", type=float, default=5.0)
    paper.add_argument("--name")
    paper.add_argument(
        "--status-file",
        help="atomically write the final attempt outcome as JSON for the scheduler",
    )
    paper.set_defaults(func=cmd_paper_session)

    cont = sub.add_parser("continue")
    cont.add_argument("--from-run", type=int)
    cont.add_argument("--end")
    cont.add_argument("--connection")
    cont.add_argument("--model")
    cont.add_argument("--concurrency", type=int, default=4)
    cont.add_argument("--name")
    cont.set_defaults(func=cmd_continue)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        sys.exit(args.func(args) or 0)
    except Exception as exc:
        print("aihf_ops failed:", type(exc).__name__, str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
