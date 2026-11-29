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

        is_metrics = BacktestEngine.calculate_metrics(in_sample_returns)
        oos_metrics = BacktestEngine.calculate_metrics(out_of_sample_returns)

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
        annualization_factor: float = 252.0
    ) -> DeflatedSharpeResult:
        """
        Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR).
        Computes the probability that observed Sharpe exceeds expected maximum Sharpe of N random trials.
        """
        if trials_count < 1 or sample_length < 2:
            return DeflatedSharpeResult(
                observed_sharpe=observed_sharpe,
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=trials_count,
                is_statistically_significant=False
            )

        # Convert annualized Sharpe to per-period Sharpe
        periodic_sr = observed_sharpe / math.sqrt(annualization_factor) if annualized else observed_sharpe

        # Standard error of per-period Sharpe estimator (non-excess kurtosis convention: normal=3.0)
        denom = 1.0 - skewness * periodic_sr + ((kurtosis - 1.0) / 4.0) * (periodic_sr ** 2)
        sr_std = math.sqrt(max(denom, 1e-8) / max(sample_length - 1, 1))

        # Expected maximum per-period Sharpe under null hypothesis (Bailey & López de Prado 2014)
        euler_mascheroni = 0.5772156649
        if trials_count <= 1:
            expected_max_periodic_sr = 0.0
        else:
            p1 = min(0.999999, max(1e-6, 1.0 - (1.0 / trials_count)))
            p2 = min(0.999999, max(1e-6, 1.0 - (1.0 / (trials_count * math.e))))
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
