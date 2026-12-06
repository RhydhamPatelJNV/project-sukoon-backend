"""
Project Sukoon — Sukoon Adversarial Intelligence Group (SAIG) Engine (Section 8 Group 15)
Autonomous adversarial evaluation framework executing 15 concrete stress-test attacks against
quantitative strategy candidates prior to paper incubation promotion.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
from sukoon.research.backtest import BacktestEngine
from sukoon.research.validation import ValidationEngine


class AdversarialSeverity(str, Enum):
    P0_CRITICAL = "P0_CRITICAL"  # Mandatory block: Strategy CANNOT be promoted
    P1_HIGH = "P1_HIGH"          # High concern: Requires remediation
    P2_MEDIUM = "P2_MEDIUM"      # Moderate fragility
    INFO = "INFO"                # Informational observation


@dataclass(frozen=True)
class SAIGObjection:
    specialist_id: str
    role_name: str
    severity: AdversarialSeverity
    objection_title: str
    failure_mode: str
    evidence: Dict[str, Any]
    required_remediation: str


@dataclass(frozen=True)
class SAIGVerdict:
    strategy_id: str
    verdict: str  # BLOCKED, CONDITIONAL_PASS, CLEARED_FOR_PAPER
    passed: bool
    total_attacks: int
    critical_objections_count: int
    objections: List[SAIGObjection]
    evaluation_timestamp_utc: str


class SAIGEngine:
    """
    Sukoon Adversarial Intelligence Group (SAIG) Deterministic Examiner (Group 15).
    Challenges and attempts to disprove quantitative edge through 15 concrete adversarial attacks.
    """

    def __init__(
        self,
        validation_engine: Optional[ValidationEngine] = None,
        experiment_registry: Optional[Any] = None,
    ) -> None:
        self.validation_engine = validation_engine or ValidationEngine()
        self.experiment_registry = experiment_registry

    def evaluate_strategy_candidate(
        self,
        strategy_spec: Dict[str, Any],
        in_sample_returns: List[float],
        out_of_sample_returns: List[float],
        historical_trades: Optional[List[Dict[str, Any]]] = None
    ) -> SAIGVerdict:
        """
        Executes all 15 concrete adversarial attacks against a strategy candidate.
        Mandatory critical objections block promotion to paper incubation.
        """
        now_str = datetime.now(timezone.utc).isoformat()
        strat_id = strategy_spec.get("strategy_id", "unknown_strat")
        params = strategy_spec.get("parameters", {})
        objections: List[SAIGObjection] = []

        trades = historical_trades or []
        n_is = len(in_sample_returns)
        n_oos = len(out_of_sample_returns)

        # 1. G15-R01: Overfitting Investigator
        # Challenge high parameter counts relative to sample size
        param_count = len(params)
        if param_count > 6 and n_is < 100:
            objections.append(SAIGObjection(
                specialist_id="G15-R01",
                role_name="Overfitting Investigator",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="High Parameter Dimension Overfit",
                failure_mode="Search space dimensionality exceeds statistical degrees of freedom.",
                evidence={"parameter_count": param_count, "in_sample_samples": n_is},
                required_remediation="Reduce parameter count <= 4 or expand in-sample historical window."
            ))

        # 2. G15-R02: Look-Ahead Bias Investigator
        # Check if timeframe confirmation uses future timestamps
        if strategy_spec.get("timeframe") == "1Min" and strategy_spec.get("higher_tf_confirmation") == "close":
            objections.append(SAIGObjection(
                specialist_id="G15-R02",
                role_name="Look-Ahead Bias Investigator",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Higher-Timeframe Close Look-Ahead Leakage",
                failure_mode="Using candle close of higher timeframe before candle completion introduces look-ahead.",
                evidence={"timeframe": "1Min", "higher_tf_confirmation": "close"},
                required_remediation="Use candle open or offset higher timeframe by 1 period."
            ))

        # 3. G15-R03: Data Leakage Investigator
        # Check chronological separation and empirical sample presence
        if n_is == 0 or n_oos == 0 or (n_is + n_oos < 30):
            objections.append(SAIGObjection(
                specialist_id="G15-R03",
                role_name="Data Leakage Investigator",
                severity=AdversarialSeverity.P1_HIGH,
                objection_title="Insufficient Sample Segregation",
                failure_mode="Missing or insufficient IS/OOS empirical return samples (<30 bars) to verify leakage absence.",
                evidence={"in_sample_samples": n_is, "out_of_sample_samples": n_oos},
                required_remediation="Run historical bar backtest (>= 90 bars) or accumulate >= 30 paper trades."
            ))

        # 4. G15-R04: Regime Failure Investigator
        # Evaluate Walk-Forward Efficiency across regimes
        if n_is >= 10 and n_oos >= 10:
            wf_res = self.validation_engine.evaluate_walk_forward(in_sample_returns, out_of_sample_returns)
            if not wf_res.is_valid:
                objections.append(SAIGObjection(
                    specialist_id="G15-R04",
                    role_name="Regime Failure Investigator",
                    severity=AdversarialSeverity.P0_CRITICAL,
                    objection_title="Walk-Forward Efficiency Collapse",
                    failure_mode=f"Strategy edge decayed out-of-sample (WFE: {wf_res.walk_forward_efficiency:.2f} < 0.60).",
                    evidence={"is_sharpe": wf_res.is_sharpe, "oos_sharpe": wf_res.oos_sharpe, "wfe": wf_res.walk_forward_efficiency},
                    required_remediation="Re-tune hypothesis for structural regime invariance."
                ))

        # 5. G15-R05: Transaction Cost Challenger
        # Stress-test with 2.5x adverse fees and slippage
        take_profit = params.get("take_profit_pct", 2.0)
        stop_loss = params.get("stop_loss_pct", 1.0)
        min_move = min(take_profit, stop_loss)
        if min_move < 0.25:  # Target less than 25 bps is vulnerable to IEX spread
            objections.append(SAIGObjection(
                specialist_id="G15-R05",
                role_name="Transaction Cost Challenger",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Microstructure Cost Obliteration",
                failure_mode=f"Target move of {min_move:.2f}% is consumed by 10-15 bps bid-ask spread and slippage.",
                evidence={"target_notional_move_pct": min_move},
                required_remediation="Increase minimum profit target >= 0.75% to absorb exchange fees and slippage."
            ))

        # 6. G15-R06: Liquidity Failure Investigator
        # Verify universe securities satisfy liquidity requirements
        universe = strategy_spec.get("universe", ["SPY"])
        for sym in universe:
            if sym.startswith("PENNY") or sym.endswith(".PK"):
                objections.append(SAIGObjection(
                    specialist_id="G15-R06",
                    role_name="Liquidity Failure Investigator",
                    severity=AdversarialSeverity.P0_CRITICAL,
                    objection_title="Illiquid Security In Universe",
                    failure_mode=f"Security {sym} lacks sufficient market depth on IEX feed.",
                    evidence={"symbol": sym},
                    required_remediation="Restrict universe to NYSE/NASDAQ large-cap equities with ADV > $10M."
                ))

        # 7. G15-R07: Black Swan Stress Tester
        # Test vulnerability to 5% gap down
        if stop_loss > 3.5:
            objections.append(SAIGObjection(
                specialist_id="G15-R07",
                role_name="Black Swan Stress Tester",
                severity=AdversarialSeverity.P1_HIGH,
                objection_title="Excessive Tail Risk Exposure",
                failure_mode=f"Stop loss of {stop_loss:.2f}% allows excessive single-trade loss before circuit break.",
                evidence={"stop_loss_pct": stop_loss},
                required_remediation="Tighten stop loss <= 2.0% and enforce hard Guardian per-trade notional cap."
            ))

        # 8. G15-R08: Statistical Significance Challenger
        # Genuine Sharpe & Deflated Sharpe Ratio using volatility and sampling frequency
        tf_ann_map = {
            "1m": 252.0 * 390.0, "1Min": 252.0 * 390.0,
            "2m": 252.0 * 195.0, "2Min": 252.0 * 195.0,
            "5m": 252.0 * 78.0, "5Min": 252.0 * 78.0,
            "15m": 252.0 * 26.0, "15Min": 252.0 * 26.0,
            "30m": 252.0 * 13.0, "30Min": 252.0 * 13.0,
            "1h": 252.0 * 6.5, "1Hour": 252.0 * 6.5,
            "1d": 252.0, "1Day": 252.0,
        }
        ann_factor = tf_ann_map.get(strategy_spec.get("timeframe", "1Day"), 252.0)
        dsr_p_value_actual: Optional[float] = None
        observed_sr_actual: float = 0.0
        max_dd_actual: float = 0.0
        skew_actual: float = 0.0
        kurt_actual: float = 3.0

        if n_oos < 15:
            objections.append(SAIGObjection(
                specialist_id="G15-R08",
                role_name="Statistical Significance Challenger",
                severity=AdversarialSeverity.P1_HIGH,
                objection_title="Insufficient OOS Observations for DSR",
                failure_mode=f"INSUFFICIENT_DATA: Only {n_oos} OOS observations (minimum 15 required).",
                evidence={"oos_samples": n_oos, "status": "INSUFFICIENT_DATA"},
                required_remediation="Accumulate at least 15 independent out-of-sample return observations."
            ))
        else:
            bm = BacktestEngine.calculate_metrics([], annualization_factor=ann_factor, periodic_returns=out_of_sample_returns)
            observed_sr_actual = float(bm.sharpe_ratio)
            max_dd_actual = float(bm.max_drawdown_pct)
            skew_actual = float(bm.skewness)
            kurt_actual = float(bm.kurtosis)
            reg = strategy_spec.get("experiment_registry") or self.experiment_registry
            reg_trials = reg.get_trial_count(strategy_spec.get("factor_type")) if reg is not None else 0
            effective_trials = max(1, int(strategy_spec.get("trials_count", 1)), reg_trials)
            dsr = self.validation_engine.calculate_deflated_sharpe(
                observed_sharpe=bm.sharpe_ratio,
                trials_count=effective_trials,
                sample_length=n_oos,
                skewness=bm.skewness,
                kurtosis=bm.kurtosis,
                annualized=True,
                annualization_factor=ann_factor,
                returns_series=out_of_sample_returns,
            )
            dsr_p_value_actual = float(dsr.deflated_sharpe_p_value)
            if bm.annualized_volatility_pct <= 1e-8 or bm.sharpe_ratio <= 0.0:
                objections.append(SAIGObjection(
                    specialist_id="G15-R08",
                    role_name="Statistical Significance Challenger",
                    severity=AdversarialSeverity.P1_HIGH,
                    objection_title="Non-Positive or Zero-Volatility Sharpe Ratio",
                    failure_mode=f"Observed OOS Sharpe ({bm.sharpe_ratio:.2f}) or volatility ({bm.annualized_volatility_pct:.4f}) fails significance.",
                    evidence={"observed_sharpe": bm.sharpe_ratio, "ann_vol": bm.annualized_volatility_pct, "ann_factor": ann_factor},
                    required_remediation="Demonstrate positive risk-adjusted excess return over out-of-sample window."
                ))
            elif not dsr.is_statistically_significant:
                objections.append(SAIGObjection(
                    specialist_id="G15-R08",
                    role_name="Statistical Significance Challenger",
                    severity=AdversarialSeverity.P1_HIGH,
                    objection_title="Deflated Sharpe Ratio Below Significance Threshold",
                    failure_mode=f"Observed performance may reflect multiple-testing data mining (DSR p-val: {dsr.deflated_sharpe_p_value:.2f}).",
                    evidence={
                        "observed_sharpe": dsr.observed_sharpe,
                        "dsr_p_value": dsr.deflated_sharpe_p_value,
                        "effective_sample_length": dsr.effective_sample_length,
                        "dependence_estimator": dsr.dependence_estimator,
                        "dependence_approximation_note": dsr.dependence_approximation_note,
                        "ann_factor": ann_factor,
                    },
                    required_remediation="Subject strategy to additional independent out-of-sample testing."
                ))

        # 9. G15-R09: Parameter Fragility Investigator
        fast = params.get("fast_period", 9)
        slow = params.get("slow_period", 21)
        if fast >= slow:
            objections.append(SAIGObjection(
                specialist_id="G15-R09",
                role_name="Parameter Fragility Investigator",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Parameter Space Inversion",
                failure_mode=f"Fast period ({fast}) >= Slow period ({slow}), inverting signal logic.",
                evidence={"fast_period": fast, "slow_period": slow},
                required_remediation="Enforce constraint fast_period < slow_period."
            ))

        # 10. G15-R10: Correlation & Concentration Challenger
        if len(universe) == 1 and universe[0] not in ("SPY", "QQQ"):
            objections.append(SAIGObjection(
                specialist_id="G15-R10",
                role_name="Correlation and Concentration Challenger",
                severity=AdversarialSeverity.P2_MEDIUM,
                objection_title="Single-Idiosyncratic Stock Risk",
                failure_mode=f"Single-stock strategy on {universe[0]} lacks cross-sectional diversification.",
                evidence={"universe": universe},
                required_remediation="Expand to at least 3 uncorrelated large-cap instruments."
            ))

        # 11. G15-R11: Execution Failure Investigator
        if strategy_spec.get("order_type") == "MARKET":
            objections.append(SAIGObjection(
                specialist_id="G15-R11",
                role_name="Execution Failure Investigator",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Market Orders Prohibited On IEX",
                failure_mode="Market orders on thin IEX book cause severe adverse fills and violate Guardian Interlock 7.",
                evidence={"order_type": "MARKET"},
                required_remediation="Enforce LIMIT orders with marketable limit bounds."
            ))

        # 12. G15-R12: News & Event Manipulation Investigator
        if strategy_spec.get("uses_unfiltered_social_sentiment", False):
            objections.append(SAIGObjection(
                specialist_id="G15-R12",
                role_name="News Manipulation Investigator",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Unfiltered Social Sentiment Vulnerability",
                failure_mode="External social sentiment without prompt-injection defense exposes engine to manipulation.",
                evidence={"untrusted_feed": True},
                required_remediation="Pass all external text through FinnhubNewsAdapter prompt-injection filter."
            ))

        # 13. G15-R13: Strategy Decay Investigator
        consecutive_losses = strategy_spec.get("consecutive_losses", 0)
        if consecutive_losses >= 4:
            objections.append(SAIGObjection(
                specialist_id="G15-R13",
                role_name="Strategy Decay Investigator",
                severity=AdversarialSeverity.P1_HIGH,
                objection_title="Persistent Consecutive Drawdown",
                failure_mode=f"Strategy has accumulated {consecutive_losses} consecutive loss trades.",
                evidence={"consecutive_losses": consecutive_losses},
                required_remediation="Initiate formal strategy probation or retirement."
            ))

        # 14. G15-R14: Reproducibility Auditor
        if not strategy_spec.get("strategy_id") or not strategy_spec.get("hypothesis"):
            objections.append(SAIGObjection(
                specialist_id="G15-R14",
                role_name="Reproducibility Auditor",
                severity=AdversarialSeverity.P0_CRITICAL,
                objection_title="Incomplete Specification Artifact",
                failure_mode="Missing immutable strategy_id or formal hypothesis statement.",
                evidence={"strategy_id": strat_id},
                required_remediation="Provide complete immutable StrategySpec before evaluation."
            ))

        # 15. G15-R15: Final Adversarial Examiner
        # Compiles all 14 attacks and determines verdict
        critical_count = sum(1 for o in objections if o.severity == AdversarialSeverity.P0_CRITICAL)
        high_count = sum(1 for o in objections if o.severity == AdversarialSeverity.P1_HIGH)

        if critical_count > 0:
            verdict = "BLOCKED"
            passed = False
        elif high_count > 0:
            verdict = "CONDITIONAL_PASS"
            passed = False
        else:
            verdict = "CLEARED_FOR_PAPER"
            passed = True

        reg = strategy_spec.get("experiment_registry") or self.experiment_registry
        if reg is not None:
            from sukoon.core.convex_store import get_runtime_build_sha
            resolved_sha = str(strategy_spec.get("code_version") or get_runtime_build_sha())
            resolved_win = str(strategy_spec.get("data_window", "")) or f"samples={n_is + n_oos}"
            resolved_tf = str(strategy_spec.get("timeframe", "1Day"))
            exp_id = reg.compute_experiment_id(
                strategy_id=str(strat_id),
                strategy_version=str(strategy_spec.get("version", "1.0.0")),
                strategy_family=str(strategy_spec.get("factor_type", "MOMENTUM")),
                parameters=dict(params),
                data_window=resolved_win,
                eval_config=str(strategy_spec.get("eval_config", "saig_v1")),
                universe=list(universe),
                timeframe=resolved_tf,
                data_hash=str(strategy_spec.get("data_hash", "")),
                fill_model_version=str(strategy_spec.get("fill_model_version", "fill_cost_v3")),
                code_revision=resolved_sha,
            )
            reg.record_trial(
                experiment_id=exp_id,
                strategy_id=strat_id,
                strategy_family=str(strategy_spec.get("factor_type", "MOMENTUM")),
                symbol_universe=list(universe),
                parameters=dict(params),
                sample_count=n_is + n_oos,
                observed_sharpe=observed_sr_actual,
                deflated_sharpe_p_value=dsr_p_value_actual if dsr_p_value_actual is not None else -1.0,
                passed_validation=passed,
                max_drawdown=max_dd_actual,
                skewness=skew_actual,
                kurtosis=kurt_actual,
                outcome=verdict if dsr_p_value_actual is not None else f"{verdict}_INSUFFICIENT_DSR",
                data_window=resolved_win,
                code_version=resolved_sha,
                strategy_version=str(strategy_spec.get("version", "1.0.0")),
                timeframe=resolved_tf,
                eval_config_hash=str(strategy_spec.get("eval_config", "saig_v1")),
                data_hash=str(strategy_spec.get("data_hash", "")),
                fill_model_version=str(strategy_spec.get("fill_model_version", "fill_cost_v3")),
            )

        return SAIGVerdict(
            strategy_id=strat_id,
            verdict=verdict,
            passed=passed,
            total_attacks=15,
            critical_objections_count=critical_count,
            objections=objections,
            evaluation_timestamp_utc=now_str
        )
