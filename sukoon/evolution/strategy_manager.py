"""
Project Sukoon — Autonomous Strategy Evolution & Confidence Lifecycle Manager
Governs dynamic strategy generation, continuous real-time confidence evaluation,
automatic promotion to real money readiness, automatic dropping of decayed alpha,
seamless transition to new strategies, and concurrent multi-strategy execution.
"""
from __future__ import annotations

import json
import math
import os
import random
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

import httpx

from sukoon.research.backtest import BacktestEngine
from sukoon.research.saig import SAIGEngine, SAIGVerdict, AdversarialSeverity
from sukoon.research.validation import ExperimentRegistry


class StrategyLifecycle(str, Enum):
    DISCOVERED = "DISCOVERED"                   # Newly synthesized hypothesis (non-runnable)
    GENERATED = "GENERATED"                     # Structured specification generated (non-runnable)
    RESEARCH = "RESEARCH"                       # Quantitative research phase (non-runnable)
    REVIEWING = "REVIEWING"                     # Independent specialist review (non-runnable)
    BACKTESTING = "BACKTESTING"                 # Historical backtest phase (non-runnable)
    VALIDATING = "VALIDATING"                   # Statistical validation phase (non-runnable)
    OUT_OF_SAMPLE = "OUT_OF_SAMPLE"             # Out-of-sample evaluation (non-runnable)
    ROBUSTNESS_TESTING = "ROBUSTNESS_TESTING"   # Sensitivity & stress testing (non-runnable)
    COMPETITION = "COMPETITION"                 # Multi-strategy standardized competition (non-runnable)
    PAPER_QUALIFICATION = "PAPER_QUALIFICATION" # Final pre-paper gate (non-runnable)
    INCUBATING = "INCUBATING"                   # Paper incubating, accumulating >=20 trades & >=7d
    PAPER_ACTIVE = "PAPER_ACTIVE"               # Qualified paper-trading deployment
    CONFIDENT_ACTIVE = "CONFIDENT_ACTIVE"       # Statistically verified & SAIG PASS
    PROMOTION_ELIGIBLE = "PROMOTION_ELIGIBLE"   # Eligible for operator live review (live still locked)
    PROBATION = "PROBATION"                     # Paper-only restricted sizing
    PAUSED = "PAUSED"                           # Operator-paused: strictly non-runnable
    NEEDS_REVISION = "NEEDS_REVISION"           # Critic/validator requested revision (non-runnable)
    REVIEW_BLOCKED = "REVIEW_BLOCKED"           # Required AI specialist review unavailable/failed (non-runnable)
    SUSPENDED = "SUSPENDED"                     # Auto-suspended due to breach (non-runnable)
    QUARANTINED = "QUARANTINED"                 # Quarantined due to anomaly/decay (non-runnable)
    REJECTED = "REJECTED"                       # Failed SAIG / validation: non-runnable
    RETIRED = "RETIRED"                         # Retired: non-runnable
    DROPPED = "DROPPED"                         # Legacy alias for retired: non-runnable


class StrategyFactor(str, Enum):
    MOMENTUM = "MOMENTUM"
    MEAN_REVERSION = "MEAN_REVERSION"
    VOLATILITY_BREAKOUT = "VOLATILITY_BREAKOUT"
    REGIME_ALPHA = "REGIME_ALPHA"


@dataclass
class DynamicStrategy:
    strategy_id: str
    name: str
    hypothesis: str
    factor_type: StrategyFactor
    universe: List[str]
    timeframe: str
    parameters: Dict[str, Any]
    lifecycle: StrategyLifecycle = StrategyLifecycle.INCUBATING
    confidence_score: float = 65.0              # 0.0 - 100.0%
    confidence_rationale: str = "Initial incubator state. Gathering trade performance samples."
    
    # Live performance telemetry
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    profit_factor: float = 1.0
    sharpe_ratio: float = 0.0
    total_pnl: float = 0.0
    max_drawdown_pct: float = 0.0
    consecutive_losses: int = 0
    created_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_evaluated_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    is_user_overridden: bool = False
    version: str = "1.0.0"
    generation_source: str = "DETERMINISTIC_TEMPLATE"
    trade_returns: List[float] = field(default_factory=list)
    periodic_returns: List[float] = field(default_factory=list)
    backtest_config_hash: str = ""
    transition_history: List[Dict[str, Any]] = field(default_factory=list)

    def update_metrics(self, trade_pnl: float, trade_return: float) -> None:
        """Updates trade-level statistics strictly from closed trades (never treats trade_returns as periodic portfolio returns)."""
        self.total_trades += 1
        self.total_pnl += trade_pnl
        self.trade_returns.append(round(float(trade_return), 6))
        if len(self.trade_returns) > 500:
            self.trade_returns.pop(0)

        if trade_pnl > 0:
            self.winning_trades += 1
            self.consecutive_losses = 0
        else:
            self.losing_trades += 1
            self.consecutive_losses += 1

        self.win_rate = round((self.winning_trades / self.total_trades) * 100.0, 1)

        # Trade-only statistics via BacktestEngine (periodic_returns=None keeps portfolio Sharpe un-fabricated)
        bm = BacktestEngine.calculate_metrics(self.trade_returns, periodic_returns=None)
        self.profit_factor = round(bm.profit_factor, 2)
        if len(self.periodic_returns) >= 2:
            pm = BacktestEngine.calculate_metrics(self.trade_returns, periodic_returns=self.periodic_returns)
            self.sharpe_ratio = round(pm.sharpe_ratio, 2)
            self.max_drawdown_pct = round(pm.max_drawdown_pct * 100.0, 2)
        elif trade_pnl < 0:
            loss_pct = abs(trade_return) * 100.0
            if loss_pct > self.max_drawdown_pct:
                self.max_drawdown_pct = round(loss_pct, 2)

        self.last_evaluated_utc = datetime.now(timezone.utc).isoformat()

    def update_portfolio_metrics(self, periodic_returns: List[float], backtest_config_hash: str = "") -> None:
        """Updates portfolio-level Sharpe and drawdown strictly from marked-to-market periodic portfolio returns."""
        self.periodic_returns = [round(float(r), 8) for r in periodic_returns[-1000:]]
        self.backtest_config_hash = backtest_config_hash
        bm = BacktestEngine.calculate_metrics(self.trade_returns, periodic_returns=self.periodic_returns)
        self.sharpe_ratio = round(bm.sharpe_ratio, 4)
        self.max_drawdown_pct = round(bm.max_drawdown_pct * 100.0, 4)
        self.last_evaluated_utc = datetime.now(timezone.utc).isoformat()


class StrategyEvolutionManager:
    """Governs the autonomous generation, continuous confidence monitoring,
    promotion, demotion, and simultaneous execution of trading strategies."""

    def __init__(
        self,
        persistence_path: Optional[str] = "data/strategies_lifecycle.json",
        ledger: Optional[Any] = None,
        cortex_runtime: Optional[Any] = None,
    ) -> None:
        self.persistence_path = persistence_path
        self.ledger = ledger
        self.cortex_runtime = cortex_runtime
        self.strategies: Dict[str, DynamicStrategy] = {}
        self.simultaneous_enabled: bool = True
        self.confidence_threshold_high: float = 75.0   # Upheld for production / real money
        self.confidence_threshold_drop: float = 45.0   # Automatically dropped
        self.max_concurrent_active: int = 4
        self.experiment_registry = ExperimentRegistry(ledger=ledger)
        self.saig_engine = SAIGEngine(experiment_registry=self.experiment_registry)
        self.reviews: Dict[str, List[Dict[str, Any]]] = {}
        self.competitions: List[Dict[str, Any]] = []

        if self.ledger is not None:
            if self.persistence_path and os.path.exists(self.persistence_path):
                self.ledger.migrate_legacy_json_if_empty(strategies_json_path=self.persistence_path)
            self._load_from_db()
        if not self.strategies:
            self._load_from_disk()

        # If empty, autonomously initialize diverse initial candidate pool
        if not self.strategies:
            self.bootstrap_initial_strategies()

    def _deserialize_strategy(self, item: Dict[str, Any]) -> DynamicStrategy:
        return DynamicStrategy(
            strategy_id=item["strategy_id"],
            name=item["name"],
            hypothesis=item["hypothesis"],
            factor_type=StrategyFactor(item["factor_type"]),
            universe=item["universe"],
            timeframe=item["timeframe"],
            parameters=item["parameters"],
            lifecycle=StrategyLifecycle(item["lifecycle"]),
            confidence_score=float(item.get("confidence_score", 65.0)),
            confidence_rationale=item.get("confidence_rationale", ""),
            total_trades=item.get("total_trades", 0),
            winning_trades=item.get("winning_trades", 0),
            losing_trades=item.get("losing_trades", 0),
            win_rate=float(item.get("win_rate", 0.0)),
            profit_factor=float(item.get("profit_factor", 1.0)),
            sharpe_ratio=float(item.get("sharpe_ratio", 0.0)),
            total_pnl=float(item.get("total_pnl", 0.0)),
            max_drawdown_pct=float(item.get("max_drawdown_pct", 0.0)),
            consecutive_losses=item.get("consecutive_losses", 0),
            created_at_utc=item.get("created_at_utc", ""),
            last_evaluated_utc=item.get("last_evaluated_utc", ""),
            is_user_overridden=item.get("is_user_overridden", False),
            version=item.get("version", "1.0.0"),
            generation_source=item.get("generation_source", "DETERMINISTIC_TEMPLATE"),
            trade_returns=[float(x) for x in item.get("trade_returns", [])],
            periodic_returns=[float(x) for x in item.get("periodic_returns", [])],
            backtest_config_hash=item.get("backtest_config_hash", ""),
            transition_history=list(item.get("transition_history", [])),
        )

    def _load_from_db(self) -> None:
        if not self.ledger:
            return
        conn = self.ledger._get_connection()
        try:
            rows = conn.execute("SELECT payload_json FROM strategy_lifecycle_state").fetchall()
            for r in rows:
                try:
                    self.strategies[json.loads(r[0])["strategy_id"]] = self._deserialize_strategy(json.loads(r[0]))
                except Exception:
                    pass
        finally:
            if self.ledger._shared_conn is None:
                conn.close()

    def _load_from_disk(self) -> None:
        if not self.persistence_path or not os.path.exists(self.persistence_path):
            return
        try:
            with open(self.persistence_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for item in data.get("strategies", []):
                strat = self._deserialize_strategy(item)
                self.strategies[strat.strategy_id] = strat
        except Exception as e:
            print(f"[StrategyEvolution] Warning: failed to load persistence: {e}")

    def save_to_disk(self) -> None:
        if self.ledger is not None:
            try:
                now_str = datetime.now(timezone.utc).isoformat()
                with self.ledger.begin_immediate() as conn:
                    for s in self.strategies.values():
                        conn.execute(
                            """
                            INSERT INTO strategy_lifecycle_state (
                                strategy_id, lifecycle, confidence_score, payload_json, updated_at_utc
                            ) VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(strategy_id) DO UPDATE SET
                                lifecycle = excluded.lifecycle,
                                confidence_score = excluded.confidence_score,
                                payload_json = excluded.payload_json,
                                updated_at_utc = excluded.updated_at_utc
                            """,
                            (s.strategy_id, s.lifecycle.value, float(s.confidence_score), json.dumps(asdict(s), sort_keys=True), now_str),
                        )
            except Exception as e:
                print(f"[StrategyEvolution] Warning: failed to persist strategies to DB: {e}")
        if not self.persistence_path:
            return
        try:
            os.makedirs(os.path.dirname(self.persistence_path), exist_ok=True)
            data = {
                "last_updated_utc": datetime.now(timezone.utc).isoformat(),
                "simultaneous_enabled": self.simultaneous_enabled,
                "strategies": [asdict(s) for s in self.strategies.values()]
            }
            tmp = self.persistence_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.persistence_path)
        except Exception as e:
            print(f"[StrategyEvolution] Warning: failed to save persistence: {e}")

    def bootstrap_initial_strategies(self) -> None:
        """Autonomously seeds diverse initial candidate hypotheses in INCUBATING state (Section 6)."""
        seeds = [
            DynamicStrategy(
                strategy_id="AUTO_EMA_TREND_MOMENTUM",
                name="Adaptive Dual EMA Momentum Crossover",
                hypothesis="Dual EMA(9/21) trend continuation hypothesis in liquid US Equities during regular market hours.",
                factor_type=StrategyFactor.MOMENTUM,
                universe=["SPY", "QQQ", "AAPL", "MSFT", "NVDA"],
                timeframe="1Day",
                parameters={"fast_period": 9, "slow_period": 21, "rsi_min": 48.0, "rsi_max": 65.0, "take_profit_pct": 2.2, "stop_loss_pct": 1.2},
                lifecycle=StrategyLifecycle.INCUBATING,
                confidence_score=55.0,
                confidence_rationale="Incubating: Awaiting 7-day and 20-trade empirical paper validation and SAIG PASS."
            ),
            DynamicStrategy(
                strategy_id="AUTO_RSI_VOL_REVERSION",
                name="RSI Liquidity Sweep Mean Reversion",
                hypothesis="Oversold intraday cascades (RSI < 32) mean-reversion hypothesis when index volatility remains bounded.",
                factor_type=StrategyFactor.MEAN_REVERSION,
                universe=["SPY", "QQQ", "AAPL", "NVDA"],
                timeframe="5Min",
                parameters={"rsi_period": 14, "oversold_threshold": 32.0, "overbought_threshold": 70.0, "take_profit_pct": 2.0, "stop_loss_pct": 1.5},
                lifecycle=StrategyLifecycle.INCUBATING,
                confidence_score=55.0,
                confidence_rationale="Incubating: Awaiting 7-day and 20-trade empirical paper validation and SAIG PASS."
            ),
            DynamicStrategy(
                strategy_id="AUTO_VOLATILITY_EXPANSION",
                name="ATR Volatility Expansion Breakout",
                hypothesis="Compression in ATR followed by high-volume range breakout hypothesis for liquid tech equities.",
                factor_type=StrategyFactor.VOLATILITY_BREAKOUT,
                universe=["NVDA", "AAPL", "QQQ"],
                timeframe="5Min",
                parameters={"atr_period": 14, "expansion_mult": 1.8, "take_profit_pct": 3.0, "stop_loss_pct": 1.8},
                lifecycle=StrategyLifecycle.RESEARCH,
                confidence_score=50.0,
                confidence_rationale="Research: Pending historical backtest and SAIG adversarial review before incubation."
            )
        ]
        for s in seeds:
            self.strategies[s.strategy_id] = s
        self.save_to_disk()

    async def generate_autonomous_hypothesis(self, trigger_reason: str = "Autonomous alpha discovery") -> DynamicStrategy:
        """Synthesizes a complete strategy specification via Cortex/Groq AI (with deterministic parameter validation)."""
        from sukoon.research.strategy_interface import normalize_parameters
        groq_api_key = os.getenv("GROQ_API_KEY", "")
        factor_choices = [StrategyFactor.MOMENTUM, StrategyFactor.MEAN_REVERSION, StrategyFactor.VOLATILITY_BREAKOUT, StrategyFactor.REGIME_ALPHA]
        chosen_factor = random.choice(factor_choices)

        name = f"Autonomous {chosen_factor.value.title()} Alpha #{len(self.strategies) + 1}"
        hypothesis = f"System identified potential alpha exploitation under {chosen_factor.value} factor dynamics."
        gen_source = "DETERMINISTIC_TEMPLATE"
        raw_params: Dict[str, Any] = {
            "fast_period": random.randint(7, 12),
            "slow_period": random.randint(20, 28),
            "oversold_threshold": round(random.uniform(28.0, 34.0), 1),
            "take_profit_pct": round(random.uniform(1.8, 2.6), 2),
            "stop_loss_pct": round(random.uniform(1.0, 1.6), 2),
        }
        universe = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]
        timeframe = "1Day"

        # Prefer CortexRuntime when available, else Groq Cloud HTTP if configured
        if self.cortex_runtime is not None and getattr(self.cortex_runtime, "is_available", False):
            try:
                from sukoon.cortex.catalog import get_specialist
                from sukoon.cortex.schemas import AgentStatus
                card = get_specialist("G08-R01") or get_specialist("G01-R01")
                if card:
                    out = self.cortex_runtime.execute_specialist_task(
                        card,
                        f"hyp-{uuid.uuid4().hex[:8]}",
                        {"trigger": trigger_reason, "factor_focus": chosen_factor.value, "universe": universe},
                    )
                    if out.status == AgentStatus.COMPLETED and out.findings:
                        gen_source = "CORTEX_AI"
                        claim = out.findings[0].claim
                        if "{" in claim and "}" in claim:
                            parsed = json.loads(claim[claim.find("{"):claim.rfind("}") + 1])
                            name = parsed.get("name", name)
                            hypothesis = parsed.get("hypothesis", hypothesis)
                            if parsed.get("factor_type") in {f.value for f in StrategyFactor}:
                                chosen_factor = StrategyFactor(parsed["factor_type"])
                            for k in ("fast_period", "slow_period", "rsi_period", "oversold_threshold", "take_profit_pct", "stop_loss_pct"):
                                if k in parsed:
                                    raw_params[k] = parsed[k]
                        else:
                            hypothesis = claim[:300]
            except Exception as e:
                print(f"[StrategyEvolution] Cortex hypothesis fallback: {e}")
        elif groq_api_key and not groq_api_key.startswith("change-me"):
            url = "https://api.groq.com/openai/v1/chat/completions"
            model_name = os.getenv("GROQ_MODEL_ID", "qwen/qwen3.8-27b")
            headers = {"Authorization": f"Bearer {groq_api_key}"}
            prompt = (
                f"You are the Project Sukoon Quantitative Strategy Architect. "
                f"Design a falsifiable trading hypothesis for {chosen_factor.value} on {universe}. "
                f"Output JSON with keys: name, hypothesis, fast_period (5-15), slow_period (20-40), "
                f"oversold_threshold (25-40), take_profit_pct (1.5-3.5), stop_loss_pct (1.0-2.0)."
            )
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": "Respond ONLY with valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                "max_tokens": 220,
                "temperature": 0.4,
            }
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code == 200:
                        content = resp.json()["choices"][0]["message"]["content"].strip()
                        if "{" in content and "}" in content:
                            parsed = json.loads(content[content.find("{"):content.rfind("}") + 1])
                            name = parsed.get("name", name)
                            hypothesis = parsed.get("hypothesis", hypothesis)
                            for k in ("fast_period", "slow_period", "oversold_threshold", "take_profit_pct", "stop_loss_pct"):
                                if k in parsed:
                                    raw_params[k] = parsed[k]
                            gen_source = "GROQ_AI"
            except Exception as e:
                print(f"[StrategyEvolution] AI strategy generation fallback: {e}")

        # Deterministic parameter schema validation
        validated_params = normalize_parameters(raw_params)
        strat_id = f"AUTO_{chosen_factor.value}_{uuid.uuid4().hex[:6].upper()}"
        new_strat = DynamicStrategy(
            strategy_id=strat_id,
            name=name,
            hypothesis=hypothesis,
            factor_type=chosen_factor,
            universe=universe,
            timeframe=timeframe,
            parameters=validated_params,
            lifecycle=StrategyLifecycle.INCUBATING,
            confidence_score=64.0,
            generation_source=gen_source,
            confidence_rationale=f"Generated ({gen_source}) via {trigger_reason}. Commencing verification.",
        )

        self.strategies[strat_id] = new_strat
        exp_id = self.experiment_registry.compute_experiment_id(
            strategy_id=strat_id,
            strategy_version=new_strat.version,
            strategy_family=chosen_factor.value,
            parameters=validated_params,
            eval_config="hypothesis_generation",
        )
        self.experiment_registry.record_trial(
            experiment_id=exp_id,
            strategy_id=strat_id,
            strategy_family=chosen_factor.value,
            symbol_universe=universe,
            parameters=validated_params,
            sample_count=0,
            observed_sharpe=0.0,
            deflated_sharpe_p_value=-1.0,
            passed_validation=False,
            outcome=f"GENERATED_{gen_source}",
        )
        self.save_to_disk()
        return new_strat

    def evaluate_strategy_confidence(self, strat: DynamicStrategy) -> None:
        """Continuously re-calculates statistical confidence enforcing BOTH 7-day AND 20-trade incubation."""
        if strat.is_user_overridden:
            # Respect manual operator override
            return

        min_required_trades = 20
        min_required_days = 7.0
        elapsed_days = 0.0
        if strat.created_at_utc:
            try:
                created_dt = datetime.fromisoformat(strat.created_at_utc.replace("Z", "+00:00"))
                elapsed_days = max(0.0, (datetime.now(timezone.utc) - created_dt).total_seconds() / 86400.0)
            except Exception:
                elapsed_days = 0.0

        is_warmup = (strat.total_trades < min_required_trades) or (elapsed_days < min_required_days)

        # Bayesian Laplace prior smoothing (prior: 5.5 wins out of 10 pseudo-trials = 55% prior)
        prior_wins = 5.5
        prior_losses = 4.5
        effective_wins = strat.winning_trades + prior_wins
        effective_total = strat.total_trades + prior_wins + prior_losses
        smoothed_win_rate = (effective_wins / effective_total) * 100.0

        # Confidence calculation
        base_confidence = 62.0
        win_rate_delta = (smoothed_win_rate - 55.0) * 1.2
        sharpe_delta = (strat.sharpe_ratio - 1.2) * 8.0 if strat.total_trades >= 5 else 0.0
        dd_penalty = max(0.0, (strat.max_drawdown_pct - 2.0) * 6.0)

        score = base_confidence + win_rate_delta + sharpe_delta - dd_penalty
        final_score = round(max(15.0, min(95.0, score)), 1)
        strat.confidence_score = final_score

        # Check SAIG adversarial audit
        saig_verdict = self.audit_strategy(strat.strategy_id)

        if is_warmup:
            # Section 14: Must satisfy BOTH >= 7 elapsed days AND >= 20 trades before exiting incubation
            strat.lifecycle = StrategyLifecycle.INCUBATING
            if saig_verdict.critical_objections_count > 0:
                crit_reasons = [o.objection_title for o in saig_verdict.objections if o.severity == AdversarialSeverity.P0_CRITICAL]
                strat.confidence_rationale = (
                    f"SAIG INCUBATION HOLD: Critical objections ({', '.join(crit_reasons[:2])}). "
                    f"Trades: {strat.total_trades}/{min_required_trades}, Days: {elapsed_days:.1f}/{min_required_days:.0f}."
                )
            else:
                strat.confidence_rationale = (
                    f"INCUBATION WARMUP: Trades ({strat.total_trades}/{min_required_trades}), "
                    f"Days ({elapsed_days:.1f}/{min_required_days:.0f}). "
                    f"Smoothed Win Rate: {smoothed_win_rate:.1f}%. Confidence: {final_score}%."
                )
        else:
            # Full statistical evaluation after BOTH minimum trades and 7-day duration achieved
            if final_score >= self.confidence_threshold_high:
                if saig_verdict.passed and saig_verdict.verdict in ("PASS", "CLEARED_FOR_PAPER"):
                    strat.lifecycle = StrategyLifecycle.CONFIDENT_ACTIVE
                    strat.confidence_rationale = (
                        f"UPHELD FOR PAPER/VALIDATION: Confidence {final_score}% statistically verified over {strat.total_trades} trades "
                        f"and {elapsed_days:.1f} days. Win rate {strat.win_rate}%, Sharpe {strat.sharpe_ratio:.2f}. "
                        f"SAIG Verdict: {saig_verdict.verdict}."
                    )
                else:
                    block_reasons = [o.objection_title for o in saig_verdict.objections]
                    strat.lifecycle = StrategyLifecycle.PROBATION
                    strat.confidence_rationale = (
                        f"SAIG HOLD ({saig_verdict.verdict}): High confidence ({final_score}%) cannot promote until SAIG passes: "
                        f"{', '.join(block_reasons[:2])}."
                    )
            elif final_score < self.confidence_threshold_drop:
                strat.lifecycle = StrategyLifecycle.DROPPED
                strat.confidence_rationale = (
                    f"DROPPED AFTER 7-DAY EVALUATION: Statistically significant alpha decay detected over {strat.total_trades} trades "
                    f"({elapsed_days:.1f} days). Confidence {final_score}% fell below {self.confidence_threshold_drop}%. Strategy retired."
                )
            else:
                strat.lifecycle = StrategyLifecycle.PROBATION if final_score < 60.0 else StrategyLifecycle.INCUBATING
                strat.confidence_rationale = (
                    f"MONITORING: Confidence {final_score}% in active evaluation band ({strat.total_trades} trades, {elapsed_days:.1f} days)."
                )

        strat.last_evaluated_utc = datetime.now(timezone.utc).isoformat()
        self.save_to_disk()

    def audit_strategy(self, strategy_id: str, historical_bars: Optional[List[Dict[str, Any]]] = None) -> SAIGVerdict:
        """
        Runs the 15 concrete adversarial stress-tests of SAIG (Group 15) against genuine empirical
        trade returns or leak-free historical bar backtests. Never synthesizes artificial return arrays.
        """
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        is_ret: List[float] = []
        oos_ret: List[float] = []

        if historical_bars:
            params = strat.parameters
            bt = BacktestEngine.run_historical_backtest(
                bars=historical_bars,
                factor_type=strat.factor_type.value,
                parameters=params,
            )
            is_ret = bt["in_sample_returns"]
            oos_ret = bt["out_of_sample_returns"]
            strat.update_portfolio_metrics(bt["periodic_returns"], backtest_config_hash=f"{strat.factor_type.value}:{strat.version}")
        elif len(strat.periodic_returns) >= 10:
            split_idx = int(len(strat.periodic_returns) * 0.6)
            is_ret = list(strat.periodic_returns[:split_idx])
            oos_ret = list(strat.periodic_returns[split_idx:])

        spec_dict = asdict(strat)
        spec_dict["experiment_registry"] = self.experiment_registry
        reg_trials = self.experiment_registry.get_trial_count(strat.factor_type.value)
        spec_dict["trials_count"] = max(
            1,
            reg_trials,
            sum(1 for s in self.strategies.values() if s.factor_type == strat.factor_type),
        )
        return self.saig_engine.evaluate_strategy_candidate(
            strategy_spec=spec_dict,
            in_sample_returns=is_ret,
            out_of_sample_returns=oos_ret,
            historical_trades=[]
        )

    def record_trade_outcome(self, strategy_id: str, pnl: float, pct_return: float) -> None:
        """Invoked when an autonomous paper order closes or fills."""
        strat = self.strategies.get(strategy_id)
        if not strat:
            return
        strat.update_metrics(pnl, pct_return)
        self.evaluate_strategy_confidence(strat)

    def get_runnable_strategies(self) -> List[DynamicStrategy]:
        """Returns strategies eligible for execution. Supports simultaneous execution."""
        eligible = [
            s for s in self.strategies.values()
            if s.lifecycle in (
                StrategyLifecycle.CONFIDENT_ACTIVE,
                StrategyLifecycle.PAPER_ACTIVE,
                StrategyLifecycle.INCUBATING,
                StrategyLifecycle.PROBATION,
            )
        ]
        # Sort by confidence descending
        eligible.sort(key=lambda s: s.confidence_score, reverse=True)
        if not self.simultaneous_enabled:
            return eligible[:1]  # Only champion
        return eligible[:self.max_concurrent_active]

    def set_user_action(self, strategy_id: str, action: str, operator: str = "dashboard_operator") -> DynamicStrategy:
        """Handles manual dashboard lifecycle transitions with SAIG promotion gate and true PAUSED state."""
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        act = action.upper()
        if act == "ACTIVATE" or act == "PROMOTE":
            saig_verdict = self.audit_strategy(strategy_id)
            if not saig_verdict.passed or saig_verdict.verdict not in ("PASS", "CLEARED_FOR_PAPER"):
                raise ValueError(
                    f"SAIG gate blocked manual promotion of {strategy_id}: verdict={saig_verdict.verdict}, "
                    f"objections={[o.objection_title for o in saig_verdict.objections[:2]]}"
                )
            strat.lifecycle = StrategyLifecycle.CONFIDENT_ACTIVE
            strat.is_user_overridden = True
            strat.confidence_rationale = f"Promoted by {operator} after passing SAIG ({saig_verdict.verdict})."
        elif act == "DROP" or act == "RETIRE":
            strat.lifecycle = StrategyLifecycle.RETIRED
            strat.is_user_overridden = True
            strat.confidence_rationale = f"Retired by {operator} from dashboard."
        elif act == "PAUSE":
            strat.lifecycle = StrategyLifecycle.PAUSED
            strat.is_user_overridden = True
            strat.confidence_rationale = f"PAUSED by {operator} at {datetime.now(timezone.utc).isoformat()}."
        elif act == "AUTO":
            strat.is_user_overridden = False
            self.evaluate_strategy_confidence(strat)

        self.save_to_disk()
        return strat

    def list_all_strategies(self) -> List[Dict[str, Any]]:
        return [asdict(s) for s in self.strategies.values()]

    ALLOWED_TRANSITIONS: Dict[StrategyLifecycle, set] = {
        StrategyLifecycle.DISCOVERED: {StrategyLifecycle.GENERATED, StrategyLifecycle.RESEARCH, StrategyLifecycle.REJECTED},
        StrategyLifecycle.GENERATED: {StrategyLifecycle.REVIEWING, StrategyLifecycle.REVIEW_BLOCKED, StrategyLifecycle.BACKTESTING, StrategyLifecycle.REJECTED},
        StrategyLifecycle.RESEARCH: {StrategyLifecycle.REVIEWING, StrategyLifecycle.BACKTESTING, StrategyLifecycle.INCUBATING, StrategyLifecycle.REJECTED},
        StrategyLifecycle.REVIEWING: {StrategyLifecycle.BACKTESTING, StrategyLifecycle.NEEDS_REVISION, StrategyLifecycle.REVIEW_BLOCKED, StrategyLifecycle.REJECTED},
        StrategyLifecycle.REVIEW_BLOCKED: {StrategyLifecycle.REVIEWING, StrategyLifecycle.NEEDS_REVISION, StrategyLifecycle.REJECTED},
        StrategyLifecycle.BACKTESTING: {StrategyLifecycle.VALIDATING, StrategyLifecycle.REJECTED, StrategyLifecycle.NEEDS_REVISION},
        StrategyLifecycle.VALIDATING: {StrategyLifecycle.OUT_OF_SAMPLE, StrategyLifecycle.REJECTED, StrategyLifecycle.NEEDS_REVISION},
        StrategyLifecycle.OUT_OF_SAMPLE: {StrategyLifecycle.ROBUSTNESS_TESTING, StrategyLifecycle.REJECTED, StrategyLifecycle.NEEDS_REVISION},
        StrategyLifecycle.ROBUSTNESS_TESTING: {StrategyLifecycle.COMPETITION, StrategyLifecycle.PAPER_QUALIFICATION, StrategyLifecycle.REJECTED},
        StrategyLifecycle.COMPETITION: {StrategyLifecycle.PAPER_QUALIFICATION, StrategyLifecycle.REJECTED},
        StrategyLifecycle.PAPER_QUALIFICATION: {StrategyLifecycle.PAPER_ACTIVE, StrategyLifecycle.INCUBATING, StrategyLifecycle.REJECTED, StrategyLifecycle.SUSPENDED},
        StrategyLifecycle.INCUBATING: {StrategyLifecycle.PAPER_QUALIFICATION, StrategyLifecycle.CONFIDENT_ACTIVE, StrategyLifecycle.PROBATION, StrategyLifecycle.PAUSED, StrategyLifecycle.SUSPENDED, StrategyLifecycle.RETIRED, StrategyLifecycle.DROPPED},
        StrategyLifecycle.PAPER_ACTIVE: {StrategyLifecycle.PROMOTION_ELIGIBLE, StrategyLifecycle.SUSPENDED, StrategyLifecycle.QUARANTINED, StrategyLifecycle.RETIRED, StrategyLifecycle.PAUSED},
        StrategyLifecycle.CONFIDENT_ACTIVE: {StrategyLifecycle.PROMOTION_ELIGIBLE, StrategyLifecycle.SUSPENDED, StrategyLifecycle.QUARANTINED, StrategyLifecycle.RETIRED, StrategyLifecycle.PAUSED},
        StrategyLifecycle.PROBATION: {StrategyLifecycle.CONFIDENT_ACTIVE, StrategyLifecycle.SUSPENDED, StrategyLifecycle.RETIRED, StrategyLifecycle.PAUSED},
        StrategyLifecycle.PAUSED: {StrategyLifecycle.INCUBATING, StrategyLifecycle.PAPER_ACTIVE, StrategyLifecycle.CONFIDENT_ACTIVE, StrategyLifecycle.RETIRED},
        StrategyLifecycle.SUSPENDED: {StrategyLifecycle.REVIEWING, StrategyLifecycle.PAPER_QUALIFICATION, StrategyLifecycle.RETIRED},
        StrategyLifecycle.NEEDS_REVISION: {StrategyLifecycle.GENERATED, StrategyLifecycle.REVIEWING, StrategyLifecycle.RETIRED},
        StrategyLifecycle.QUARANTINED: {StrategyLifecycle.REVIEWING, StrategyLifecycle.RETIRED},
        StrategyLifecycle.PROMOTION_ELIGIBLE: {StrategyLifecycle.SUSPENDED, StrategyLifecycle.RETIRED},
        StrategyLifecycle.REJECTED: set(),
        StrategyLifecycle.RETIRED: set(),
        StrategyLifecycle.DROPPED: set(),
    }

    def transition_strategy(
        self,
        strategy_id: str,
        target_state: StrategyLifecycle,
        actor: str,
        reason: str = "",
        evidence: Optional[Dict[str, Any]] = None,
    ) -> DynamicStrategy:
        """Enforces canonical lifecycle state machine and persists transition atomically."""
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")
        allowed = self.ALLOWED_TRANSITIONS.get(strat.lifecycle, set())
        if target_state != strat.lifecycle and target_state not in allowed:
            raise ValueError(f"Illegal strategy lifecycle transition: {strat.lifecycle.value} -> {target_state.value}")
        prev = strat.lifecycle.value
        strat.lifecycle = target_state
        strat.transition_history.append({
            "from_state": prev,
            "to_state": target_state.value,
            "actor": actor,
            "reason": reason,
            "evidence": evidence or {},
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        })
        strat.last_evaluated_utc = datetime.now(timezone.utc).isoformat()
        self.save_to_disk()
        return strat

    def run_independent_specialist_review(
        self,
        strategy_id: str,
        historical_bars: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Invokes genuine independent Cortex Proponent (G08-R01) and Critic (G15-R01) specialists
        with isolated task contexts. Never fabricates AI reviews from SAIG when Cortex is unavailable.
        """
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        saig_verdict = self.audit_strategy(strategy_id, historical_bars=historical_bars)
        now_str = datetime.now(timezone.utc).isoformat()

        if self.cortex_runtime is None or not getattr(self.cortex_runtime, "is_available", False):
            return {
                "strategy_id": strategy_id,
                "review_status": "REVIEW_BLOCKED",
                "blocked": True,
                "blocking_reason": "CortexRuntime model inference is unavailable; cannot fabricate AI specialist review.",
                "reviews": [],
                "disagreement_preserved": False,
                "saig_verdict": saig_verdict.verdict,
                "saig_passed": saig_verdict.passed,
            }

        from sukoon.cortex.catalog import get_specialist
        from sukoon.cortex.schemas import AgentStatus

        prop_card = get_specialist("G08-R01") or get_specialist("G01-R01")
        crit_card = get_specialist("G15-R01")
        if not prop_card or not crit_card:
            return {
                "strategy_id": strategy_id,
                "review_status": "REVIEW_BLOCKED",
                "blocked": True,
                "blocking_reason": "Required Cortex specialist cards (G08-R01 / G15-R01) missing.",
                "reviews": [],
                "disagreement_preserved": False,
                "saig_verdict": saig_verdict.verdict,
                "saig_passed": saig_verdict.passed,
            }

        prop_out = self.cortex_runtime.execute_specialist_task(
            prop_card,
            f"rev-prop-{strategy_id}-{uuid.uuid4().hex[:6]}",
            {
                "role": "PROPONENT",
                "strategy_id": strategy_id,
                "hypothesis": strat.hypothesis,
                "factor_type": strat.factor_type.value,
                "parameters": strat.parameters,
                "sharpe_ratio": strat.sharpe_ratio,
            },
        )
        crit_out = self.cortex_runtime.execute_specialist_task(
            crit_card,
            f"rev-crit-{strategy_id}-{uuid.uuid4().hex[:6]}",
            {
                "role": "INDEPENDENT_CRITIC",
                "strategy_id": strategy_id,
                "hypothesis": strat.hypothesis,
                "parameters": strat.parameters,
                "saig_deterministic_verdict": saig_verdict.verdict,
                "saig_objections": [o.objection_title for o in saig_verdict.objections],
            },
        )

        if prop_out.status != AgentStatus.COMPLETED or crit_out.status != AgentStatus.COMPLETED or not prop_out.findings or not crit_out.findings:
            return {
                "strategy_id": strategy_id,
                "review_status": "REVIEW_BLOCKED",
                "blocked": True,
                "blocking_reason": f"Cortex specialist inference failed (proponent={prop_out.status.value}, critic={crit_out.status.value}).",
                "reviews": [],
                "disagreement_preserved": False,
                "saig_verdict": saig_verdict.verdict,
                "saig_passed": saig_verdict.passed,
            }

        prop_claim = prop_out.findings[0].claim
        crit_claim = crit_out.findings[0].claim
        prop_verdict = "APPROVE_FOR_VALIDATION" if "REJECT" not in prop_claim.upper() else "NEEDS_REVISION"
        crit_verdict = "CHALLENGE" if (not saig_verdict.passed or "CHALLENGE" in crit_claim.upper() or "REJECT" in crit_claim.upper() or "OVERFIT" in crit_claim.upper()) else "PASS"

        reviews = [
            {
                "review_id": f"rev-{uuid.uuid4().hex[:10]}",
                "strategy_id": strategy_id,
                "specialist_id": prop_card.role_id,
                "role": "AI Strategy Proponent",
                "verdict": prop_verdict,
                "confidence": strat.confidence_score,
                "rationale": prop_claim,
                "model_id": prop_out.model_id,
                "created_at_utc": now_str,
            },
            {
                "review_id": f"rev-{uuid.uuid4().hex[:10]}",
                "strategy_id": strategy_id,
                "specialist_id": crit_card.role_id,
                "role": "AI Overfitting & Strategy Critic",
                "verdict": crit_verdict,
                "confidence": 90.0,
                "rationale": crit_claim,
                "model_id": crit_out.model_id,
                "objections": [o.objection_title for o in saig_verdict.objections],
                "created_at_utc": now_str,
            },
        ]

        disagreement = (prop_verdict == "APPROVE_FOR_VALIDATION" and crit_verdict == "CHALLENGE")
        self.reviews[strategy_id] = reviews

        if self.ledger is not None:
            with self.ledger.begin_immediate() as conn:
                for rv in reviews:
                    conn.execute(
                        """
                        INSERT INTO strategy_reviews (
                            review_id, strategy_id, specialist_id, verdict, confidence, payload_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (rv["review_id"], strategy_id, rv["specialist_id"], rv["verdict"], float(rv["confidence"]), json.dumps(rv, sort_keys=True), now_str),
                    )

        return {
            "strategy_id": strategy_id,
            "review_status": "COMPLETED",
            "blocked": False,
            "reviews": reviews,
            "disagreement_preserved": disagreement,
            "saig_verdict": saig_verdict.verdict,
            "saig_passed": saig_verdict.passed,
        }

    def evaluate_competition(
        self,
        historical_bars: List[Dict[str, Any]],
        initial_capital: float = 100000.0,
    ) -> Dict[str, Any]:
        """Standardized multi-strategy competition on identical bars, capital, and transaction costs."""
        rankings: List[Dict[str, Any]] = []
        for strat in self.strategies.values():
            if strat.lifecycle in (StrategyLifecycle.RETIRED, StrategyLifecycle.DROPPED, StrategyLifecycle.REJECTED):
                continue
            bt = BacktestEngine.run_historical_backtest(
                bars=historical_bars,
                factor_type=strat.factor_type.value,
                parameters=strat.parameters,
                initial_capital=initial_capital,
            )
            m = bt["metrics"]
            saig_v = self.audit_strategy(strat.strategy_id, historical_bars=historical_bars)
            composite = round(
                (m.sharpe_ratio * 0.45) + (m.calmar_ratio * 0.25) - (m.max_drawdown_pct * 2.0) + (0.5 if saig_v.passed else -1.0),
                4,
            )
            rankings.append({
                "strategy_id": strat.strategy_id,
                "name": strat.name,
                "factor_type": strat.factor_type.value,
                "sharpe_ratio": m.sharpe_ratio,
                "sortino_ratio": m.sortino_ratio,
                "max_drawdown_pct": m.max_drawdown_pct,
                "total_trades": m.total_trades,
                "evidence_status": m.evidence_status,
                "saig_verdict": saig_v.verdict,
                "saig_passed": saig_v.passed,
                "composite_score": composite,
            })
        rankings.sort(key=lambda r: (r["saig_passed"], r["composite_score"]), reverse=True)
        comp = {
            "competition_id": f"comp-{uuid.uuid4().hex[:10]}",
            "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
            "initial_capital": initial_capital,
            "bars_count": len(historical_bars),
            "rankings": rankings,
        }
        self.competitions.append(comp)
        if self.ledger is not None:
            try:
                with self.ledger.begin_immediate() as conn:
                    conn.execute(
                        "INSERT INTO strategy_competitions (competition_id, payload_json, created_at_utc) VALUES (?, ?, ?)",
                        (comp["competition_id"], json.dumps(comp, sort_keys=True), comp["evaluated_at_utc"]),
                    )
            except Exception:
                pass
        return comp

    def evaluate_paper_qualification(
        self,
        strategy_id: str,
        historical_bars: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates all mandatory qualification gates before paper deployment.
        Qualification transitions to PAPER_QUALIFICATION only if every gate passes; it does NOT deploy.
        """
        from sukoon.research.strategy_interface import normalize_parameters
        from sukoon.research.validation import ValidationEngine

        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        gates: Dict[str, Dict[str, Any]] = {}
        failed_gates: List[str] = []

        # 1. Specification & canonical parameters
        try:
            normalize_parameters(strat.parameters)
            spec_ok = bool(strat.hypothesis and strat.universe and strat.timeframe)
        except Exception as exc:
            spec_ok = False
        gates["complete_specification"] = {"passed": spec_ok}
        if not spec_ok:
            failed_gates.append("INCOMPLETE_SPECIFICATION")

        # 2. Backtest, portfolio equity curve & out-of-sample evidence
        if historical_bars:
            bt = BacktestEngine.run_historical_backtest(
                bars=historical_bars,
                factor_type=strat.factor_type.value,
                parameters=strat.parameters,
            )
            periodic_ret = bt["periodic_returns"]
            oos_ret = bt["out_of_sample_returns"]
            eq_len = len(bt["equity_curve"])
            ev_status = bt["metrics"].evidence_status
        else:
            periodic_ret = strat.periodic_returns
            oos_ret = periodic_ret[int(len(periodic_ret) * 0.6):] if len(periodic_ret) >= 25 else []
            eq_len = len(periodic_ret)
            ev_status = "SUFFICIENT_EVIDENCE" if len(periodic_ret) >= 20 else "INSUFFICIENT_EVIDENCE"

        eq_ok = eq_len >= 20 and ev_status == "SUFFICIENT_EVIDENCE"
        gates["portfolio_equity_and_sample_size"] = {"passed": eq_ok, "equity_points": eq_len, "evidence_status": ev_status}
        if not eq_ok:
            failed_gates.append("INSUFFICIENT_PORTFOLIO_EQUITY_OR_SAMPLE")

        oos_ok = len(oos_ret) >= 15
        gates["out_of_sample_evaluation"] = {"passed": oos_ok, "oos_samples": len(oos_ret)}
        if not oos_ok:
            failed_gates.append("INSUFFICIENT_OOS_EVIDENCE")

        # 3. Regime robustness
        rob = ValidationEngine.evaluate_regime_robustness(periodic_ret)
        gates["regime_robustness"] = rob
        if not rob.get("is_valid"):
            failed_gates.append("REGIME_ROBUSTNESS_FAILED")

        # 4. SAIG deterministic mathematical & cost validation
        saig_v = self.audit_strategy(strategy_id, historical_bars=historical_bars)
        gates["saig_validation"] = {"passed": saig_v.passed, "verdict": saig_v.verdict}
        if not saig_v.passed:
            failed_gates.append(f"SAIG_FAILED:{saig_v.verdict}")

        # 5. Independent AI specialist review
        review_res = self.run_independent_specialist_review(strategy_id, historical_bars=historical_bars)
        rev_ok = (
            review_res.get("review_status") == "COMPLETED"
            and not review_res.get("blocked")
            and not review_res.get("disagreement_preserved")
        )
        gates["independent_ai_review"] = {"passed": rev_ok, "review_status": review_res.get("review_status")}
        if review_res.get("blocked"):
            failed_gates.append("AI_REVIEW_BLOCKED")
        elif review_res.get("disagreement_preserved"):
            failed_gates.append("UNRESOLVED_SPECIALIST_DISAGREEMENT")

        qualified = len(failed_gates) == 0
        qual_id = f"qual-{uuid.uuid4().hex[:10]}"
        if qualified and strat.lifecycle != StrategyLifecycle.PAPER_QUALIFICATION:
            if StrategyLifecycle.PAPER_QUALIFICATION in self.ALLOWED_TRANSITIONS.get(strat.lifecycle, set()):
                self.transition_strategy(
                    strategy_id,
                    StrategyLifecycle.PAPER_QUALIFICATION,
                    actor="qualification_gate",
                    reason="All mandatory qualification gates passed",
                    evidence={"qualification_id": qual_id},
                )

        return {
            "qualification_id": qual_id,
            "strategy_id": strategy_id,
            "strategy_version": strat.version,
            "qualified": qualified,
            "failed_gates": failed_gates,
            "gates": gates,
            "saig_verdict": saig_v.verdict,
            "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
        }

    def deploy_to_paper(self, strategy_id: str, operator: str = "operator") -> Dict[str, Any]:
        """Explicitly deploys a PAPER_QUALIFICATION strategy version to paper execution."""
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")
        if strat.lifecycle != StrategyLifecycle.PAPER_QUALIFICATION:
            raise ValueError(f"Cannot deploy {strategy_id}: lifecycle is {strat.lifecycle.value}, must be PAPER_QUALIFICATION.")
        dep_id = f"dep-{uuid.uuid4().hex[:10]}"
        now_str = datetime.now(timezone.utc).isoformat()
        self.transition_strategy(
            strategy_id,
            StrategyLifecycle.PAPER_ACTIVE,
            actor=operator,
            reason=f"Deployed version {strat.version} to paper execution",
            evidence={"deployment_id": dep_id},
        )
        record = {
            "deployment_id": dep_id,
            "strategy_id": strategy_id,
            "strategy_version": strat.version,
            "parameters": strat.parameters,
            "state": "PAPER_ACTIVE",
            "deployed_by": operator,
            "deployed_at_utc": now_str,
        }
        if self.ledger is not None:
            with self.ledger.begin_immediate() as conn:
                conn.execute(
                    """
                    INSERT INTO strategy_deployments (
                        deployment_id, strategy_id, strategy_version, state, payload_json, deployed_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (dep_id, strategy_id, strat.version, "PAPER_ACTIVE", json.dumps(record, sort_keys=True), now_str, now_str),
                )
        return record

    def suspend_strategy(self, strategy_id: str, reason: str, actor: str = "monitor") -> DynamicStrategy:
        """Suspends a deployed/active strategy and persists the suspension reason."""
        return self.transition_strategy(strategy_id, StrategyLifecycle.SUSPENDED, actor=actor, reason=reason)
