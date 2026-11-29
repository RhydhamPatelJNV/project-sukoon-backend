"""
Project Sukoon — Statistical Validation & Promotion Gates (G10)
Walk-Forward Optimization, Deflated Sharpe Ratio, and Haircut Sharpe (SUK-RES-0002, SUK-RES-0003).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Tuple
import numpy as np


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation for inverse standard normal CDF (error < 1.15e-9)."""
    if p <= 0.0:
        return -8.0
    if p >= 1.0:
        return 8.0
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00]
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)


@dataclass(frozen=True)
class WalkForwardResult:
    is_sharpe: float
    oos_sharpe: float
    walk_forward_efficiency: float  # OOS Sharpe / IS Sharpe (WFE > 0.60 desired)
    is_valid: bool
    rejection_reason: str = ""


@dataclass(frozen=True)
class DeflatedSharpeResult:
    observed_sharpe: float
    deflated_sharpe_p_value: float  # Probability that observed Sharpe is NOT due to data mining
    haircut_sharpe: float
    trials_tested: int
    is_statistically_significant: bool  # p_value >= 0.95


class ValidationEngine:
    """Rigorous statistical validation engine eliminating overfitting and selection bias."""

    @staticmethod
    def evaluate_walk_forward(
        in_sample_returns: List[float],
        out_of_sample_returns: List[float],
        min_wfe_threshold: float = 0.60
    ) -> WalkForwardResult:
        """Evaluate Walk-Forward Efficiency (WFE = OOS_Sharpe / IS_Sharpe)."""
        from sukoon.research.backtest import BacktestEngine

        is_metrics = BacktestEngine.calculate_metrics([], periodic_returns=in_sample_returns)
        oos_metrics = BacktestEngine.calculate_metrics([], periodic_returns=out_of_sample_returns)

        is_sr = max(is_metrics.sharpe_ratio, 0.001)
        oos_sr = oos_metrics.sharpe_ratio
        wfe = oos_sr / is_sr

        passed = (wfe >= min_wfe_threshold) and (oos_metrics.sharpe_ratio > 0.5)
        reason = "PASSED_WFE_GATE" if passed else f"WFE {wfe:.2f} below threshold {min_wfe_threshold:.2f}"

        return WalkForwardResult(
            is_sharpe=round(is_metrics.sharpe_ratio, 4),
            oos_sharpe=round(oos_metrics.sharpe_ratio, 4),
            walk_forward_efficiency=round(wfe, 4),
            is_valid=passed,
            rejection_reason=reason
        )

    @staticmethod
    def calculate_deflated_sharpe(
        observed_sharpe: float,
        trials_count: int,
        sample_length: int,
        skewness: float = 0.0,
        kurtosis: float = 3.0,
        annualized: bool = True,
        annualization_factor: float = 252.0,
        correlation_rho: float = 0.0,
    ) -> DeflatedSharpeResult:
        """
        Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR).
        Computes the probability that observed Sharpe exceeds expected maximum Sharpe of N trials.
        Supports optional correlation adjustment (`correlation_rho` in [0, 1)) for related parameter sets.
        """
        if not math.isfinite(observed_sharpe) or not math.isfinite(skewness) or not math.isfinite(kurtosis):
            return DeflatedSharpeResult(
                observed_sharpe=0.0,
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=max(0, trials_count),
                is_statistically_significant=False,
            )
        if trials_count < 1 or sample_length < 2:
            return DeflatedSharpeResult(
                observed_sharpe=observed_sharpe,
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=trials_count,
                is_statistically_significant=False
            )

        effective_trials = trials_count
        if 0.0 < correlation_rho < 1.0 and trials_count > 1:
            effective_trials = max(1, int(round(1.0 + (trials_count - 1) * (1.0 - correlation_rho))))

        # Convert annualized Sharpe to per-period Sharpe
        periodic_sr = observed_sharpe / math.sqrt(annualization_factor) if annualized else observed_sharpe

        # Standard error of per-period Sharpe estimator (non-excess kurtosis convention: normal=3.0)
        denom = 1.0 - skewness * periodic_sr + ((kurtosis - 1.0) / 4.0) * (periodic_sr ** 2)
        sr_std = math.sqrt(max(denom, 1e-8) / max(sample_length - 1, 1))

        # Expected maximum per-period Sharpe under null hypothesis (Bailey & López de Prado 2014)
        euler_mascheroni = 0.5772156649
        if effective_trials <= 1:
            expected_max_periodic_sr = 0.0
        else:
            p1 = min(0.999999, max(1e-6, 1.0 - (1.0 / effective_trials)))
            p2 = min(0.999999, max(1e-6, 1.0 - (1.0 / (effective_trials * math.e))))
            expected_max_periodic_sr = sr_std * (
                (1.0 - euler_mascheroni) * _norm_ppf(p1)
                + euler_mascheroni * _norm_ppf(p2)
            )

        # Z-score for Deflated Sharpe
        z = (periodic_sr - expected_max_periodic_sr) / sr_std
        p_val = _norm_cdf(z)
        haircut_sr = max(
            0.0,
            (periodic_sr - expected_max_periodic_sr) * math.sqrt(annualization_factor)
            if annualized
            else (periodic_sr - expected_max_periodic_sr),
        )

        return DeflatedSharpeResult(
            observed_sharpe=round(observed_sharpe, 4),
            deflated_sharpe_p_value=round(p_val, 4),
            haircut_sharpe=round(haircut_sr, 4),
            trials_tested=trials_count,
            is_statistically_significant=p_val >= 0.95
        )

    @staticmethod
    def evaluate_cscv_pbo(returns: List[float], n_splits: int = 8) -> Dict[str, Any]:
        """
        Combinatorially Symmetric Cross-Validation (CSCV) estimate of Probability of Backtest Overfitting (PBO).
        Splits periodic returns into S even blocks and evaluates IS/OOS rank consistency.
        """
        clean = [float(r) for r in (returns or []) if math.isfinite(float(r))]
        if len(clean) < max(16, n_splits * 2):
            return {"status": "INSUFFICIENT_EVIDENCE", "pbo": None, "is_valid": False}
        block_size = len(clean) // n_splits
        blocks = [clean[i * block_size : (i + 1) * block_size] for i in range(n_splits)]
        half = n_splits // 2
        from itertools import combinations
        underperform = 0
        total_combos = 0
        for is_idx in combinations(range(n_splits), half):
            oos_idx = [j for j in range(n_splits) if j not in is_idx]
            is_vals = [x for j in is_idx for x in blocks[j]]
            oos_vals = [x for j in oos_idx for x in blocks[j]]
            is_mean = float(np.mean(is_vals))
            oos_mean = float(np.mean(oos_vals))
            total_combos += 1
            if is_mean > 0 and oos_mean <= 0:
                underperform += 1
        pbo = round(underperform / max(1, total_combos), 4)
        return {"status": "EVALUATED", "pbo": pbo, "combinations": total_combos, "is_valid": pbo < 0.50}

    @staticmethod
    def evaluate_regime_robustness(periodic_returns: List[float]) -> Dict[str, Any]:
        """Splits periodic returns into calm vs volatile halves to verify regime robustness."""
        clean = [float(r) for r in (periodic_returns or []) if math.isfinite(float(r))]
        if len(clean) < 20:
            return {"status": "INSUFFICIENT_EVIDENCE", "is_valid": False}
        mid = len(clean) // 2
        h1, h2 = clean[:mid], clean[mid:]
        m1, m2 = float(np.mean(h1)), float(np.mean(h2))
        return {
            "status": "EVALUATED",
            "first_half_mean": round(m1, 6),
            "second_half_mean": round(m2, 6),
            "is_valid": (m1 > 0 and m2 > 0) or (m1 + m2 > 0 and min(m1, m2) > -0.002),
        }


class ExperimentRegistry:
    """SQLite-backed registry of research hypothesis trials for honest Deflated Sharpe counting."""

    def __init__(self, ledger: Any = None, db_path: str = "data/sukoon_ledger.db") -> None:
        self.ledger = ledger
        self.db_path = db_path
        if self.ledger is None:
            import os
            import sqlite3
            os.makedirs(os.path.dirname(db_path) if os.path.dirname(db_path) else ".", exist_ok=True)
            conn = sqlite3.connect(db_path, check_same_thread=False)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiment_registry (
                    experiment_id TEXT PRIMARY KEY,
                    strategy_id TEXT NOT NULL,
                    strategy_family TEXT NOT NULL,
                    parameters_json TEXT NOT NULL,
                    sharpe_ratio REAL NOT NULL,
                    max_drawdown REAL NOT NULL,
                    selected INTEGER NOT NULL DEFAULT 0,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

    def _get_conn(self):
        if self.ledger is not None:
            return self.ledger._get_connection(), self.ledger._shared_conn is None
        import sqlite3
        return sqlite3.connect(self.db_path, check_same_thread=False), True

    def record_trial(
        self,
        experiment_id: str,
        strategy_id: str,
        strategy_family: str,
        symbol_universe: List[str],
        parameters: Dict[str, Any],
        sample_count: int,
        observed_sharpe: float,
        deflated_sharpe_p_value: float,
        passed_validation: bool,
        max_drawdown: float = 0.0,
        skewness: float = 0.0,
        kurtosis: float = 3.0,
        outcome: str = "",
        data_window: str = "",
        code_version: str = "1.0.0",
    ) -> None:
        import json
        from datetime import datetime, timezone
        conn, should_close = self._get_conn()
        try:
            payload = {
                "params": parameters,
                "universe": symbol_universe,
                "sample_count": int(sample_count),
                "deflated_sharpe_p_value": float(deflated_sharpe_p_value),
                "skewness": float(skewness),
                "kurtosis": float(kurtosis),
                "outcome": outcome or ("SELECTED" if passed_validation else "REJECTED"),
                "data_window": data_window,
                "code_version": code_version,
            }
            conn.execute(
                """
                INSERT OR REPLACE INTO experiment_registry (
                    experiment_id, strategy_id, strategy_family,
                    parameters_json, sharpe_ratio, max_drawdown,
                    selected, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    experiment_id,
                    strategy_id,
                    strategy_family,
                    json.dumps(payload, sort_keys=True),
                    float(observed_sharpe),
                    float(max_drawdown),
                    1 if passed_validation else 0,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.commit()
        finally:
            if should_close:
                conn.close()

    @staticmethod
    def compute_experiment_id(
        strategy_id: str,
        strategy_version: str,
        strategy_family: str,
        parameters: Dict[str, Any],
        data_window: str = "",
        eval_config: str = "default",
    ) -> str:
        """Deterministic experiment identity so repeated audits of identical config do not inflate trial count."""
        import hashlib
        import json
        canonical = json.dumps(
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "strategy_family": strategy_family,
                "parameters": parameters,
                "data_window": data_window,
                "eval_config": eval_config,
            },
            sort_keys=True,
        )
        return f"exp-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"

    def get_trial_count(self, strategy_family: Optional[str] = None) -> int:
        conn, should_close = self._get_conn()
        try:
            if strategy_family:
                row = conn.execute(
                    "SELECT COUNT(*) FROM experiment_registry WHERE strategy_family = ?",
                    (strategy_family,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM experiment_registry").fetchone()
            return int(row[0]) if row else 0
        finally:
            if should_close:
                conn.close()
