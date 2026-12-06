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
from typing import Any, Dict, List, Literal, Optional

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from sukoon.research.backtest import BacktestEngine, split_chronological_bars
from sukoon.research.saig import SAIGEngine, SAIGVerdict, AdversarialSeverity
from sukoon.research.strategy_interface import normalize_parameters
from sukoon.research.validation import ExperimentRegistry, ValidationEngine


class StrategyProposal(BaseModel):
    """Strict validated proposal schema for candidate generation."""
    strategy_id: str = Field(..., min_length=3, max_length=80)
    version: str = Field(default="1.0.0", min_length=1)
    name: str = Field(..., min_length=3, max_length=120)
    hypothesis: str = Field(..., min_length=10, max_length=1000)
    factor_type: str
    universe: List[str] = Field(..., min_length=1)
    timeframe: str
    parameters: Dict[str, Any]
    generation_source: Literal["CORTEX_AI", "GROQ_AI", "DETERMINISTIC_TEMPLATE"]
    created_at_utc: str
    ai_rationale: Optional[str] = None
    model_id: Optional[str] = None

    @field_validator("factor_type")
    @classmethod
    def _valid_factor(cls, v: str) -> str:
        allowed = {"MOMENTUM", "MEAN_REVERSION", "VOLATILITY_BREAKOUT", "REGIME_ALPHA"}
        vu = v.upper()
        if vu not in allowed:
            raise ValueError(f"Unknown factor_type '{v}'; expected one of {sorted(allowed)}")
        return vu

    @field_validator("timeframe")
    @classmethod
    def _valid_tf(cls, v: str) -> str:
        from sukoon.data.market_data import ALPACA_TF_MAP
        if v not in ALPACA_TF_MAP:
            raise ValueError(f"Unsupported timeframe '{v}'")
        return v

    @field_validator("universe")
    @classmethod
    def _valid_universe(cls, v: List[str]) -> List[str]:
        import re
        cleaned = []
        for sym in v:
            s = str(sym).upper().strip()
            if not re.match(r"^[A-Z]{1,6}(\.[A-Z]{1,2})?$", s):
                raise ValueError(f"Invalid ticker symbol '{sym}' in universe")
            cleaned.append(s)
        return cleaned

    @model_validator(mode="after")
    def _validate_params(self) -> "StrategyProposal":
        from sukoon.data.symbols import SymbolMaster
        sm = SymbolMaster()
        for sym in self.universe:
            ok, msg = sm.is_tradable(sym)
            if not ok:
                raise ValueError(f"Symbol '{sym}' rejected by SymbolMaster: {msg}")

        allowed_by_family: Dict[str, set[str]] = {
            "MOMENTUM": {"fast_period", "slow_period", "rsi_period", "oversold_threshold", "overbought_threshold", "take_profit_pct", "stop_loss_pct", "atr_period", "atr_multiplier", "max_holding_bars"},
            "MEAN_REVERSION": {"rsi_period", "oversold_threshold", "overbought_threshold", "fast_period", "slow_period", "take_profit_pct", "stop_loss_pct", "atr_period", "atr_multiplier", "max_holding_bars"},
            "VOLATILITY_BREAKOUT": {"atr_period", "atr_multiplier", "fast_period", "slow_period", "rsi_period", "oversold_threshold", "overbought_threshold", "take_profit_pct", "stop_loss_pct", "max_holding_bars"},
            "REGIME_ALPHA": {"fast_period", "slow_period", "rsi_period", "atr_period", "atr_multiplier", "oversold_threshold", "overbought_threshold", "take_profit_pct", "stop_loss_pct", "max_holding_bars"},
        }
        allowed_keys = allowed_by_family.get(self.factor_type, set())
        unknown_keys = set(self.parameters.keys()) - allowed_keys
        if unknown_keys:
            raise ValueError(f"Unknown parameters for {self.factor_type}: {sorted(unknown_keys)}")

        for k, val in self.parameters.items():
            if isinstance(val, (int, float)) and not math.isfinite(float(val)):
                raise ValueError(f"Non-finite parameter '{k}': {val}")
        self.parameters = normalize_parameters(self.parameters)

        if self.parameters["fast_period"] >= self.parameters["slow_period"]:
            raise ValueError("fast_period must be strictly less than slow_period")
        if self.parameters["stop_loss_pct"] >= self.parameters["take_profit_pct"]:
            raise ValueError("stop_loss_pct must be strictly less than take_profit_pct")
        return self


class SpecialistReviewOutput(BaseModel):
    """Strict typed JSON schema for independent AI specialist reviews (no prose keyword parsing)."""
    role: Literal["PROPONENT", "CRITIC"]
    strategy_version: str = Field(..., min_length=1)
    verdict: Literal["APPROVE", "PASS", "CHALLENGE", "NEEDS_REVISION"]
    rationale: str = Field(..., min_length=5, max_length=1500)
    evidence_refs: List[str] = Field(default_factory=list)
    counterevidence: List[str] = Field(default_factory=list)
    uncertainty: str = Field(..., min_length=3)
    limitations: List[str] = Field(default_factory=list)
    model_runtime_id: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1)
    request_id: str = Field(..., min_length=4)
    timestamp_utc: str = Field(..., min_length=8)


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
        # Convex backend: load strategy lifecycle state from durable Convex store.
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
            rows = self.ledger.convex.list_strategy_lifecycles()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"])
                    self.strategies[payload["strategy_id"]] = self._deserialize_strategy(payload)
                except Exception as exc:
                    raise RuntimeError(
                        f"Corrupt persisted Convex strategy lifecycle {row.get('strategy_id')}: {exc}"
                    ) from exc
            return
        # SQLite backend.
        conn = self.ledger._get_connection()
        try:
            rows = conn.execute("SELECT strategy_id, payload_json FROM strategy_lifecycle_state").fetchall()
            for r in rows:
                try:
                    payload = json.loads(r[1])
                    self.strategies[payload["strategy_id"]] = self._deserialize_strategy(payload)
                except Exception as exc:
                    raise RuntimeError(f"Corrupt persisted SQLite strategy lifecycle {r[0]}: {exc}") from exc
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
            now_str = datetime.now(timezone.utc).isoformat()
            # Convex backend: upsert each strategy lifecycle record.
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                for s in self.strategies.values():
                    try:
                        self.ledger.convex.upsert_strategy_lifecycle(
                            strategy_id=s.strategy_id,
                            lifecycle=s.lifecycle.value,
                            payload_json=json.dumps(asdict(s), sort_keys=True),
                            updated_at_utc=now_str,
                        )
                    except Exception as e:
                        print(f"[StrategyEvolution] Warning: Convex upsert lifecycle failed for {s.strategy_id}: {e}")
            else:
                try:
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

        # Deterministic parameter schema validation via StrategyProposal
        proposal = StrategyProposal(
            strategy_id=f"AUTO_{chosen_factor.value}_{uuid.uuid4().hex[:6].upper()}",
            version="1.0.0",
            name=name,
            hypothesis=hypothesis,
            factor_type=chosen_factor.value,
            universe=universe,
            timeframe=timeframe,
            parameters=raw_params,
            generation_source=gen_source,
            created_at_utc=datetime.now(timezone.utc).isoformat(),
            ai_rationale=hypothesis if gen_source != "DETERMINISTIC_TEMPLATE" else None,
        )
        # Keep deterministic templates in research-only lifecycle (non-runnable)
        init_lifecycle = (
            StrategyLifecycle.RESEARCH
            if proposal.generation_source == "DETERMINISTIC_TEMPLATE"
            else StrategyLifecycle.GENERATED
        )
        new_strat = DynamicStrategy(
            strategy_id=proposal.strategy_id,
            name=proposal.name,
            hypothesis=proposal.hypothesis,
            factor_type=StrategyFactor(proposal.factor_type),
            universe=proposal.universe,
            timeframe=proposal.timeframe,
            parameters=proposal.parameters,
            lifecycle=init_lifecycle,
            confidence_score=50.0,
            version=proposal.version,
            generation_source=proposal.generation_source,
            confidence_rationale=f"Proposal ({proposal.generation_source}) via {trigger_reason}. Awaiting validation & qualification.",
        )

        self.strategies[proposal.strategy_id] = new_strat
        exp_id = self.experiment_registry.compute_experiment_id(
            strategy_id=proposal.strategy_id,
            strategy_version=proposal.version,
            strategy_family=proposal.factor_type,
            parameters=proposal.parameters,
            eval_config="hypothesis_generation",
        )
        self.experiment_registry.record_trial(
            experiment_id=exp_id,
            strategy_id=proposal.strategy_id,
            strategy_family=proposal.factor_type,
            symbol_universe=proposal.universe,
            parameters=proposal.parameters,
            sample_count=0,
            observed_sharpe=0.0,
            deflated_sharpe_p_value=-1.0,
            passed_validation=False,
            outcome=f"PROPOSAL_{proposal.generation_source}",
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
            strat.update_portfolio_metrics(bt["periodic_returns"], backtest_config_hash=bt["backtest_config_hash"])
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
        """Returns local/incubating strategies only. PAPER_ACTIVE requires a verified ledger deployment."""
        eligible = [
            s for s in self.strategies.values()
            if s.lifecycle in (
                StrategyLifecycle.CONFIDENT_ACTIVE,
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

        rt = self.cortex_runtime
        can_run = rt is not None and (getattr(rt, "is_available", False) or getattr(rt, "is_test_mock", False))
        if not can_run:
            self._persist_failed_review(strategy_id, "CORTEX_UNAVAILABLE", now_str)
            return {
                "strategy_id": strategy_id,
                "review_status": "REVIEW_BLOCKED",
                "blocked": True,
                "is_mock_only": False,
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

        is_mock_only = (
            getattr(rt, "is_test_mock", False)
            or prop_out.model_runtime_id == "MOCK_ONLY"
            or crit_out.model_runtime_id == "MOCK_ONLY"
        )

        def _parse_typed_review(out: Any, expected_role: str, req_id: str) -> SpecialistReviewOutput:
            if is_mock_only:
                default_verdict = "APPROVE" if expected_role == "PROPONENT" else ("PASS" if saig_verdict.passed else "CHALLENGE")
                return SpecialistReviewOutput(
                    role=expected_role,  # type: ignore[arg-type]
                    strategy_version=strat.version,
                    verdict=default_verdict,  # type: ignore[arg-type]
                    rationale=out.findings[0].claim,
                    evidence_refs=list(out.evidence_refs),
                    counterevidence=[],
                    uncertainty=out.uncertainty.description,
                    limitations=list(out.limitations),
                    model_runtime_id="MOCK_ONLY",
                    model_id=str(out.model_id or "mock"),
                    request_id=req_id,
                    timestamp_utc=now_str,
                )
            raw_text = out.findings[0].claim.strip()
            if "{" not in raw_text or "}" not in raw_text:
                raise ValueError(f"{expected_role} response is not JSON")
            parsed = json.loads(raw_text[raw_text.find("{") : raw_text.rfind("}") + 1])
            parsed.setdefault("role", expected_role)
            parsed.setdefault("strategy_version", strat.version)
            parsed.setdefault("model_runtime_id", out.model_runtime_id or "live")
            parsed.setdefault("model_id", out.model_id or "unknown")
            parsed.setdefault("request_id", req_id)
            parsed.setdefault("timestamp_utc", now_str)
            obj = SpecialistReviewOutput.model_validate(parsed)
            if obj.role != expected_role:
                raise ValueError(f"Role mismatch: expected {expected_role}, got {obj.role}")
            return obj

        try:
            prop_typed = _parse_typed_review(prop_out, "PROPONENT", f"rev-prop-{strategy_id}")
            crit_typed = _parse_typed_review(crit_out, "CRITIC", f"rev-crit-{strategy_id}")
        except Exception as exc:
            self._persist_failed_review(strategy_id, f"SCHEMA_PARSE_ERROR:{exc}", now_str)
            return {
                "strategy_id": strategy_id,
                "review_status": "REVIEW_BLOCKED",
                "blocked": True,
                "is_mock_only": is_mock_only,
                "blocking_reason": f"Malformed or invalid specialist review schema: {exc}",
                "reviews": [],
                "disagreement_preserved": False,
                "saig_verdict": saig_verdict.verdict,
                "saig_passed": saig_verdict.passed,
            }

        reviews = [
            {
                "review_id": f"rev-{uuid.uuid4().hex[:10]}",
                "strategy_id": strategy_id,
                "specialist_id": prop_card.role_id,
                **prop_typed.model_dump(),
            },
            {
                "review_id": f"rev-{uuid.uuid4().hex[:10]}",
                "strategy_id": strategy_id,
                "specialist_id": crit_card.role_id,
                **crit_typed.model_dump(),
            },
        ]

        disagreement = (prop_typed.verdict == "APPROVE" and crit_typed.verdict == "CHALLENGE")
        self.reviews[strategy_id] = reviews

        if self.ledger is not None:
            # Convex backend: fail closed if review persistence fails.
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                convex_reviews = []
                for rv in reviews:
                    item: Dict[str, Any] = {
                        "review_id": rv["review_id"],
                        "strategy_id": strategy_id,
                        "strategy_version": strat.version,
                        "specialist_id": rv["specialist_id"],
                        "role": str(rv.get("role", "SPECIALIST")),
                        "verdict": rv["verdict"],
                        "confidence": float(strat.confidence_score),
                        "payload_json": json.dumps(rv, sort_keys=True),
                        "created_at_utc": now_str,
                    }
                    if rv.get("model_runtime_id"):
                        item["model_runtime_id"] = str(rv["model_runtime_id"])
                    if rv.get("model_id"):
                        item["model_id"] = str(rv["model_id"])
                    if rv.get("request_id"):
                        item["request_id"] = str(rv["request_id"])
                    convex_reviews.append(item)
                self.ledger.convex.save_strategy_reviews(convex_reviews)
            else:
                with self.ledger.begin_immediate() as conn:
                    for rv in reviews:
                        conn.execute(
                            """
                            INSERT INTO strategy_reviews (
                                review_id, strategy_id, specialist_id, verdict, confidence, payload_json, created_at_utc
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (rv["review_id"], strategy_id, rv["specialist_id"], rv["verdict"], float(strat.confidence_score), json.dumps(rv, sort_keys=True), now_str),
                        )

        return {
            "strategy_id": strategy_id,
            "review_status": "MOCK_ONLY" if is_mock_only else "COMPLETED",
            "blocked": False,
            "is_mock_only": is_mock_only,
            "reviews": reviews,
            "disagreement_preserved": disagreement,
            "saig_verdict": saig_verdict.verdict,
            "saig_passed": saig_verdict.passed,
        }

    def _persist_failed_review(self, strategy_id: str, reason: str, now_str: str) -> None:
        if self.ledger is None:
            return
        review_id = f"rev-fail-{uuid.uuid4().hex[:10]}"
        payload = json.dumps({"reason": reason}, sort_keys=True)
        # Convex backend.
        if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
            strat = self.strategies.get(strategy_id)
            try:
                self.ledger.convex.save_strategy_reviews([{
                    "review_id": review_id,
                    "strategy_id": strategy_id,
                    "strategy_version": strat.version if strat else "unknown",
                    "specialist_id": "SYSTEM",
                    "role": "SYSTEM",
                    "verdict": "REVIEW_BLOCKED",
                    "confidence": 0.0,
                    "payload_json": payload,
                    "created_at_utc": now_str,
                }])
            except Exception:
                pass
            return
        # SQLite backend.
        try:
            with self.ledger.begin_immediate() as conn:
                conn.execute(
                    """
                    INSERT INTO strategy_reviews (
                        review_id, strategy_id, specialist_id, verdict, confidence, payload_json, created_at_utc
                    ) VALUES (?, ?, 'SYSTEM', 'REVIEW_BLOCKED', 0.0, ?, ?)
                    """,
                    (review_id, strategy_id, payload, now_str),
                )
        except Exception:
            pass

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
                if getattr(self.ledger, "backend_type", "sqlite") != "convex":
                    with self.ledger.begin_immediate() as conn:
                        conn.execute(
                            "INSERT INTO strategy_competitions (competition_id, payload_json, created_at_utc) VALUES (?, ?, ?)",
                            (comp["competition_id"], json.dumps(comp, sort_keys=True), comp["evaluated_at_utc"]),
                        )
            except Exception:
                pass
        return comp

    @staticmethod
    def _iso_to_epoch_ms(ts_str: str) -> int:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)

    @staticmethod
    def _timeframe_ms(timeframe: str) -> int:
        tf = str(timeframe or "").strip().lower()
        mapping = {
            "1min": 60_000,
            "5min": 300_000,
            "15min": 900_000,
            "30min": 1_800_000,
            "1hour": 3_600_000,
            "1h": 3_600_000,
            "1day": 86_400_000,
            "1d": 86_400_000,
        }
        return mapping.get(tf, 86_400_000)

    def _build_server_cscv_matrix(
        self,
        strat: "DynamicStrategy",
        dev_bars: List[Dict[str, Any]],
        ann_factor: float,
        n_blocks: int = 8,
        min_candidates: int = 20,
    ) -> Tuple[Dict[str, List[List[float]]], List[Dict[str, Any]]]:
        """
        Builds a deterministic >=20-candidate x 8-block CSCV return matrix strictly from
        persisted development-only candidate trials in `experiment_registry` (including the
        selected candidate), evaluated on `dev_bars` only (never holdout bars or client payloads).
        Returns empty ({}, []) if fewer than `min_candidates` persisted trials exist.
        """
        if len(dev_bars) < max(40, n_blocks * 4):
            return {}, []

        persisted_trials = self.experiment_registry.list_candidate_trials(strat.strategy_id, limit=200)
        selected_norm = normalize_parameters(strat.parameters)
        candidates_by_key: Dict[str, Dict[str, Any]] = {}
        selected_key = json.dumps(selected_norm, sort_keys=True)
        candidates_by_key[selected_key] = selected_norm

        for tr in persisted_trials:
            try:
                norm_p = normalize_parameters(tr["params"])
            except Exception:
                continue
            key = json.dumps(norm_p, sort_keys=True)
            if key not in candidates_by_key:
                candidates_by_key[key] = norm_p

        if len(candidates_by_key) < min_candidates:
            return {}, []

        candidates = list(candidates_by_key.values())

        raw_runs: List[Tuple[List[str], List[float]]] = []
        common_ts_set: Optional[set[str]] = None

        for cand_params in candidates:
            bt = BacktestEngine.run_historical_backtest(
                bars=dev_bars,
                factor_type=strat.factor_type.value,
                parameters=cand_params,
                annualization_factor=ann_factor,
            )
            rets = list(bt.get("periodic_returns") or [])
            eq_curve = list(bt.get("equity_curve") or [])
            cand_ts = [str(pt.get("timestamp_utc", "")) for pt in eq_curve]
            if len(rets) < n_blocks * 2 or len(cand_ts) != len(rets):
                return {}, []
            ts_set = set(cand_ts)
            common_ts_set = ts_set if common_ts_set is None else (common_ts_set & ts_set)
            raw_runs.append((cand_ts, rets))

        if not common_ts_set or len(common_ts_set) < n_blocks * 2:
            return {}, []

        # Preserve chronological order from the first candidate's timestamps intersected across all candidates
        ref_timestamps = [ts for ts in raw_runs[0][0] if ts in common_ts_set]
        if len(ref_timestamps) < n_blocks * 2:
            return {}, []

        matrix: Dict[str, List[List[float]]] = {}
        block_metadata: List[Dict[str, Any]] = []
        base_sz, rem = divmod(len(ref_timestamps), n_blocks)

        for idx, (cand_ts, rets) in enumerate(raw_runs):
            ts_to_ret = dict(zip(cand_ts, rets))
            aligned_rets = [ts_to_ret[ts] for ts in ref_timestamps]
            blocks: List[List[float]] = []
            offset = 0
            for b in range(n_blocks):
                sz = base_sz + (1 if b < rem else 0)
                blocks.append(aligned_rets[offset : offset + sz])
                if idx == 0:
                    block_metadata.append({
                        "block_index": b,
                        "count": sz,
                        "start_utc": ref_timestamps[offset],
                        "end_utc": ref_timestamps[offset + sz - 1],
                    })
                offset += sz
            matrix[f"cand_{idx:02d}"] = blocks
        return matrix, block_metadata

    def evaluate_paper_qualification(
        self,
        strategy_id: str,
        historical_bars: Optional[List[Dict[str, Any]]] = None,
        market_volatility: Optional[List[float]] = None,
        code_version: Optional[str] = None,
        dataset_manifest_id: str = "",
        bars_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        candidate_block_matrix: Optional[Dict[str, List[List[float]]]] = None,
        benchmark_bars: Optional[List[Dict[str, Any]]] = None,
        embargo_bars: int = 5,
    ) -> Dict[str, Any]:
        """
        Evaluates all mandatory qualification gates on frozen holdout data and persists a
        reproducible QualificationRecord. Rejects MOCK_ONLY reviews, missing regimes,
        multi-asset omissions, overlapping holdout reuse, and holdout leakage into SAIG/AI reviews.
        """
        import hashlib
        from sukoon.core.convex_store import get_runtime_build_sha
        from sukoon.orders.fill_simulator import FILL_MODEL_VERSION
        from sukoon.research.strategy_interface import annualization_for_timeframe

        resolved_code_version = (code_version or "").strip() or get_runtime_build_sha()

        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")

        gates: Dict[str, Dict[str, Any]] = {}
        failed_gates: List[str] = []

        # 1. Specification, timeframe annualization, & canonical parameter hash
        try:
            ann_factor = annualization_for_timeframe(strat.timeframe)
            norm_params = normalize_parameters(strat.parameters)
            param_hash = hashlib.sha256(json.dumps(norm_params, sort_keys=True).encode("utf-8")).hexdigest()[:16]
            spec_ok = bool(strat.hypothesis and strat.universe and strat.timeframe)
        except Exception:
            ann_factor = 252.0
            norm_params = dict(strat.parameters)
            param_hash = "invalid"
            spec_ok = False
        gates["complete_specification"] = {
            "passed": spec_ok,
            "parameter_hash": param_hash,
            "timeframe": strat.timeframe,
            "annualization_factor": ann_factor,
        }
        if not spec_ok:
            failed_gates.append("INCOMPLETE_SPECIFICATION")

        # 2. Chronological 3-way split & pre-evaluation holdout reservation (NEVER substitute full historical_bars)
        bt_cfg_hash = strat.backtest_config_hash or "no_backtest"
        windows_meta: Dict[str, Any] = {}
        holdout_bars: List[Dict[str, Any]] = []
        dev_bars: List[Dict[str, Any]] = []
        holdout_by_sym: Dict[str, List[Dict[str, Any]]] = {}
        holdout_ret: List[float] = []
        holdout_eq_ts: List[str] = []
        eq_len = 0
        holdout_trades = 0
        ev_status = "INSUFFICIENT_EVIDENCE"
        insufficient_reason = "No historical bars provided"
        holdout_pre_blocked = False
        holdout_reservation_id = f"res-{uuid.uuid4().hex[:12]}"
        holdout_key = ""
        embargo_ms = max(0, int(embargo_bars)) * self._timeframe_ms(strat.timeframe)
        now_reserve_utc = datetime.now(timezone.utc).isoformat()

        if bars_by_symbol is not None:
            missing_syms = [s for s in strat.universe if not bars_by_symbol.get(s)]
            if missing_syms:
                insufficient_reason = f"Missing bars for universe symbols: {missing_syms}"
            else:
                dev_by_sym: Dict[str, List[Dict[str, Any]]] = {}
                for sym in strat.universe:
                    sp = split_chronological_bars(bars_by_symbol[sym])
                    holdout_by_sym[sym] = sp["holdout"]
                    dev_by_sym[sym] = sp["train"] + sp["validation"]
                    if not windows_meta:
                        windows_meta = sp["windows"]
                primary_sym = strat.universe[0]
                holdout_bars = holdout_by_sym[primary_sym]
                dev_bars = dev_by_sym[primary_sym]
                if min(len(v) for v in holdout_by_sym.values()) < 25:
                    insufficient_reason = "Holdout slice has < 25 bars for one or more universe symbols"
        elif len(strat.universe) > 1:
            insufficient_reason = f"Multi-asset strategy ({strat.universe}) requires bars_by_symbol for all symbols"
        elif historical_bars:
            splits = split_chronological_bars(historical_bars)
            windows_meta = splits["windows"]
            holdout_bars = splits["holdout"]
            dev_bars = splits["train"] + splits["validation"]
            if len(holdout_bars) < 25:
                insufficient_reason = f"Holdout slice has {len(holdout_bars)} bars (minimum 25 required); refusing training/validation fallback"

        holdout_win_pre = windows_meta.get("holdout", {})
        if (
            self.ledger is not None
            and holdout_win_pre.get("start_utc")
            and holdout_win_pre.get("end_utc")
            and len(holdout_bars) >= 25
        ):
            new_start_str = str(holdout_win_pre["start_utc"])
            new_end_str = str(holdout_win_pre["end_utc"])
            new_start_ms = self._iso_to_epoch_ms(new_start_str)
            new_end_ms = self._iso_to_epoch_ms(new_end_str)
            holdout_key = f"{strategy_id}:{new_start_str}:{new_end_str}"
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                resv = self.ledger.convex.reserve_holdout(
                    holdout_key=holdout_key,
                    reservation_id=holdout_reservation_id,
                    strategy_id=strategy_id,
                    strategy_version=strat.version,
                    parameter_hash=param_hash,
                    dataset_manifest_id=dataset_manifest_id,
                    start_epoch_ms=new_start_ms,
                    end_epoch_ms=new_end_ms,
                    embargo_ms=embargo_ms,
                    reserved_at_utc=now_reserve_utc,
                )
                if resv.get("conflict"):
                    holdout_pre_blocked = True
                    insufficient_reason = str(resv.get("reason", "HOLDOUT_ALREADY_CONSUMED"))
            else:
                conn = self.ledger._get_connection()
                try:
                    ch_rows = conn.execute(
                        "SELECT holdout_key FROM consumed_holdouts WHERE strategy_id = ?",
                        (strategy_id,),
                    ).fetchall()
                    for r in ch_rows:
                        rk = str(r[0])
                        if rk == holdout_key:
                            holdout_pre_blocked = True
                            break
                        prefix = f"{strategy_id}:"
                        if rk.startswith(prefix):
                            rest = rk[len(prefix):]
                            sep_idx = rest.find("Z:")
                            if sep_idx != -1:
                                ex_start, ex_end = rest[: sep_idx + 1], rest[sep_idx + 2 :]
                            else:
                                plus_idx = rest.find("+00:00:")
                                if plus_idx != -1:
                                    ex_start, ex_end = rest[: plus_idx + 6], rest[plus_idx + 7 :]
                                else:
                                    parts = rest.split(":", 1)
                                    ex_start, ex_end = (parts[0], parts[1]) if len(parts) == 2 else ("", "")
                            if ex_start and ex_end:
                                try:
                                    ex_s_ms = self._iso_to_epoch_ms(ex_start)
                                    ex_e_ms = self._iso_to_epoch_ms(ex_end)
                                    if ex_s_ms <= new_end_ms + embargo_ms and new_start_ms <= ex_e_ms + embargo_ms:
                                        holdout_pre_blocked = True
                                        break
                                except Exception:
                                    if ex_start <= new_end_str and new_start_str <= ex_end:
                                        holdout_pre_blocked = True
                                        break
                finally:
                    if getattr(self.ledger, "_shared_conn", None) is None:
                        conn.close()
            if holdout_pre_blocked:
                failed_gates.append("HOLDOUT_ALREADY_CONSUMED")

        if not holdout_pre_blocked and len(holdout_bars) >= 25:
            if bars_by_symbol is not None and holdout_by_sym:
                bt_holdout = BacktestEngine.run_multi_asset_backtest(
                    bars_by_symbol=holdout_by_sym,
                    universe=list(strat.universe),
                    timeframe=strat.timeframe,
                    factor_type=strat.factor_type.value,
                    parameters=norm_params,
                )
                bt_cfg_hash = bt_holdout.get("backtest_config_hash", bt_cfg_hash)
                strat.backtest_config_hash = bt_cfg_hash
                holdout_ret = bt_holdout["periodic_returns"]
                holdout_eq_ts = [str(pt.get("timestamp_utc", "")) for pt in bt_holdout["equity_curve"]]
                eq_len = len(bt_holdout["equity_curve"])
                holdout_trades = bt_holdout["metrics"].total_trades
                ev_status = bt_holdout["metrics"].evidence_status
                if eq_len < 15 or ev_status != "SUFFICIENT_EVIDENCE":
                    insufficient_reason = f"Holdout equity points ({eq_len}) or status ({ev_status}) insufficient"
                else:
                    insufficient_reason = ""
            elif historical_bars:
                bt_holdout = BacktestEngine.run_historical_backtest(
                    bars=holdout_bars,
                    factor_type=strat.factor_type.value,
                    parameters=norm_params,
                    annualization_factor=ann_factor,
                )
                bt_cfg_hash = bt_holdout["backtest_config_hash"]
                strat.backtest_config_hash = bt_cfg_hash
                holdout_ret = bt_holdout["periodic_returns"]
                holdout_eq_ts = [str(pt.get("timestamp_utc", "")) for pt in bt_holdout["equity_curve"]]
                eq_len = len(bt_holdout["equity_curve"])
                holdout_trades = bt_holdout["metrics"].total_trades
                ev_status = bt_holdout["metrics"].evidence_status
                if eq_len < 15 or ev_status != "SUFFICIENT_EVIDENCE":
                    insufficient_reason = f"Holdout equity points ({eq_len}) or status ({ev_status}) insufficient"
                else:
                    insufficient_reason = ""

        eq_ok = (len(holdout_bars) >= 25 and eq_len >= 15 and ev_status == "SUFFICIENT_EVIDENCE")
        holdout_win = windows_meta.get("holdout", {})
        gates["holdout_equity_and_sample_size"] = {
            "passed": eq_ok,
            "status": "PASS" if eq_ok else "INSUFFICIENT_EVIDENCE",
            "reason": insufficient_reason,
            "equity_points": eq_len,
            "holdout_trades": holdout_trades,
            "holdout_start_utc": holdout_win.get("start_utc", ""),
            "holdout_end_utc": holdout_win.get("end_utc", ""),
            "holdout_count": holdout_win.get("count", len(holdout_bars)),
            "evidence_status": ev_status,
            "windows": windows_meta,
        }
        if not eq_ok:
            failed_gates.append("INSUFFICIENT_HOLDOUT_EVIDENCE")

        # 3. Independent market-volatility regime robustness (UTC-aligned rolling realized vol from benchmark)
        aligned_market_vol = market_volatility
        if benchmark_bars and holdout_eq_ts:
            ordered_bench = sorted(benchmark_bars, key=lambda b: b.get("timestamp_utc", ""))
            bench_rets: List[Tuple[str, float]] = []
            for idx in range(1, len(ordered_bench)):
                c_prev = float(ordered_bench[idx - 1]["close"])
                c_curr = float(ordered_bench[idx]["close"])
                if c_prev > 0 and c_curr > 0:
                    bench_rets.append((str(ordered_bench[idx].get("timestamp_utc", "")), (c_curr - c_prev) / c_prev))
            vol_by_ts: Dict[str, float] = {}
            win_len = 10
            for idx in range(len(bench_rets)):
                ts_k = bench_rets[idx][0]
                window_vals = [r for _, r in bench_rets[max(0, idx - win_len + 1) : idx + 1]]
                if len(window_vals) >= 2:
                    mean_v = sum(window_vals) / len(window_vals)
                    var_v = sum((x - mean_v) ** 2 for x in window_vals) / (len(window_vals) - 1)
                    vol_by_ts[ts_k] = math.sqrt(max(0.0, var_v))
                else:
                    vol_by_ts[ts_k] = abs(bench_rets[idx][1])
            if all(ts_pt in vol_by_ts for ts_pt in holdout_eq_ts):
                aligned_market_vol = [vol_by_ts[ts_pt] for ts_pt in holdout_eq_ts]
            else:
                aligned_market_vol = None
        rob = ValidationEngine.evaluate_regime_robustness(holdout_ret, market_volatility=aligned_market_vol)
        gates["regime_robustness"] = rob
        if not rob.get("is_valid"):
            failed_gates.append(f"REGIME_ROBUSTNESS:{rob.get('status')}")

        # 3b. Mandatory server-side CSCV/PBO multiple-testing gate (train/val only, ignores client matrices)
        server_matrix, block_metadata = self._build_server_cscv_matrix(strat, dev_bars, ann_factor, n_blocks=8, min_candidates=20)
        pbo_res = ValidationEngine.evaluate_cscv_pbo(server_matrix, n_splits=8, min_candidates=20, max_pbo=0.20)
        pbo_res["block_metadata"] = block_metadata
        gates["cscv_pbo"] = pbo_res
        if not pbo_res.get("is_valid"):
            failed_gates.append(f"CSCV_PBO_FAILED:{pbo_res.get('status')}")

        # 4. SAIG deterministic mathematical & cost validation (dev-only: NEVER leak raw holdout bars!)
        saig_v = self.audit_strategy(strategy_id, historical_bars=dev_bars if len(dev_bars) >= 25 else None)
        gates["saig_validation"] = {"passed": saig_v.passed, "verdict": saig_v.verdict}
        if not saig_v.passed:
            failed_gates.append(f"SAIG_FAILED:{saig_v.verdict}")

        # 5. Binding typed AI specialist review (dev-only: NEVER leak raw holdout bars!)
        review_res = self.run_independent_specialist_review(strategy_id, historical_bars=dev_bars if len(dev_bars) >= 25 else None)
        reviews_list = review_res.get("reviews", [])
        prop_rev = next((r for r in reviews_list if r.get("role") == "PROPONENT"), None)
        crit_rev = next((r for r in reviews_list if r.get("role") == "CRITIC"), None)
        prop_verdict = prop_rev.get("verdict") if prop_rev else None
        crit_verdict = crit_rev.get("verdict") if crit_rev else None

        rev_reasons: List[str] = []
        if review_res.get("is_mock_only"):
            rev_reasons.append("MOCK_ONLY_REVIEW_REJECTED")
        if review_res.get("blocked") or review_res.get("review_status") != "COMPLETED":
            rev_reasons.append("AI_REVIEW_BLOCKED")
        if prop_verdict != "APPROVE":
            rev_reasons.append(f"PROPONENT_VERDICT_INVALID:{prop_verdict}")
        if crit_verdict != "PASS":
            rev_reasons.append(f"CRITIC_VERDICT_INVALID:{crit_verdict}")

        rev_ok = len(rev_reasons) == 0
        gates["independent_ai_review"] = {
            "passed": rev_ok,
            "review_status": review_res.get("review_status"),
            "is_mock_only": review_res.get("is_mock_only", False),
            "proponent_verdict": prop_verdict,
            "critic_verdict": crit_verdict,
            "rejection_reasons": rev_reasons,
            "reviews": reviews_list,
        }
        failed_gates.extend(rev_reasons)

        exp_id = self.experiment_registry.compute_experiment_id(
            strategy_id=strategy_id,
            strategy_version=strat.version,
            strategy_family=strat.factor_type.value,
            parameters=norm_params,
            eval_config=bt_cfg_hash,
            universe=list(strat.universe),
            timeframe=strat.timeframe,
            data_hash=dataset_manifest_id,
            fill_model_version=FILL_MODEL_VERSION,
            code_revision=resolved_code_version,
        )
        qualified = len(failed_gates) == 0
        decision = "PASS" if qualified else "FAIL"
        now_str = datetime.now(timezone.utc).isoformat()
        attempt_id = f"att-{uuid.uuid4().hex[:12]}"
        qual_id = f"qual-{hashlib.sha256(f'{strategy_id}|{strat.version}|{param_hash}|{exp_id}|{bt_cfg_hash}|{resolved_code_version}|{attempt_id}'.encode()).hexdigest()[:12]}"

        record = {
            "qualification_id": qual_id,
            "attempt_id": attempt_id,
            "strategy_id": strategy_id,
            "strategy_version": strat.version,
            "factor_type": strat.factor_type.value,
            "universe": list(strat.universe),
            "timeframe": strat.timeframe,
            "parameter_hash": param_hash,
            "experiment_id": exp_id,
            "dataset_manifest_id": dataset_manifest_id,
            "backtest_config_hash": bt_cfg_hash,
            "code_version": resolved_code_version,
            "review_ids": [r.get("review_id") for r in reviews_list],
            "gates": gates,
            "gate_definitions": {
                "complete_specification": "Normalized family-specific parameters, valid symbols, supported timeframe.",
                "holdout_equity_and_sample_size": "Strict 20% chronological holdout (>=25 bars, >=15 equity points) using marked-to-market periodic returns.",
                "regime_robustness": "Prior-only rolling volatility terciles (calm/normal/volatile) checking mean > -0.005 and max drawdown <= 0.15.",
                "saig_validation": "15 deterministic adversarial checks including Walk-Forward Efficiency and Deflated Sharpe Ratio.",
                "independent_ai_review": "Non-mock typed JSON reviews requiring PROPONENT=APPROVE and CRITIC=PASS.",
            },
            "failed_gates": failed_gates,
            "qualified": qualified,
            "decision": decision,
            "evaluated_at_utc": now_str,
        }

        if self.ledger is not None:
            holdout_key = f"{strategy_id}:{holdout_win.get('start_utc', '')}:{holdout_win.get('end_utc', '')}"
            # Convex backend: atomic holdout check + qualification persist via governance mutation.
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                try:
                    result = self.ledger.convex.save_qualification_and_consume_holdout(
                        qualification_id=qual_id,
                        strategy_id=strategy_id,
                        strategy_version=strat.version,
                        parameter_hash=param_hash,
                        experiment_id=exp_id,
                        backtest_config_hash=bt_cfg_hash,
                        code_version=resolved_code_version,
                        decision=decision,
                        payload_json=json.dumps(record, sort_keys=True),
                        evaluated_at_utc=now_str,
                        attempt_id=attempt_id,
                        holdout_key=holdout_key if (holdout_key and not holdout_pre_blocked) else None,
                        reservation_id=holdout_reservation_id if (holdout_key and not holdout_pre_blocked) else None,
                        dataset_manifest_id=dataset_manifest_id if (holdout_key and not holdout_pre_blocked) else None,
                        start_epoch_ms=self._iso_to_epoch_ms(str(holdout_win_pre["start_utc"])) if (holdout_key and not holdout_pre_blocked) else None,
                        end_epoch_ms=self._iso_to_epoch_ms(str(holdout_win_pre["end_utc"])) if (holdout_key and not holdout_pre_blocked) else None,
                    )
                    if result.get("holdout_conflict"):
                        failed_gates.append("HOLDOUT_ALREADY_CONSUMED")
                        qualified = False
                        decision = "FAIL"
                        record["qualified"] = False
                        record["decision"] = "FAIL"
                        record["failed_gates"] = failed_gates
                except Exception as e:
                    failed_gates.append(f"QUALIFICATION_PERSISTENCE_FAILED:{type(e).__name__}")
                    qualified = False
                    decision = "FAIL"
                    record["qualified"] = False
                    record["decision"] = "FAIL"
                    record["failed_gates"] = failed_gates
            else:
                # SQLite backend.
                with self.ledger.begin_immediate() as conn:
                    if holdout_win.get("start_utc") and holdout_win.get("end_utc"):
                        new_start = str(holdout_win["start_utc"])
                        new_end = str(holdout_win["end_utc"])
                        ch_rows = conn.execute(
                            "SELECT holdout_key, parameter_hash, strategy_version FROM consumed_holdouts WHERE strategy_id = ?",
                            (strategy_id,),
                        ).fetchall()
                        overlap_found = False
                        for r in ch_rows:
                            rk = str(r[0])
                            if rk == holdout_key:
                                overlap_found = True
                                break
                            # Parse "<strategy_id>:<start_utc>:<end_utc>" and detect any overlapping date interval
                            prefix = f"{strategy_id}:"
                            if rk.startswith(prefix):
                                rest = rk[len(prefix):]
                                parts = rest.split(":", 1)
                                # Handle ISO timestamps containing ":" by splitting on the known boundary "Z:" or "+00:00:"
                                sep_idx = rest.find("Z:")
                                if sep_idx != -1:
                                    ex_start = rest[: sep_idx + 1]
                                    ex_end = rest[sep_idx + 2 :]
                                else:
                                    plus_idx = rest.find("+00:00:")
                                    if plus_idx != -1:
                                        ex_start = rest[: plus_idx + 6]
                                        ex_end = rest[plus_idx + 7 :]
                                    elif len(parts) == 2:
                                        ex_start, ex_end = parts
                                    else:
                                        ex_start, ex_end = "", ""
                                if ex_start and ex_end and ex_start <= new_end and new_start <= ex_end:
                                    overlap_found = True
                                    break
                        if overlap_found:
                            failed_gates.append("HOLDOUT_ALREADY_CONSUMED")
                            qualified = False
                            decision = "FAIL"
                            record["qualified"] = False
                            record["decision"] = "FAIL"
                            record["failed_gates"] = failed_gates
                        else:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO consumed_holdouts (holdout_key, strategy_id, strategy_version, parameter_hash, consumed_at_utc)
                                VALUES (?, ?, ?, ?, ?)
                                """,
                                (holdout_key, strategy_id, strat.version, param_hash, now_str),
                            )

                    conn.execute(
                        """
                        INSERT OR REPLACE INTO qualification_records (
                            qualification_id, strategy_id, strategy_version, parameter_hash,
                            experiment_id, backtest_config_hash, code_version, decision, payload_json, evaluated_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (qual_id, strategy_id, strat.version, param_hash, exp_id, bt_cfg_hash, resolved_code_version, decision, json.dumps(record, sort_keys=True), now_str),
                    )
                    conn.execute(
                        """
                        INSERT INTO evaluation_attempts (
                            attempt_id, experiment_id, strategy_id, strategy_version, outcome, payload_json, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (f"att-{uuid.uuid4().hex[:12]}", exp_id, strategy_id, strat.version, decision, json.dumps(record, sort_keys=True), now_str),
                    )

        if qualified and strat.lifecycle != StrategyLifecycle.PAPER_QUALIFICATION:
            if StrategyLifecycle.PAPER_QUALIFICATION in self.ALLOWED_TRANSITIONS.get(strat.lifecycle, set()):
                self.transition_strategy(
                    strategy_id,
                    StrategyLifecycle.PAPER_QUALIFICATION,
                    actor="qualification_gate",
                    reason="All mandatory qualification gates passed",
                    evidence={"qualification_id": qual_id},
                )

        return record

    def deploy_to_paper(
        self,
        strategy_id: str,
        operator: str,
        deploy_env: str,
        readiness_ok: bool,
        durable_storage_ok: bool,
        code_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically deploys a qualified strategy version to paper execution via EventLedger (no permissive defaults)."""
        import hashlib
        from sukoon.core.convex_store import get_runtime_build_sha
        from sukoon.orders.fill_simulator import FILL_MODEL_VERSION
        resolved_code_version = (code_version or "").strip() or get_runtime_build_sha()
        strat = self.strategies.get(strategy_id)
        if not strat:
            raise KeyError(f"Strategy {strategy_id} not found.")
        if strat.lifecycle != StrategyLifecycle.PAPER_QUALIFICATION:
            raise ValueError(f"Cannot deploy {strategy_id}: lifecycle is {strat.lifecycle.value}, must be PAPER_QUALIFICATION.")
        norm_params = normalize_parameters(strat.parameters)
        param_hash = hashlib.sha256(json.dumps(norm_params, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        manifest_id = ""
        qualified_code_version = ""
        if self.ledger is not None:
            # Convex backend: fetch qualification record via governance query.
            if getattr(self.ledger, "backend_type", "sqlite") == "convex" and self.ledger.convex is not None:
                try:
                    q_row = self.ledger.convex.get_qualification_for_deploy(
                        strategy_id=strategy_id,
                        strategy_version=strat.version,
                        parameter_hash=param_hash,
                        code_version=resolved_code_version,
                    )
                    if q_row:
                        manifest_id = json.loads(q_row.get("payload_json", "{}")).get("dataset_manifest_id", "")
                        qualified_code_version = str(q_row.get("code_version", ""))
                except Exception as e:
                    print(f"[StrategyEvolution] Warning: Convex get_qualification_for_deploy failed: {e}")
            else:
                # SQLite backend: require the LATEST attempt for this exact identity to be PASS.
                conn = self.ledger._get_connection()
                try:
                    q_row = conn.execute(
                        "SELECT payload_json, code_version, decision FROM qualification_records "
                        "WHERE strategy_id = ? AND strategy_version = ? AND parameter_hash = ? AND code_version = ? "
                        "ORDER BY evaluated_at_utc DESC, rowid DESC LIMIT 1",
                        (strategy_id, strat.version, param_hash, resolved_code_version),
                    ).fetchone()
                    if q_row:
                        if q_row[2] != "PASS":
                            raise ValueError(
                                f"Latest qualification attempt for {strategy_id} is {q_row[2]}; deployment rejected."
                            )
                        manifest_id = json.loads(q_row[0]).get("dataset_manifest_id", "")
                        qualified_code_version = str(q_row[1] or "")
                finally:
                    if getattr(self.ledger, "_shared_conn", None) is None:
                        conn.close()
        if qualified_code_version and qualified_code_version != resolved_code_version:
            raise ValueError(
                f"QUALIFIED_BUILD_MISMATCH: qualified code_version={qualified_code_version} != runtime build={resolved_code_version}"
            )
        exp_id = self.experiment_registry.compute_experiment_id(
            strategy_id=strategy_id,
            strategy_version=strat.version,
            strategy_family=strat.factor_type.value,
            parameters=norm_params,
            eval_config=strat.backtest_config_hash or "no_backtest",
            universe=list(strat.universe),
            timeframe=strat.timeframe,
            data_hash=manifest_id,
            fill_model_version=FILL_MODEL_VERSION,
            code_revision=resolved_code_version,
        )
        if self.ledger is not None:
            record = self.ledger.deploy_strategy_to_paper(
                strategy_id=strategy_id,
                strategy_version=strat.version,
                parameter_hash=param_hash,
                experiment_id=exp_id,
                code_version=resolved_code_version,
                operator=operator,
                deploy_env=deploy_env,
                readiness_ok=readiness_ok,
                durable_storage_ok=durable_storage_ok,
            )
            strat.lifecycle = StrategyLifecycle.PAPER_ACTIVE
            return record
        raise RuntimeError("Durable ledger required for atomic paper deployment.")

    def suspend_strategy(self, strategy_id: str, reason: str, actor: str = "monitor") -> DynamicStrategy:
        """Suspends a deployed/active strategy and durably marks any active deployments inactive."""
        if self.ledger is not None:
            self.ledger.deactivate_deployments(reason=reason, new_state="SUSPENDED", strategy_id=strategy_id)
        return self.transition_strategy(strategy_id, StrategyLifecycle.SUSPENDED, actor=actor, reason=reason)
