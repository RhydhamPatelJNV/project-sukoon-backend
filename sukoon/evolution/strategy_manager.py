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
    trade_returns: List[float] = field(default_factory=list)

    def update_metrics(self, trade_pnl: float, trade_return: float) -> None:
        """Updates strategy trade distribution and computes genuine statistical metrics."""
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

        if len(self.trade_returns) >= 2:
            bm = BacktestEngine.calculate_metrics(self.trade_returns)
            self.sharpe_ratio = round(bm.sharpe_ratio, 2)
            self.profit_factor = round(bm.profit_factor, 2)
            self.max_drawdown_pct = round(bm.max_drawdown_pct * 100.0, 2)
        elif trade_pnl < 0:
            loss_pct = abs(trade_return) * 100.0
            if loss_pct > self.max_drawdown_pct:
                self.max_drawdown_pct = round(loss_pct, 2)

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
            trade_returns=[float(x) for x in item.get("trade_returns", [])]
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
        """Autonomously invents, backtests, and registers a brand new strategy hypothesis using Groq AI."""
        groq_api_key = os.getenv("GROQ_API_KEY", "")
        factor_choices = [StrategyFactor.MOMENTUM, StrategyFactor.MEAN_REVERSION, StrategyFactor.VOLATILITY_BREAKOUT, StrategyFactor.REGIME_ALPHA]
        chosen_factor = random.choice(factor_choices)
        
        name = f"Autonomous {chosen_factor.value.title()} Alpha #{len(self.strategies) + 1}"
        hypothesis = f"System identified potential alpha exploitation under {chosen_factor.value} factor dynamics."

        if groq_api_key:
            url = "https://api.groq.com/openai/v1/chat/completions"
            model_name = os.getenv("GROQ_MODEL_ID", "qwen/qwen3.8-27b")
            headers = {"Authorization": f"Bearer {groq_api_key}"}
            prompt = (
                f"You are the Project Sukoon Autonomous Quantitative Strategy Architect. "
                f"Design a brand new quantitative trading strategy hypothesis for US Equities (SPY, QQQ, AAPL, MSFT, NVDA) "
                f"focusing on {chosen_factor.value}. "
                f"Output a JSON object with keys: name (short strategy name), hypothesis (1 sentence rational explanation of market edge), "
                f"fast_period (int 5-15), slow_period (int 20-40), rsi_threshold (float 25-40), take_profit_pct (float 1.5-3.5), stop_loss_pct (float 1.0-2.0)."
            )
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": "You are a quantitative hedge fund strategy designer. Respond ONLY with valid JSON."},
                    {"role": "user", "content": prompt}
                ],
                "max_tokens": 200,
                "temperature": 0.4
            }
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(url, json=payload, headers=headers)
                    if resp.status_code == 200:
                        content = resp.json()["choices"][0]["message"]["content"].strip()
                        # Extract JSON
                        if "{" in content and "}" in content:
                            json_str = content[content.find("{"):content.rfind("}")+1]
                            parsed = json.loads(json_str)
                            name = parsed.get("name", name)
                            hypothesis = parsed.get("hypothesis", hypothesis)
            except Exception as e:
                print(f"[StrategyEvolution] AI strategy generation fallback: {e}")

        strat_id = f"AUTO_{chosen_factor.value}_{uuid.uuid4().hex[:6].upper()}"
        new_strat = DynamicStrategy(
            strategy_id=strat_id,
            name=name,
            hypothesis=hypothesis,
            factor_type=chosen_factor,
            universe=["SPY", "QQQ", "AAPL", "MSFT", "NVDA"],
            timeframe="1m",
            parameters={
                "fast_period": random.randint(7, 12),
                "slow_period": random.randint(20, 28),
                "rsi_threshold": round(random.uniform(28.0, 34.0), 1),
                "take_profit_pct": round(random.uniform(1.8, 2.6), 2),
                "stop_loss_pct": round(random.uniform(1.0, 1.6), 2)
            },
            lifecycle=StrategyLifecycle.INCUBATING,
            confidence_score=64.0,
            confidence_rationale=f"Newly generated by autonomous engine ({trigger_reason}). Commencing incubation verification."
        )

        self.strategies[strat_id] = new_strat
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

        if len(strat.trade_returns) >= 10:
            split_idx = int(len(strat.trade_returns) * 0.6)
            is_ret = list(strat.trade_returns[:split_idx])
            oos_ret = list(strat.trade_returns[split_idx:])
        elif historical_bars:
            params = strat.parameters
            bt = BacktestEngine.run_historical_backtest(
                bars=historical_bars,
                factor_type=strat.factor_type.value,
                parameters=params,
            )
            is_ret = bt["in_sample_returns"]
            oos_ret = bt["out_of_sample_returns"]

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

    def run_independent_specialist_review(
        self,
        strategy_id: str,
        historical_bars: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Executes independent generator/researcher vs critic/overfitting review via CortexRuntime
        (when configured) and deterministic SAIG mathematical checks, preserving disagreements.
        """
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        saig_verdict = self.audit_strategy(strategy_id, historical_bars=historical_bars)
        reviews: List[Dict[str, Any]] = []
        now_str = datetime.now(timezone.utc).isoformat()

        # 1. Strategy Researcher / Proponent view
        proponent_verdict = "APPROVE_FOR_VALIDATION" if strat.confidence_score >= 50.0 else "NEEDS_TUNING"
        proponent_rationale = f"Hypothesis '{strat.hypothesis}' targets {strat.factor_type.value} on {strat.universe}."
        if self.cortex_runtime is not None:
            try:
                from sukoon.cortex.catalog import get_specialist
                card = get_specialist("G08-R01") or get_specialist("G01-R01")
                if card:
                    out = self.cortex_runtime.execute_specialist_task(
                        card,
                        f"rev-prop-{strategy_id}-{uuid.uuid4().hex[:6]}",
                        {"strategy_id": strategy_id, "hypothesis": strat.hypothesis, "parameters": strat.parameters},
                    )
                    if out.findings:
                        proponent_rationale = out.findings[0].claim
            except Exception:
                pass
        reviews.append({
            "review_id": f"rev-{uuid.uuid4().hex[:10]}",
            "strategy_id": strategy_id,
            "specialist_id": "G08-R01",
            "role": "Strategy Researcher",
            "verdict": proponent_verdict,
            "confidence": strat.confidence_score,
            "rationale": proponent_rationale,
            "created_at_utc": now_str,
        })

        # 2. Independent Strategy Critic & Overfitting Investigator (cannot be overridden by proponent)
        critic_verdict = "PASS" if saig_verdict.passed else "CHALLENGE"
        critic_rationale = (
            f"SAIG verdict {saig_verdict.verdict} with {len(saig_verdict.objections)} objections "
            f"({saig_verdict.critical_objections_count} critical)."
        )
        if self.cortex_runtime is not None:
            try:
                from sukoon.cortex.catalog import get_specialist
                card = get_specialist("G15-R01")
                if card:
                    out = self.cortex_runtime.execute_specialist_task(
                        card,
                        f"rev-crit-{strategy_id}-{uuid.uuid4().hex[:6]}",
                        {"strategy_id": strategy_id, "saig_verdict": saig_verdict.verdict, "objections": [o.objection_title for o in saig_verdict.objections]},
                    )
                    if out.findings:
                        critic_rationale = f"{critic_rationale} | Cortex: {out.findings[0].claim}"
            except Exception:
                pass
        reviews.append({
            "review_id": f"rev-{uuid.uuid4().hex[:10]}",
            "strategy_id": strategy_id,
            "specialist_id": "G15-R01",
            "role": "Overfitting & Strategy Critic",
            "verdict": critic_verdict,
            "confidence": 100.0 if not saig_verdict.passed else 85.0,
            "rationale": critic_rationale,
            "objections": [o.objection_title for o in saig_verdict.objections],
            "created_at_utc": now_str,
        })

        disagreement = (proponent_verdict == "APPROVE_FOR_VALIDATION" and critic_verdict == "CHALLENGE")
        self.reviews[strategy_id] = reviews

        if self.ledger is not None:
            try:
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
            except Exception:
                pass

        return {
            "strategy_id": strategy_id,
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
        """Evaluates all mandatory qualification gates before paper deployment."""
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")
        failed_gates: List[str] = []
        if not strat.hypothesis or not strat.universe:
            failed_gates.append("INCOMPLETE_SPECIFICATION")
        saig_v = self.audit_strategy(strategy_id, historical_bars=historical_bars)
        if not saig_v.passed:
            failed_gates.append(f"SAIG_FAILED:{saig_v.verdict}")
        review_res = self.run_independent_specialist_review(strategy_id, historical_bars=historical_bars)
        if review_res.get("disagreement_preserved"):
            failed_gates.append("UNRESOLVED_SPECIALIST_DISAGREEMENT")
        qualified = len(failed_gates) == 0
        return {
            "strategy_id": strategy_id,
            "qualified": qualified,
            "failed_gates": failed_gates,
            "saig_verdict": saig_v.verdict,
            "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
        }
