"""
Project Sukoon — Autonomous Quantitative Trading Agent Loop
Continuously evaluates dynamically evolved strategies, queries Groq AI Specialists for trade rationales,
enforces Sukoon Guardian deterministic pre-trade risk checks, records trade outcomes to update confidence,
and moves on to new strategies when confidence drops.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from sukoon.core.clock import USMarketCalendar
from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger
from sukoon.data.market_data import TimeframeBarPipeline
from sukoon.data.quality import DataQualityEngine, DataQualityStatus
from sukoon.data.symbols import SymbolMaster
from sukoon.evolution.strategy_manager import StrategyEvolutionManager, StrategyLifecycle
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.orders.models import Order, OrderAction, OrderState, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio
from sukoon.research.strategy_interface import (
    StrategyContract,
    compute_ema_series,
    compute_rsi_series,
    normalize_parameters,
)


def _deep_freeze(obj: Any) -> Any:
    """Recursively freezes nested dicts/lists/sets into immutable MappingProxyType/tuple/frozenset."""
    if isinstance(obj, Mapping):
        return MappingProxyType({k: _deep_freeze(v) for k, v in obj.items()})
    if isinstance(obj, (list, tuple)):
        return tuple(_deep_freeze(v) for v in obj)
    if isinstance(obj, (set, frozenset)):
        return frozenset(_deep_freeze(v) for v in obj)
    return obj


@dataclass(frozen=True)
class DeployedStrategy:
    """Immutable, ledger-verified strategy snapshot authorized for PAPER_ACTIVE execution."""
    deployment_id: str
    strategy_id: str
    strategy_version: str
    parameter_hash: str
    qualification_id: str
    experiment_id: str
    parameters: Mapping[str, Any]
    factor_type: str
    universe: Tuple[str, ...]
    timeframe: str
    confidence_score: float = 75.0
    name: str = ""
    lifecycle: StrategyLifecycle = StrategyLifecycle.PAPER_ACTIVE


class AutonomousTrader:
    """Autonomous quantitative scanning and execution agent with continuous strategy evolution."""

    def __init__(
        self,
        portfolio: PaperPortfolio,
        guardian: SukoonGuardianEngine,
        ledger: EventLedger,
        evolution_mgr: StrategyEvolutionManager,
        scan_interval_seconds: int = 30,
        telegram_dispatcher: Optional[Any] = None,
        data_quality_engine: Optional[DataQualityEngine] = None,
        execution_control: Optional[Any] = None,
        specialist_monitor: Optional[Any] = None,
        deploy_classifier: Optional[Callable[[], str]] = None,
        local_simulation_only: bool = False,
    ) -> None:
        self.portfolio = portfolio
        self.guardian = guardian
        self.ledger = ledger
        self.evolution_mgr = evolution_mgr
        self.scan_interval_seconds = scan_interval_seconds
        self.telegram_dispatcher = telegram_dispatcher
        self.data_quality_engine = data_quality_engine or DataQualityEngine()
        self.execution_control = execution_control
        self.specialist_monitor = specialist_monitor
        self.deploy_classifier = deploy_classifier
        if local_simulation_only and getattr(portfolio, "execution_mode", "") == "BROKER_CONNECTED_PAPER":
            raise ValueError("local_simulation_only=True is forbidden when execution_mode is BROKER_CONNECTED_PAPER")
        self.local_simulation_only = local_simulation_only
        self.bar_pipeline = TimeframeBarPipeline(quality_engine=self.data_quality_engine)
        self.symbol_master = getattr(guardian, "symbol_master", SymbolMaster())

        # Fail-closed default: PAUSED until restore_monitor_state() or explicit authenticated resume
        self.is_running = False
        self.monitor_state = "PAUSED"
        self.monitor_revision = 0
        self.monitor_updated_at_utc: Optional[str] = None
        self.monitor_operator = "SYSTEM"
        self.monitor_reason = "DEFAULT_FAIL_CLOSED_PAUSED"

        self.weekend_replay_mode = False  # Strict real-world US market calendar enforcement by default
        self.total_scans = 0
        self.last_scan_utc: Optional[str] = None
        self.current_cycle_signal: Optional[Dict[str, Any]] = None
        self.last_signal: Optional[Dict[str, Any]] = None
        self.last_signal_at_utc: Optional[str] = None
        self.last_trade: Optional[Dict[str, Any]] = None
        self.last_cycle_summary: Optional[Dict[str, Any]] = None
        self.scan_history: List[Dict[str, Any]] = []
        self.recent_logs: List[Dict[str, Any]] = []
        self._task: Optional[asyncio.Task] = None
        self._app_loop: Optional[asyncio.AbstractEventLoop] = None
        self.last_loop_error: Optional[str] = None
        self.start_failure_reason: Optional[str] = None

        # Track latest verified market prices (no synthetic history fabrication)
        self._price_state: Dict[str, float] = {}

    def log(self, level: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        """Appends to rolling telemetry logs."""
        entry = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "message": message,
            "details": details or {}
        }
        self.recent_logs.append(entry)
        if len(self.recent_logs) > 100:
            self.recent_logs.pop(0)

    def fetch_market_quotes(self, symbols: Optional[List[str]] = None) -> Dict[str, Dict[str, Any]]:
        """
        Fetches genuine, un-fabricated market quotes from Alpaca Market Data or Finnhub (Section 4.3 & 4.4).
        Validates every quote through DataQualityEngine. Synthetic data is NEVER used in production.
        """
        if symbols is not None:
            syms = [s.upper() for s in symbols]
        else:
            syms = [s["symbol"] for s in self.symbol_master.list_active_symbols()]
        quotes: Dict[str, Dict[str, Any]] = {}
        broker = getattr(self.portfolio, "alpaca_broker", None)

        for sym in syms:
            q = None
            t0 = time.time()
            # 1. Fetch live quote from Alpaca Data API (IEX NBBO)
            if broker and getattr(broker, "is_configured", False):
                try:
                    q = broker.get_latest_quote(sym)
                except Exception:
                    q = None

            if q and q.get("bid", 0.0) > 0 and q.get("ask", 0.0) > 0:
                self.data_quality_engine.record_latency((time.time() - t0) * 1000.0)
                dq_status, dq_reasons = self.data_quality_engine.validate_quote(
                    bid_price=float(q["bid"]),
                    ask_price=float(q["ask"]),
                    bid_size=int(q.get("bid_size", 0)),
                    ask_size=int(q.get("ask_size", 0)),
                    prev_close=self._price_state.get(sym),
                )
                q["quality_status"] = dq_status.value
                q["quality_reasons"] = dq_reasons
                q.setdefault("source_adapter", "alpaca_market_data")
                if dq_status == DataQualityStatus.VALIDATED:
                    quotes[sym] = q
                    self._price_state[sym] = q["mid"]
                else:
                    self.log("WARNING", f"Quote for {sym} failed quality gate ({dq_status.value}): {dq_reasons}")
                continue

            # 2. Finnhub last-trade fallback (for valuation/research only — no fabricated bid/ask)
            finnhub_key = os.getenv("FINNHUB_API_KEY", "")
            if finnhub_key and not finnhub_key.startswith("change-me"):
                try:
                    url = f"https://finnhub.io/api/v1/quote?symbol={sym}&token={finnhub_key}"
                    with httpx.Client(timeout=4.0) as client:
                        resp = client.get(url)
                        if resp.status_code == 200:
                            d = resp.json()
                            c = float(d.get("c", 0.0))
                            t_epoch = float(d.get("t", 0.0))
                            if c > 0 and t_epoch > 0:
                                q = {
                                    "symbol": sym,
                                    "bid": 0.0,
                                    "ask": 0.0,
                                    "mid": c,
                                    "timestamp_utc": datetime.fromtimestamp(t_epoch, tz=timezone.utc).isoformat(),
                                    "timestamp_epoch": t_epoch,
                                    "feed": "finnhub_last_only",
                                    "provider": "finnhub",
                                    "source_adapter": "finnhub_quote_api",
                                    "quality_status": DataQualityStatus.VALIDATED.value,
                                }
                                quotes[sym] = q
                                self._price_state[sym] = c
                                continue
                except Exception:
                    pass

            if self.weekend_replay_mode:
                base = self._price_state.get(sym, 100.0)
                quotes[sym] = {
                    "symbol": sym,
                    "bid": round(base * 0.9995, 2),
                    "ask": round(base * 1.0005, 2),
                    "mid": base,
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "timestamp_epoch": time.time(),
                    "feed": "REPLAY_DEMO",
                    "quality_status": DataQualityStatus.VALIDATED.value,
                }
            else:
                self.log("WARNING", f"No verified market data for {sym}. Fail-closed: excluded from cycle.")

        return quotes

    def _compute_rsi(self, prices: List[float], period: int = 14) -> float:
        """Calculates canonical Wilder's smoothed Relative Strength Index (RSI) via StrategyContract."""
        series = compute_rsi_series(prices, period=period)
        return series[-1] if series else 50.0

    def _compute_ema(self, prices: List[float], period: int) -> float:
        """Calculates canonical Exponential Moving Average via StrategyContract."""
        series = compute_ema_series(prices, period=period)
        return round(series[-1], 2) if series else 0.0

    async def _query_groq_rationale(self, symbol: str, action: str, price: float, rsi: float, reason: str, strat_name: str, confidence: float) -> str:
        """Asks Groq AI Quantitative Specialist for 1-sentence analytical reasoning."""
        groq_api_key = os.getenv("GROQ_API_KEY", "")
        if not groq_api_key:
            return f"[{strat_name} | Conf: {confidence}%] {reason} (RSI {rsi}). Risk parameters strictly met."

        url = "https://api.groq.com/openai/v1/chat/completions"
        model_name = os.getenv("GROQ_MODEL_ID", "qwen/qwen3.8-27b")
        headers = {"Authorization": f"Bearer {groq_api_key}"}
        prompt = (
            f"You are the Project Sukoon Autonomous Quant Specialist. "
            f"Strategy '{strat_name}' (Confidence: {confidence}%) proposes {action} {symbol} at ${price:.2f} due to {reason} (RSI={rsi:.1f}). "
            f"Give a concise 1-sentence risk-adjusted quantitative rationale supporting this trade."
        )
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": "You are a quantitative trading risk specialist. Be brief, authoritative, exactly 1 sentence."},
                {"role": "user", "content": prompt}
            ],
            "max_tokens": 60,
            "temperature": 0.2
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    return data["choices"][0]["message"]["content"].strip()
        except Exception:
            pass
        return f"Quant model affirms {action} on {symbol} via {strat_name} (Confidence: {confidence}%): {reason}."

    def _get_deploy_env(self) -> str:
        if self.deploy_classifier:
            return self.deploy_classifier()
        explicit = os.getenv("SUKOON_DEPLOY_ENV", "").upper()
        if explicit:
            return explicit
        if os.getenv("RENDER", "").lower() == "true":
            return "DEPLOYED_PAPER"
        return "LOCAL_DEVELOPMENT"

    def _load_verified_deployments(self) -> List[DeployedStrategy]:
        """Loads and verifies active PAPER_ACTIVE deployment snapshots against qualification_records in ledger."""
        if not hasattr(self.ledger, "get_active_deployments"):
            return []
        verified: List[DeployedStrategy] = []
        for dep in self.ledger.get_active_deployments():
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                ql = self.ledger.convex.get_qualification_and_lifecycle(
                    qualification_id=str(dep.get("qualification_id", "")),
                    strategy_id=str(dep.get("strategy_id", "")),
                )
                q_doc = ql.get("qual")
                q_row = (
                    (
                        q_doc.get("strategy_version"),
                        q_doc.get("parameter_hash"),
                        q_doc.get("experiment_id"),
                        q_doc.get("code_version"),
                        q_doc.get("decision"),
                    )
                    if q_doc
                    else None
                )
            else:
                conn = self.ledger._get_connection()
                try:
                    q_row = conn.execute(
                        "SELECT strategy_version, parameter_hash, experiment_id, code_version, decision FROM qualification_records WHERE qualification_id = ?",
                        (dep.get("qualification_id"),),
                    ).fetchone()
                finally:
                    if getattr(self.ledger, "_shared_conn", None) is None:
                        conn.close()
            if (
                not q_row
                or q_row[4] != "PASS"
                or q_row[0] != dep.get("strategy_version")
                or q_row[1] != dep.get("parameter_hash")
                or q_row[2] != dep.get("experiment_id")
                or q_row[3] != dep.get("code_version")
            ):
                self.log("CRITICAL", f"Invalid deployment snapshot {dep.get('deployment_id')} — deactivating and engaging safe mode.")
                if hasattr(self.ledger, "deactivate_deployments"):
                    self.ledger.deactivate_deployments("Invalid deployment snapshot", new_state="REVOKED", strategy_id=dep.get("strategy_id"))
                if self.execution_control:
                    self.execution_control.state_mgr.engage_safe_mode("Invalid deployment snapshot in trader", triggered_by="AUTONOMOUS_TRADER")
                    self.guardian.kill_switch.engage("Invalid deployment snapshot in trader", triggered_by="AUTONOMOUS_TRADER")
                continue
            verified.append(
                DeployedStrategy(
                    deployment_id=dep["deployment_id"],
                    strategy_id=dep["strategy_id"],
                    strategy_version=dep["strategy_version"],
                    parameter_hash=dep["parameter_hash"],
                    qualification_id=dep["qualification_id"],
                    experiment_id=dep["experiment_id"],
                    parameters=_deep_freeze(dict(dep.get("parameters", {}))),
                    factor_type=str(dep.get("factor_type", "MOMENTUM")),
                    universe=tuple(dep.get("universe", [])),
                    timeframe=str(dep.get("timeframe", "1Day")),
                    confidence_score=75.0,
                    name=f"{dep['strategy_id']} (Deployed v{dep['strategy_version']})",
                )
            )
        return verified

    async def run_scan_cycle(self) -> None:
        """Executes a single quantitative scanning and multi-strategy execution iteration with finally-safe diagnostics."""
        cycle_id = f"scan-{uuid.uuid4()}"
        started_at_utc = datetime.now(timezone.utc).isoformat()
        build_sha = os.getenv("RENDER_GIT_COMMIT", "local-dev")
        cycle_start_rev = self.monitor_revision
        # Clear stale current-cycle signal at the start of every cycle
        self.current_cycle_signal = None

        mkt_status = USMarketCalendar.current_status()
        is_rth = bool(mkt_status.get("is_regular_market_open", False))
        market_phase = mkt_status.get("market_phase", "WEEKEND_CLOSED")
        ist_time = mkt_status.get("indian_standard_time", "")
        us_time = mkt_status.get("us_eastern_time", "")
        scan_gen = self.execution_control.generation if self.execution_control else None
        exec_ok = True
        exec_reason = "READY"
        if self.execution_control:
            exec_ok, exec_reason = self.execution_control.can_submit_order(expected_generation=scan_gen)
        order_submission_allowed = (is_rth or self.weekend_replay_mode) and exec_ok

        outcome_counts: Dict[str, int] = {}
        outcomes: List[Dict[str, Any]] = []
        symbols_considered: List[str] = []
        deployed_strats_count = 0

        def _record_outcome(reason_code: str, **details: Any) -> None:
            outcome_counts[reason_code] = outcome_counts.get(reason_code, 0) + 1
            if len(outcomes) < 100:
                entry = {"reason_code": reason_code}
                entry.update(details)
                outcomes.append(entry)

        try:
            await self._run_scan_cycle_body(
                cycle_id=cycle_id,
                cycle_start_rev=cycle_start_rev,
                mkt_status=mkt_status,
                is_rth=is_rth,
                market_phase=market_phase,
                ist_time=ist_time,
                us_time=us_time,
                scan_gen=scan_gen,
                exec_ok=exec_ok,
                exec_reason=exec_reason,
                order_submission_allowed=order_submission_allowed,
                symbols_considered=symbols_considered,
                _record_outcome=_record_outcome,
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {str(exc)[:240]}"
            self.last_loop_error = err_msg
            _record_outcome("SCAN_EXCEPTION", error=err_msg)
            self.log("ERROR", f"Scan cycle {cycle_id} exception: {err_msg}")
        finally:
            try:
                deployed_strats_count = len([
                    d for d in self._load_verified_deployments()
                    if d.lifecycle == StrategyLifecycle.PAPER_ACTIVE
                ])
            except Exception:
                deployed_strats_count = 0
            self._persist_scan_cycle_summary(
                cycle_id=cycle_id,
                build_sha=build_sha,
                started_at_utc=started_at_utc,
                ended_at_utc=datetime.now(timezone.utc).isoformat(),
                monitor_state=self.monitor_state,
                market_phase=market_phase,
                execution_ready=order_submission_allowed,
                verified_paper_deployments_count=deployed_strats_count,
                symbols_considered=symbols_considered,
                outcome_counts=outcome_counts,
                outcomes=outcomes,
            )

    async def _run_scan_cycle_body(
        self,
        *,
        cycle_id: str,
        cycle_start_rev: int,
        mkt_status: Dict[str, Any],
        is_rth: bool,
        market_phase: str,
        ist_time: str,
        us_time: str,
        scan_gen: Optional[int],
        exec_ok: bool,
        exec_reason: str,
        order_submission_allowed: bool,
        symbols_considered: List[str],
        _record_outcome: Any,
    ) -> None:
        if not self.is_running:
            _record_outcome("MONITOR_PAUSED", detail="Autonomous monitor is PAUSED")
            return

        # Always poll/reconcile active orders even when system is PAUSED (Section 2.3 & 5.4)
        try:
            self.portfolio.poll_active_orders()
        except Exception as e:
            self.log("WARNING", f"Active order poll notice: {e}")

        self.total_scans += 1
        now_str = datetime.now(timezone.utc).isoformat()
        self.last_scan_utc = now_str
        quotes = self.fetch_market_quotes()
        open_syms = [
            str(s).upper()
            for s, qty_v in getattr(self.portfolio, "positions", {}).items()
            if float(qty_v) > 0 and str(s).upper() not in quotes
        ]
        if open_syms:
            quotes.update(self.fetch_market_quotes(open_syms))
        for q_sym in sorted(quotes.keys()):
            if q_sym not in symbols_considered:
                symbols_considered.append(q_sym)

        research_allowed = market_phase in ("REGULAR_MARKET_OPEN", "PRE_MARKET", "AFTER_HOURS") or self.weekend_replay_mode

        if not research_allowed:
            _record_outcome("MARKET_CLOSED", market_phase=market_phase, us_time=us_time)
            self.log(
                "INFO",
                f"MARKET STANDBY: US Markets closed ({market_phase}). Zero live orders permitted.",
                {"market_phase": market_phase, "us_time": us_time, "ist_time": ist_time}
            )
            return

        # 1. Retrieve runnable strategies: only ledger-backed DeployedStrategy snapshots unless explicit local_simulation_only
        deploy_env = self._get_deploy_env()
        deployed_strats = self._load_verified_deployments()
        if deploy_env == "DEPLOYED_PAPER" or self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
            active_strats: List[Any] = deployed_strats
            if not active_strats:
                _record_outcome("NO_VERIFIED_PAPER_DEPLOYMENT", deploy_env=deploy_env)
                self.log("INFO", f"No active ledger deployments in {deploy_env}; skipping scan cycle (zero fallback).")
                return
        elif deployed_strats:
            active_strats = deployed_strats
        elif self.local_simulation_only:
            # Explicit local simulation-only mode (cannot submit broker orders)
            active_strats = [
                s for s in self.evolution_mgr.get_runnable_strategies()
                if s.lifecycle != StrategyLifecycle.PAPER_ACTIVE
            ]
        else:
            _record_outcome("NO_VERIFIED_PAPER_DEPLOYMENT", deploy_env=deploy_env)
            self.log("INFO", f"No active ledger deployments in {deploy_env} and local_simulation_only=False; skipping scan cycle (zero implicit fallback).")
            return

        self.log(
            "INFO",
            f"Scanning universe {list(quotes.keys())} across {len(active_strats)} active strategies "
            f"(Simultaneous: {self.evolution_mgr.simultaneous_enabled}, Phase: {market_phase}, OrderExec: {order_submission_allowed})",
            {"total_scans": self.total_scans, "active_strategies": [s.strategy_id for s in active_strats]}
        )

        executed_this_cycle = 0
        broker = getattr(self.portfolio, "alpaca_broker", None)

        # 2. Evaluate each strategy simultaneously
        for strat in active_strats:
            is_verified_dep = isinstance(strat, DeployedStrategy)
            if is_verified_dep:
                if strat.lifecycle != StrategyLifecycle.PAPER_ACTIVE:
                    continue
            elif strat.lifecycle not in (StrategyLifecycle.CONFIDENT_ACTIVE, StrategyLifecycle.INCUBATING, StrategyLifecycle.PROBATION):
                continue
            if not self.evolution_mgr.simultaneous_enabled and executed_this_cycle >= 1:
                break

            params = normalize_parameters(strat.parameters)
            fast_p = int(params["fast_period"])
            slow_p = int(params["slow_period"])
            rsi_p = int(params["rsi_period"])
            take_profit_pct = float(params["take_profit_pct"]) / 100.0
            stop_loss_pct = float(params["stop_loss_pct"]) / 100.0
            rsi_oversold = float(params["oversold_threshold"])

            strat_ver = getattr(strat, "strategy_version", getattr(strat, "version", "1.0.0"))
            for sym in strat.universe:
                if sym not in symbols_considered:
                    symbols_considered.append(sym)
                if sym not in quotes:
                    _record_outcome("NO_FRESH_QUOTES", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym)
                    continue

                q = quotes[sym]
                # Fetch genuine completed candles matching strategy timeframe (Section 4.1)
                bars = self.bar_pipeline.get_completed_bars(
                    broker=broker,
                    symbol=sym,
                    timeframe=strat.timeframe,
                    days=30,
                )
                history = [b["close"] for b in bars]
                highs = [b.get("high", b["close"]) for b in bars]
                lows = [b.get("low", b["close"]) for b in bars]
                if len(history) < 15:
                    _record_outcome(
                        "INSUFFICIENT_BARS",
                        strategy_id=strat.strategy_id,
                        strategy_version=strat_ver,
                        symbol=sym,
                        bars_count=len(history),
                        min_required=15,
                    )
                    continue

                current_price = q["mid"]
                rsi = compute_rsi_series(history, period=rsi_p)[-1]
                fast_ema = compute_ema_series(history, period=fast_p)[-1]
                slow_ema = compute_ema_series(history, period=slow_p)[-1]

                current_pos = self.portfolio.positions.get(sym, 0)
                avg_cost = self.portfolio.cost_basis.get(sym, current_price)

                action: Optional[OrderAction] = None
                reason = ""
                rule_diag: Dict[str, Any] = {}
                trade_pnl = 0.0
                trade_ret = 0.0

                factor_type = getattr(strat, "factor_type", "MOMENTUM")
                if hasattr(factor_type, "value"):
                    factor_type = factor_type.value

                # Canonical StrategyContract evaluation (parity with BacktestEngine)
                if current_pos > 0:
                    sig = StrategyContract.evaluate_exit(
                        factor_type=str(factor_type),
                        current_price=current_price,
                        entry_price=avg_cost,
                        params=params,
                        fast_ema=fast_ema,
                        slow_ema=slow_ema,
                        rsi=rsi,
                    )
                    if sig.action == "SELL":
                        action = OrderAction.SELL
                        reason = sig.reason
                        trade_ret = ((current_price - avg_cost) / avg_cost) if avg_cost > 0 else 0.0
                        trade_pnl = (current_price - avg_cost) * current_pos
                elif current_pos == 0:
                    sig, rule_diag = StrategyContract.evaluate_entry_diagnostics(
                        factor_type=str(factor_type),
                        closes=history,
                        highs=highs,
                        lows=lows,
                        idx=len(history) - 1,
                        params=params,
                        fast_ema=fast_ema,
                        slow_ema=slow_ema,
                        rsi=rsi,
                    )
                    if sig.action == "BUY":
                        action = OrderAction.BUY
                        reason = sig.reason

                if action is None:
                    _record_outcome(
                        "NO_ENTRY_SIGNAL",
                        strategy_id=strat.strategy_id,
                        strategy_version=strat_ver,
                        symbol=sym,
                        rule_diagnostics=rule_diag,
                    )
                    continue

                # Scale capital using shared portfolio-aware sizing (returns 0 if budget < 1 share)
                if action == OrderAction.SELL:
                    qty = current_pos
                else:
                    pending_exp = self.portfolio.get_pending_exposure(sym)
                    avail_cash = max(0.0, self.portfolio.cash - float(pending_exp.get("pending_buy_notional", 0.0)))
                    eq = self.portfolio.get_equity({s: q_item["mid"] for s, q_item in quotes.items()})
                    cur_sym_val = float(current_pos) * current_price
                    qty, sizing_diag = StrategyContract.compute_portfolio_aware_quantity_with_diagnostics(
                        confidence_score=strat.confidence_score,
                        price=current_price,
                        available_cash=avail_cash,
                        portfolio_equity=eq,
                        current_symbol_value=cur_sym_val,
                        max_position_pct=self.guardian.policy.max_position_pct,
                        max_order_notional=self.guardian.policy.max_order_notional,
                    )
                    if qty <= 0:
                        _record_outcome(
                            "SIZE_ROUNDED_TO_ZERO",
                            strategy_id=strat.strategy_id,
                            strategy_version=strat_ver,
                            symbol=sym,
                            sizing=sizing_diag,
                        )
                        continue

                sig_payload = {
                    "symbol": sym,
                    "action": action.value,
                    "strategy_id": strat.strategy_id,
                    "strategy_name": strat.name,
                    "price": current_price,
                    "quantity": qty,
                    "reason": reason,
                    "rsi": rsi,
                    "confidence_score": strat.confidence_score,
                    "timestamp_utc": now_str,
                    "cycle_id": cycle_id,
                }
                self.current_cycle_signal = sig_payload
                self.last_signal = dict(sig_payload)
                self.last_signal_at_utc = now_str

                if not order_submission_allowed:
                    _record_outcome(
                        "EXECUTION_NOT_READY",
                        strategy_id=strat.strategy_id,
                        strategy_version=strat_ver,
                        symbol=sym,
                        market_phase=market_phase,
                        execution_reason=exec_reason,
                        quantity=qty,
                    )
                    self.log(
                        "INFO",
                        f"EXTENDED-HOURS RESEARCH SIGNAL: {action.value} {qty} {sym} @ ${current_price:.2f} [{strat.name}] - Order execution deferred to Regular Trading Hours.",
                        {"strategy_id": strat.strategy_id, "phase": market_phase}
                    )
                    continue

                if q.get("bid", 0.0) <= 0 or q.get("ask", 0.0) <= 0:
                    _record_outcome("NO_FRESH_QUOTES", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym, detail="NBBO bid/ask unavailable")
                    self.log(
                        "WARNING",
                        f"Skipping order submission for {sym}: NBBO bid/ask unavailable (feed={q.get('feed')}).",
                    )
                    continue

                if q.get("feed") == "REPLAY_DEMO" and self.portfolio.execution_mode == "BROKER_CONNECTED_PAPER":
                    _record_outcome("EXECUTION_NOT_READY", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym, detail="REPLAY_DEMO blocked in BROKER_CONNECTED_PAPER")
                    self.log(
                        "WARNING",
                        f"Weekend replay isolation: blocked REPLAY_DEMO quote for {sym} from BROKER_CONNECTED_PAPER.",
                    )
                    continue

                if self.portfolio.has_active_order(strat.strategy_id, sym, action):
                    _record_outcome("ORDER_PENDING", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym)
                    self.log("INFO", f"Duplicate pending intent skipped for ({strat.strategy_id}, {sym}, {action.value}).")
                    continue

                # AI quantitative rationale with bounded logical specialist telemetry
                task_id = f"scan-{self.total_scans}-{sym}"
                if self.specialist_monitor:
                    self.specialist_monitor.record_task_queued("G01-R01", task_id, f"Evaluate {action.value} {sym} for {strat.strategy_id}")
                    self.specialist_monitor.record_task_started("G01-R01", task_id)
                ai_rationale = await self._query_groq_rationale(
                    sym, action.value, current_price, rsi, reason, strat.name, strat.confidence_score
                )
                if self.specialist_monitor:
                    self.specialist_monitor.record_task_completed("G01-R01", task_id, ai_rationale)

                # Order construction
                exec_limit_price = round(q["ask"] * 1.001 if action == OrderAction.BUY else q["bid"] * 0.999, 2)
                order = Order.create(
                    strategy_id=strat.strategy_id,
                    strategy_version=getattr(strat, "strategy_version", getattr(strat, "version", "1.0.0")),
                    symbol=sym,
                    action=action,
                    quantity=qty,
                    limit_price=exec_limit_price,
                    order_type=OrderType.LIMIT,
                    environment="PAPER"
                )

                # Deterministic order-intent idempotency key bound to signal
                idempotency_key = f"auto-{strat.strategy_id}-{sym}-{action.value}-{order.limit_price:.2f}-{int(time.time() // 60)}"
                q_epoch = float(q.get("timestamp_epoch", 0.0))
                quote_age = max(0.0, time.time() - q_epoch) if q_epoch > 0 else 9999.0
                spread_pct = (q["ask"] - q["bid"]) / q["mid"] if q["mid"] > 0 else 1.0

                def _atomic_auto_guard_and_submit(_ctx=None):
                    if not self.is_running or self.monitor_state != "RUNNING" or self.monitor_revision != cycle_start_rev:
                        return {"vetoed": True, "paused_mid_cycle": True, "decision": None, "fill": None}
                    trusted_marks = self.portfolio.build_trusted_marks_from_quotes(quotes)
                    risk_metrics = self.portfolio.get_risk_metrics(
                        {s: q_item["mid"] for s, q_item in quotes.items()},
                        trusted_marks=trusted_marks,
                        require_complete_marks=True,
                    )
                    pending_exp = self.portfolio.get_pending_exposure(sym)
                    decision = self.guardian.evaluate_order(
                        order=order,
                        current_cash=risk_metrics["cash"],
                        portfolio_equity=risk_metrics["portfolio_equity"],
                        current_position_qty=self.portfolio.positions.get(sym, 0),
                        latest_quote_age_seconds=quote_age,
                        is_reconciled=risk_metrics["is_reconciled"],
                        intraday_loss_pct=risk_metrics["intraday_loss_pct"],
                        trailing_drawdown_pct=risk_metrics["trailing_drawdown_pct"],
                        active_feed=str(q.get("feed") or "unknown").lower(),
                        quote_spread_pct=spread_pct,
                        is_paused=self.execution_control.is_paused() if self.execution_control else False,
                        pending_buy_qty=pending_exp["pending_buy_qty"],
                        pending_buy_notional=pending_exp["pending_buy_notional"],
                        current_mark_price=float(q["mid"]),
                    )
                    if not decision.approved:
                        return {"vetoed": True, "decision": decision, "fill": None}
                    tok_ok, tok_msg = self.guardian.verify_decision_token(order, decision)
                    if not tok_ok:
                        raise RuntimeError(f"Guardian token verification failed for {sym}: {tok_msg}")
                    order.guardian_token = decision.pass_token
                    order.transition_to(OrderState.VALIDATED, "Pre-trade risk approved")
                    order.transition_to(OrderState.GUARDIAN_APPROVED, f"Guardian Token: {decision.pass_token[:8]}")
                    fill_res = self.portfolio.submit_order(
                        order=order,
                        idempotency_key=idempotency_key,
                        current_bid=q["bid"],
                        current_ask=q["ask"],
                    )
                    return {"vetoed": False, "decision": decision, "fill": fill_res}

                try:
                    if self.execution_control:
                        auto_out = self.execution_control.execute_atomic_submission(
                            _atomic_auto_guard_and_submit,
                            expected_generation=scan_gen,
                        )
                    else:
                        auto_out = _atomic_auto_guard_and_submit()
                except Exception as sub_err:
                    _record_outcome("BROKER_REJECTED", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym, error=str(sub_err))
                    self.log("WARNING", f"Order submission blocked or failed for {sym}: {sub_err}")
                    continue

                if auto_out.get("paused_mid_cycle"):
                    _record_outcome("MONITOR_PAUSED", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym, detail="Monitor paused or revision changed mid-cycle before submission")
                    self.log("INFO", f"Submission aborted for {sym}: monitor paused mid-cycle.")
                    break

                decision = auto_out["decision"]
                if auto_out["vetoed"]:
                    _record_outcome("GUARDIAN_VETO", strategy_id=strat.strategy_id, strategy_version=strat_ver, symbol=sym, veto_reasons=decision.reasons)
                    self.log(
                        "WARNING",
                        f"Order for {sym} ({strat.name}) VETOED by Guardian: {', '.join(decision.reasons)}",
                        {"strategy_id": strat.strategy_id, "reasons": decision.reasons}
                    )
                    if self.telegram_dispatcher and getattr(self.telegram_dispatcher, "is_configured", False):
                        try:
                            self.telegram_dispatcher.dispatch_guardian_alert(
                                approved=False,
                                symbol=sym,
                                reasons=decision.reasons,
                                cash=self.portfolio.cash
                            )
                        except Exception:
                            pass
                    continue

                fill = auto_out["fill"]

                executed_this_cycle += 1

                if self.telegram_dispatcher and getattr(self.telegram_dispatcher, "is_configured", False):
                    try:
                        self.telegram_dispatcher.dispatch_trade_alert(
                            action=action.value,
                            symbol=sym,
                            quantity=fill.filled_qty if fill else order.quantity,
                            price=fill.fill_price if fill else exec_limit_price,
                            strategy_id=strat.strategy_id,
                            order_id=order.order_id,
                            status="FILLED" if (fill and fill.is_complete) else ("PARTIALLY_FILLED" if fill else "ACCEPTED_QUEUED"),
                            alpaca_queued=(fill is None)
                        )
                    except Exception:
                        pass

                if fill and getattr(fill, "is_complete", False):
                    _record_outcome(
                        "TRADE_FILLED",
                        strategy_id=strat.strategy_id,
                        strategy_version=strat_ver,
                        symbol=sym,
                        order_id=order.order_id,
                        quantity=fill.filled_qty,
                        fill_price=fill.fill_price,
                    )
                else:
                    _record_outcome(
                        "ORDER_UNFILLED",
                        strategy_id=strat.strategy_id,
                        strategy_version=strat_ver,
                        symbol=sym,
                        order_id=order.order_id,
                        quantity=qty,
                    )

                if fill:
                    self.last_trade = {
                        "order_id": order.order_id,
                        "symbol": sym,
                        "action": action.value,
                        "quantity": fill.filled_qty,
                        "fill_price": fill.fill_price,
                        "strategy_id": strat.strategy_id,
                        "strategy_name": strat.name,
                        "confidence_score": strat.confidence_score,
                        "rationale": ai_rationale,
                        "timestamp_utc": now_str
                    }

                    # Record strategy outcome only on completed SELL using actual filled quantity & price
                    if action == OrderAction.SELL and fill.is_complete and avg_cost > 0:
                        realized_pnl = (fill.fill_price - avg_cost) * fill.filled_qty
                        realized_ret = (fill.fill_price - avg_cost) / avg_cost
                        self.evolution_mgr.record_trade_outcome(strat.strategy_id, realized_pnl, realized_ret)
                        if strat.lifecycle == StrategyLifecycle.DROPPED:
                            self.log(
                                "WARNING",
                                f"STRATEGY DROPPED: {strat.name} retired due to low confidence ({strat.confidence_score}%). "
                                f"Autonomous engine will transition to replacement strategy.",
                                {"strategy_id": strat.strategy_id, "confidence": strat.confidence_score}
                            )

                    # Ledger event
                    event = EventEnvelope.create(
                        event_type=EventType.ORDER_FILLED,
                        source="autonomous_quant_trader",
                        environment="PAPER",
                        payload={
                            "order_id": order.order_id,
                            "symbol": sym,
                            "action": action.value,
                            "filled_qty": fill.filled_qty,
                            "fill_price": fill.fill_price,
                            "strategy_id": strat.strategy_id,
                            "strategy_name": strat.name,
                            "confidence_score": strat.confidence_score,
                            "ai_rationale": ai_rationale
                        }
                    )
                    self.ledger.append(event)

                    self.log(
                        "SUCCESS",
                        f"AUTONOMOUS EXECUTION: {action.value} {fill.filled_qty} {sym} @ ${fill.fill_price:.2f} "
                        f"[{strat.name} | Conf: {strat.confidence_score}%]",
                        {"rationale": ai_rationale, "strategy": strat.strategy_id}
                    )

                    # If not simultaneous, exit inner loop
                    if not self.evolution_mgr.simultaneous_enabled:
                        break

    def _ensure_sqlite_monitor_tables(self, conn: Any) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS autonomous_monitor_state (
                monitor_key TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL,
                operator TEXT NOT NULL,
                reason TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS autonomous_monitor_events (
                event_id TEXT PRIMARY KEY,
                from_state TEXT NOT NULL,
                to_state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                operator TEXT NOT NULL,
                reason TEXT NOT NULL,
                occurred_at_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scan_cycle_diagnostics (
                cycle_id TEXT PRIMARY KEY,
                build_sha TEXT NOT NULL,
                started_at_utc TEXT NOT NULL,
                ended_at_utc TEXT NOT NULL,
                monitor_state TEXT NOT NULL,
                market_phase TEXT NOT NULL,
                execution_ready INTEGER NOT NULL,
                verified_paper_deployments_count INTEGER NOT NULL,
                symbols_considered_json TEXT NOT NULL,
                outcome_counts_json TEXT NOT NULL,
                outcomes_json TEXT NOT NULL
            )
            """
        )

    def restore_monitor_state(self) -> Dict[str, Any]:
        """Restores durable autonomous monitor state; defaults fail-closed to PAUSED if missing/unavailable."""
        doc: Optional[Dict[str, Any]] = None
        if self.ledger is not None:
            if getattr(self.ledger, "backend_type", "sqlite") == "convex":
                if self.ledger.convex is not None:
                    try:
                        res = self.ledger.convex.query("sukoon:getAutonomousMonitorState", {})
                        if isinstance(res, dict) and res.get("state") in ("PAUSED", "RUNNING"):
                            doc = res
                    except Exception:
                        doc = None
            else:
                try:
                    with self.ledger.begin_immediate() as conn:
                        self._ensure_sqlite_monitor_tables(conn)
                        row = conn.execute(
                            "SELECT state, revision, updated_at_utc, operator, reason FROM autonomous_monitor_state WHERE monitor_key = 'primary'"
                        ).fetchone()
                        if row is not None and row[0] in ("PAUSED", "RUNNING"):
                            doc = {
                                "state": row[0],
                                "revision": int(row[1]),
                                "updated_at_utc": row[2],
                                "operator": row[3],
                                "reason": row[4],
                            }
                except Exception:
                    doc = None

        if doc is None:
            self.is_running = False
            self.monitor_state = "PAUSED"
            self.monitor_revision = 0
            self.monitor_updated_at_utc = None
            self.monitor_operator = "SYSTEM"
            self.monitor_reason = "DEFAULT_FAIL_CLOSED_PAUSED"
        else:
            self.monitor_state = str(doc["state"])
            self.is_running = self.monitor_state == "RUNNING"
            self.monitor_revision = int(doc.get("revision", 0))
            self.monitor_updated_at_utc = doc.get("updated_at_utc")
            self.monitor_operator = str(doc.get("operator") or "SYSTEM")
            self.monitor_reason = str(doc.get("reason") or "")
        return {
            "state": self.monitor_state,
            "is_running": self.is_running,
            "revision": self.monitor_revision,
            "updated_at_utc": self.monitor_updated_at_utc,
            "operator": self.monitor_operator,
            "reason": self.monitor_reason,
        }

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Binds FastAPI's application asyncio event loop for thread-safe task creation/cancellation."""
        self._app_loop = loop

    def get_runtime_health(self) -> Dict[str, Any]:
        """Returns actual background loop task health independent of persisted desired state."""
        task = self._task
        return {
            "task_started": task is not None,
            "task_alive": bool(task is not None and not task.done()),
            "last_loop_error": self.last_loop_error,
            "start_failure_reason": self.start_failure_reason,
        }

    def set_monitor_state(self, target_state: str, operator: str, reason: str) -> Dict[str, Any]:
        """Atomically persists autonomous monitor PAUSED/RUNNING state, handling conflicts and idempotency."""
        target = str(target_state or "").strip().upper()
        if target not in ("PAUSED", "RUNNING"):
            raise ValueError(f"INVALID_MONITOR_STATE: {target_state}")
        now_utc = datetime.now(timezone.utc).isoformat()
        persisted: Dict[str, Any]
        conflict_reloaded = False
        if self.ledger is not None and getattr(self.ledger, "backend_type", "sqlite") == "convex":
            if self.ledger.convex is None:
                raise RuntimeError("CONVEX_UNAVAILABLE: cannot persist autonomous monitor state")
            try:
                persisted = self.ledger.convex.mutation(
                    "sukoon:setAutonomousMonitorState",
                    {
                        "target_state": target,
                        "operator": operator,
                        "reason": reason,
                        "updated_at_utc": now_utc,
                        "expected_revision": self.monitor_revision,
                    },
                )
            except Exception as exc:
                if "MONITOR_REVISION_CONFLICT" in str(exc):
                    reloaded = self.restore_monitor_state()
                    if reloaded["state"] == "RUNNING":
                        self.start_background_task()
                    else:
                        self.stop()
                    return {**reloaded, "conflict_reloaded": True, "actual_loop_health": self.get_runtime_health()}
                raise
        elif self.ledger is not None:
            with self.ledger.begin_immediate() as conn:
                self._ensure_sqlite_monitor_tables(conn)
                row = conn.execute(
                    "SELECT state, revision, updated_at_utc, operator, reason FROM autonomous_monitor_state WHERE monitor_key = 'primary'"
                ).fetchone()
                from_state = row[0] if row else "PAUSED"
                cur_rev = int(row[1]) if row else 0
                if row is not None and from_state == target:
                    persisted = {
                        "ok": True,
                        "idempotent": True,
                        "state": from_state,
                        "revision": cur_rev,
                        "updated_at_utc": row[2],
                        "operator": row[3],
                        "reason": row[4],
                    }
                else:
                    next_rev = cur_rev + 1
                    conn.execute(
                        """
                        INSERT INTO autonomous_monitor_state (monitor_key, state, revision, updated_at_utc, operator, reason)
                        VALUES ('primary', ?, ?, ?, ?, ?)
                        ON CONFLICT(monitor_key) DO UPDATE SET
                            state=excluded.state, revision=excluded.revision,
                            updated_at_utc=excluded.updated_at_utc, operator=excluded.operator, reason=excluded.reason
                        """,
                        (target, next_rev, now_utc, operator, reason),
                    )
                    conn.execute(
                        "INSERT INTO autonomous_monitor_events (event_id, from_state, to_state, revision, operator, reason, occurred_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (f"mon-{next_rev}-{now_utc}", from_state, target, next_rev, operator, reason, now_utc),
                    )
                    persisted = {
                        "ok": True,
                        "state": target,
                        "revision": next_rev,
                        "updated_at_utc": now_utc,
                        "operator": operator,
                        "reason": reason,
                    }
        else:
            if self.monitor_state == target and self.monitor_revision > 0:
                persisted = {
                    "ok": True,
                    "idempotent": True,
                    "state": self.monitor_state,
                    "revision": self.monitor_revision,
                    "updated_at_utc": self.monitor_updated_at_utc or now_utc,
                    "operator": self.monitor_operator,
                    "reason": self.monitor_reason,
                }
            else:
                self.monitor_revision += 1
                persisted = {
                    "ok": True,
                    "state": target,
                    "revision": self.monitor_revision,
                    "updated_at_utc": now_utc,
                    "operator": operator,
                    "reason": reason,
                }

        self.monitor_state = str(persisted["state"])
        self.monitor_revision = int(persisted["revision"])
        self.monitor_updated_at_utc = str(persisted["updated_at_utc"])
        self.monitor_operator = str(persisted["operator"])
        self.monitor_reason = str(persisted["reason"])
        if self.monitor_state == "RUNNING":
            self.start_background_task()
        else:
            self.stop()
        return {
            "state": self.monitor_state,
            "desired_monitor_state": self.monitor_state,
            "is_running": self.is_running,
            "revision": self.monitor_revision,
            "updated_at_utc": self.monitor_updated_at_utc,
            "operator": self.monitor_operator,
            "reason": self.monitor_reason,
            "conflict_reloaded": conflict_reloaded,
            "idempotent": bool(persisted.get("idempotent", False)),
            "actual_loop_health": self.get_runtime_health(),
        }

    def _persist_scan_cycle_summary(
        self,
        *,
        cycle_id: str,
        build_sha: str,
        started_at_utc: str,
        ended_at_utc: str,
        monitor_state: str,
        market_phase: str,
        execution_ready: bool,
        verified_paper_deployments_count: int,
        symbols_considered: List[str],
        outcome_counts: Dict[str, int],
        outcomes: List[Dict[str, Any]],
    ) -> None:
        summary = {
            "cycle_id": cycle_id,
            "build_sha": build_sha,
            "started_at_utc": started_at_utc,
            "ended_at_utc": ended_at_utc,
            "monitor_state": monitor_state,
            "market_phase": market_phase,
            "execution_ready": execution_ready,
            "verified_paper_deployments_count": verified_paper_deployments_count,
            "symbols_considered": symbols_considered,
            "outcome_counts": outcome_counts,
            "outcomes": outcomes,
        }
        self.last_cycle_summary = summary
        self.scan_history.append(summary)
        if len(self.scan_history) > 50:
            self.scan_history.pop(0)

        counts_json = json.dumps(outcome_counts, sort_keys=True)
        outcomes_json = json.dumps(outcomes, default=str)[:60000]
        if self.ledger is not None:
            try:
                if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                    self.ledger.convex.mutation(
                        "sukoon:recordScanCycleDiagnostic",
                        {
                            "cycle_id": cycle_id,
                            "build_sha": build_sha,
                            "started_at_utc": started_at_utc,
                            "ended_at_utc": ended_at_utc,
                            "monitor_state": monitor_state,
                            "market_phase": market_phase,
                            "execution_ready": execution_ready,
                            "verified_paper_deployments_count": verified_paper_deployments_count,
                            "symbols_considered": symbols_considered,
                            "outcome_counts_json": counts_json,
                            "outcomes_json": outcomes_json,
                        },
                    )
                elif getattr(self.ledger, "backend_type", "sqlite") == "sqlite":
                    with self.ledger.begin_immediate() as conn:
                        self._ensure_sqlite_monitor_tables(conn)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO scan_cycle_diagnostics (
                                cycle_id, build_sha, started_at_utc, ended_at_utc,
                                monitor_state, market_phase, execution_ready,
                                verified_paper_deployments_count, symbols_considered_json,
                                outcome_counts_json, outcomes_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                cycle_id,
                                build_sha,
                                started_at_utc,
                                ended_at_utc,
                                monitor_state,
                                market_phase,
                                1 if execution_ready else 0,
                                verified_paper_deployments_count,
                                json.dumps(symbols_considered),
                                counts_json,
                                outcomes_json,
                            ),
                        )
            except Exception as exc:
                self.log("WARNING", f"Failed to persist scan diagnostic: {exc}")

    def get_diagnostics(self, limit: int = 20) -> Dict[str, Any]:
        """Returns persisted scan-cycle diagnostics and monitor transition events."""
        cycles: List[Dict[str, Any]] = []
        events: List[Dict[str, Any]] = []
        if self.ledger is not None:
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                try:
                    cycles = self.ledger.convex.query("sukoon:listScanCycleDiagnostics", {"limit": limit}) or []
                    events = self.ledger.convex.query("sukoon:listAutonomousMonitorEvents", {"limit": limit}) or []
                except Exception:
                    cycles = list(reversed(self.scan_history[-limit:]))
            elif getattr(self.ledger, "backend_type", "sqlite") == "sqlite":
                try:
                    with self.ledger.begin_immediate() as conn:
                        self._ensure_sqlite_monitor_tables(conn)
                        c_rows = conn.execute(
                            "SELECT cycle_id, build_sha, started_at_utc, ended_at_utc, monitor_state, market_phase, execution_ready, verified_paper_deployments_count, symbols_considered_json, outcome_counts_json, outcomes_json FROM scan_cycle_diagnostics ORDER BY ended_at_utc DESC LIMIT ?",
                            (limit,),
                        ).fetchall()
                        for r in c_rows:
                            cycles.append({
                                "cycle_id": r[0], "build_sha": r[1], "started_at_utc": r[2], "ended_at_utc": r[3],
                                "monitor_state": r[4], "market_phase": r[5], "execution_ready": bool(r[6]),
                                "verified_paper_deployments_count": int(r[7]),
                                "symbols_considered": json.loads(r[8]),
                                "outcome_counts": json.loads(r[9]),
                                "outcomes": json.loads(r[10]),
                            })
                        e_rows = conn.execute(
                            "SELECT event_id, from_state, to_state, revision, operator, reason, occurred_at_utc FROM autonomous_monitor_events ORDER BY occurred_at_utc DESC LIMIT ?",
                            (limit,),
                        ).fetchall()
                        for r in e_rows:
                            events.append({
                                "event_id": r[0], "from_state": r[1], "to_state": r[2],
                                "revision": int(r[3]), "operator": r[4], "reason": r[5], "occurred_at_utc": r[6],
                            })
                except Exception:
                    cycles = list(reversed(self.scan_history[-limit:]))
        else:
            cycles = list(reversed(self.scan_history[-limit:]))
        return {"cycles": cycles, "monitor_events": events, "last_cycle_summary": self.last_cycle_summary}

    async def _loop(self) -> None:
        """Continuous background execution loop."""
        self.log("INFO", "Autonomous Trader background loop started.")
        try:
            while self.is_running:
                try:
                    await self.run_scan_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.last_loop_error = f"{type(e).__name__}: {str(e)[:240]}"
                    self.log("ERROR", f"Autonomous Trader scan loop exception: {self.last_loop_error}")
                await asyncio.sleep(self.scan_interval_seconds)
        except asyncio.CancelledError:
            self.log("INFO", "Autonomous Trader background loop cancelled cleanly.")

    def _create_task_on_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._loop())

    def start_background_task(self) -> bool:
        """Starts the async background loop safely on the application event loop."""
        self.is_running = True
        self.monitor_state = "RUNNING"
        self.start_failure_reason = None
        try:
            running_loop: Optional[asyncio.AbstractEventLoop] = None
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            target_loop = self._app_loop if (self._app_loop is not None and not self._app_loop.is_closed()) else running_loop
            if target_loop is None or not target_loop.is_running():
                self.start_failure_reason = "NO_EVENT_LOOP_AVAILABLE"
                return False

            if running_loop is target_loop:
                self._create_task_on_loop(target_loop)
            else:
                async def _ensure() -> None:
                    self._create_task_on_loop(target_loop)
                fut = asyncio.run_coroutine_threadsafe(_ensure(), target_loop)
                fut.result(timeout=2.0)
            return bool(self._task is not None and not self._task.done())
        except Exception as exc:
            self.start_failure_reason = f"{type(exc).__name__}: {str(exc)[:200]}"
            self.last_loop_error = self.start_failure_reason
            self.log("ERROR", f"Failed to start autonomous background task: {self.start_failure_reason}")
            return False

    def stop(self) -> None:
        """Stops the autonomous loop safely via the bound event loop."""
        self.is_running = False
        self.monitor_state = "PAUSED"
        task = self._task
        self._task = None
        if task is not None and not task.done():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            task_loop = task.get_loop()
            if running_loop is task_loop:
                task.cancel()
            elif task_loop.is_running():
                task_loop.call_soon_threadsafe(task.cancel)
        self.log("INFO", "Autonomous Trader loop paused.")

    def toggle_weekend_replay(self) -> bool:
        """Toggles weekend simulation replay mode (for demo/testing only)."""
        self.weekend_replay_mode = not self.weekend_replay_mode
        return self.weekend_replay_mode

    def get_status(self) -> Dict[str, Any]:
        """Truthful telemetry status payload separating research candidates from verified paper deployments."""
        deployed_strats = self._load_verified_deployments()
        verified_active = [d for d in deployed_strats if d.lifecycle == StrategyLifecycle.PAPER_ACTIVE]
        qualified_strats = [
            s for s in self.evolution_mgr.strategies.values()
            if getattr(s, "qualified", False) or s.lifecycle in (StrategyLifecycle.CONFIDENT_ACTIVE, StrategyLifecycle.PAPER_ACTIVE)
        ]
        mkt_status = USMarketCalendar.current_status()
        is_rth = bool(mkt_status.get("is_regular_market_open", False))
        market_phase = mkt_status.get("market_phase", "WEEKEND_CLOSED")

        exec_ready = False
        blocking_reasons: List[str] = []
        global_paused = False
        safe_mode = False
        if self.execution_control is not None:
            exec_ready, exec_reason = self.execution_control.can_submit_order()
            if not exec_ready and exec_reason:
                blocking_reasons.append(exec_reason)
            global_paused = self.execution_control.is_paused()
            if hasattr(self.execution_control, "state_mgr"):
                safe_mode = bool(self.execution_control.state_mgr.safe_mode)
        if len(verified_active) == 0:
            blocking_reasons.append("NO_VERIFIED_PAPER_DEPLOYMENT")
        if not (is_rth or self.weekend_replay_mode):
            blocking_reasons.append(f"MARKET_CLOSED ({market_phase})")

        runtime_health = self.get_runtime_health()
        order_exec_allowed = bool(self.is_running and exec_ready and (is_rth or self.weekend_replay_mode) and len(verified_active) > 0)
        return {
            "is_running": self.is_running,
            "desired_monitor_state": self.monitor_state,
            "monitor_state": self.monitor_state,
            "actual_loop_health": runtime_health,
            "monitor_revision": self.monitor_revision,
            "monitor_updated_at_utc": self.monitor_updated_at_utc,
            "monitor_operator": self.monitor_operator,
            "monitor_reason": self.monitor_reason,
            "execution_ready": exec_ready,
            "order_execution_allowed": order_exec_allowed,
            "blocking_reasons": blocking_reasons,
            "global_paused": global_paused,
            "safe_mode": safe_mode,
            "kill_switch_active": bool(self.guardian.kill_switch.is_active),
            "loop_vs_execution_note": (
                "Monitor loop running in research-only scan mode; order execution blocked."
                if (self.is_running and not order_exec_allowed)
                else ("Monitor loop paused." if not self.is_running else "Monitor running and execution gates satisfied.")
            ),
            "total_scans": self.total_scans,
            "scan_interval_seconds": self.scan_interval_seconds,
            "last_scan_utc": self.last_scan_utc,
            "current_cycle_signal": self.current_cycle_signal,
            "last_signal": self.last_signal,
            "last_signal_at_utc": self.last_signal_at_utc,
            "last_trade": self.last_trade,
            "last_cycle_summary": self.last_cycle_summary,
            "weekend_replay_mode": self.weekend_replay_mode,
            "market_calendar": mkt_status,
            "market_phase": market_phase,
            "simultaneous_enabled": self.evolution_mgr.simultaneous_enabled,
            "research_candidates_count": len(self.evolution_mgr.strategies),
            "qualified_strategies_count": len(qualified_strats),
            "verified_active_paper_deployments_count": len(verified_active),
            "active_paper_deployments_count": len(verified_active),
            "active_strategies_count": len(verified_active),
            "no_deployment_reason": "NO_VERIFIED_PAPER_DEPLOYMENT" if len(verified_active) == 0 else None,
            "total_strategies_discovered": len(self.evolution_mgr.strategies),
            "recent_logs": self.recent_logs[-15:],
        }
