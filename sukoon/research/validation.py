"""
Project Sukoon — Statistical Validation & Promotion Gates (G10)
Walk-Forward Optimization, Deflated Sharpe Ratio, and Haircut Sharpe (SUK-RES-0002, SUK-RES-0003).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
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
    effective_sample_length: Optional[int] = None
    effective_trials_count: Optional[float] = None
    dependence_estimator: str = "iid_unadjusted"
    dependence_approximation_note: str = ""
    status: str = "EVALUATED"
    reason: str = ""


class ValidationEngine:
    """Rigorous statistical validation engine eliminating overfitting and selection bias."""

    @staticmethod
    def evaluate_walk_forward(
        in_sample_returns: List[float],
        out_of_sample_returns: List[float],
        min_wfe_threshold: float = 0.60,
        annualization_factor: float = 252.0,
    ) -> WalkForwardResult:
        """Evaluate Walk-Forward Efficiency (WFE = OOS_Sharpe / IS_Sharpe)."""
        from sukoon.research.backtest import BacktestEngine

        is_metrics = BacktestEngine.calculate_metrics([], annualization_factor=annualization_factor, periodic_returns=in_sample_returns)
        oos_metrics = BacktestEngine.calculate_metrics([], annualization_factor=annualization_factor, periodic_returns=out_of_sample_returns)

        if is_metrics.evidence_status != "SUFFICIENT_EVIDENCE" or oos_metrics.evidence_status != "SUFFICIENT_EVIDENCE":
            return WalkForwardResult(
                is_sharpe=round(is_metrics.sharpe_ratio, 4),
                oos_sharpe=round(oos_metrics.sharpe_ratio, 4),
                walk_forward_efficiency=0.0,
                is_valid=False,
                rejection_reason=f"Insufficient walk-forward evidence (IS={is_metrics.evidence_status}, OOS={oos_metrics.evidence_status})",
            )

        is_sr = is_metrics.sharpe_ratio
        oos_sr = oos_metrics.sharpe_ratio
        if is_sr <= 0.0:
            return WalkForwardResult(
                is_sharpe=round(is_sr, 4),
                oos_sharpe=round(oos_sr, 4),
                walk_forward_efficiency=0.0,
                is_valid=False,
                rejection_reason=f"Non-positive in-sample Sharpe ({is_sr:.4f}); WFE undefined",
            )

        wfe = oos_sr / is_sr
        passed = (wfe >= min_wfe_threshold) and (oos_sr > 0.5)
        reason = "PASSED_WFE_GATE" if passed else f"WFE {wfe:.2f} below threshold {min_wfe_threshold:.2f}"

        return WalkForwardResult(
            is_sharpe=round(is_sr, 4),
            oos_sharpe=round(oos_sr, 4),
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
        trial_correlation_matrix: Optional[List[List[float]]] = None,
        returns_series: Optional[List[float]] = None,
    ) -> DeflatedSharpeResult:
        """
        Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR).
        Computes the test statistic that observed Sharpe exceeds expected maximum Sharpe of N trials.
        Convention: `kurtosis` is Pearson kurtosis (Normal = 3.0); `annualized=True` converts
        annualized Sharpe to periodic Sharpe once via `sqrt(annualization_factor)` (`annualization_factor > 0`).
        Uses honest full trial count unless a measured `trial_correlation_matrix` is supplied,
        in which case effective independent trials are computed via eigenvalue participation ratio.

        Serial-dependence handling:
        - When `returns_series` is supplied, computes an effective-sample-size approximation (N_eff)
          using a Bartlett / Newey-West kernel over return autocorrelations:
            N_eff = N / (1 + 2 * sum_{k=1}^L (1 - k/(L+1)) * rho_k), L = min(max(1, round(N^(1/3))), N - 2),
          and substitutes N_eff into the standard Sharpe standard-error formula. This is an
          effective-sample-size approximation, not a full HAC variance of the Sharpe influence series.
          Fails closed (`status="INSUFFICIENT_EVIDENCE"`, `is_statistically_significant=False`) if
          N < 10, returns contain non-finite or <= -1.0 values, variance <= 1e-12, or N_eff cannot
          be reliably estimated (non-finite or <= 1). Never silently falls back to raw `sample_length`.
        - When `returns_series` is None, uses `sample_length` under an explicit `iid_unadjusted` assumption.
        """
        if (
            not math.isfinite(observed_sharpe)
            or not math.isfinite(skewness)
            or not math.isfinite(kurtosis)
            or not math.isfinite(annualization_factor)
            or annualization_factor <= 0.0
        ):
            return DeflatedSharpeResult(
                observed_sharpe=0.0,
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=max(0, trials_count),
                is_statistically_significant=False,
                effective_sample_length=0,
                dependence_estimator="invalid_inputs",
                status="INSUFFICIENT_EVIDENCE",
                reason="Non-finite DSR input parameters",
            )
        if trials_count < 1 or sample_length < 2:
            return DeflatedSharpeResult(
                observed_sharpe=observed_sharpe,
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=trials_count,
                is_statistically_significant=False,
                effective_sample_length=max(0, sample_length),
                dependence_estimator="insufficient_sample",
                status="INSUFFICIENT_EVIDENCE",
                reason="trials_count < 1 or sample_length < 2",
            )

        effective_n = sample_length
        dependence_estimator = "iid_unadjusted"
        dependence_note = "Assumes i.i.d. returns (no serial-dependence adjustment applied)."
        if returns_series is not None:
            n_raw = len(returns_series)
            if n_raw < 10:
                return DeflatedSharpeResult(
                    observed_sharpe=observed_sharpe,
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=0,
                    dependence_estimator="newey_west_bartlett_n_eff_approx",
                    dependence_approximation_note="Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation.",
                    status="INSUFFICIENT_EVIDENCE",
                    reason=f"Insufficient returns_series length ({n_raw} < 10) for autocorrelation adjustment",
                )
            arr = np.asarray(returns_series, dtype=np.float64)
            if not np.all(np.isfinite(arr)) or np.any(arr <= -1.0):
                return DeflatedSharpeResult(
                    observed_sharpe=observed_sharpe,
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=0,
                    dependence_estimator="newey_west_bartlett_n_eff_approx",
                    dependence_approximation_note="Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation.",
                    status="INSUFFICIENT_EVIDENCE",
                    reason="Non-finite or <= -100% return in returns_series",
                )
            centered = arr - float(np.mean(arr))
            gamma_0 = float(np.dot(centered, centered) / n_raw)
            if not math.isfinite(gamma_0) or gamma_0 <= 1e-12:
                return DeflatedSharpeResult(
                    observed_sharpe=observed_sharpe,
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=0,
                    dependence_estimator="newey_west_bartlett_n_eff_approx",
                    dependence_approximation_note="Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation.",
                    status="INSUFFICIENT_EVIDENCE",
                    reason="Degenerate zero-variance returns_series",
                )
            max_lag = min(max(1, int(round(n_raw ** (1.0 / 3.0)))), n_raw - 2)
            nw_factor = 1.0
            for lag in range(1, max_lag + 1):
                gamma_k = float(np.dot(centered[lag:], centered[:-lag]) / n_raw)
                rho_k = gamma_k / gamma_0
                weight = 1.0 - (lag / (max_lag + 1.0))
                nw_factor += 2.0 * weight * rho_k
            if not math.isfinite(nw_factor) or nw_factor <= 0.0:
                return DeflatedSharpeResult(
                    observed_sharpe=observed_sharpe,
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=0,
                    dependence_estimator="newey_west_bartlett_n_eff_approx",
                    dependence_approximation_note="Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation.",
                    status="INSUFFICIENT_EVIDENCE",
                    reason="Unreliable Newey-West autocorrelation denominator",
                )
            n_eff_float = n_raw / nw_factor
            if not math.isfinite(n_eff_float) or n_eff_float < 2.0:
                return DeflatedSharpeResult(
                    observed_sharpe=observed_sharpe,
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=0,
                    dependence_estimator="newey_west_bartlett_n_eff_approx",
                    dependence_approximation_note="Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation.",
                    status="INSUFFICIENT_EVIDENCE",
                    reason=f"Effective sample size too small after autocorrelation adjustment ({n_eff_float:.2f})",
                )
            effective_n = max(2, min(n_raw, int(math.floor(n_eff_float))))
            dependence_estimator = "newey_west_bartlett_n_eff_approx"
            dependence_note = (
                "Effective-sample-size (N_eff) approximation via Bartlett/Newey-West return autocorrelation "
                "applied to the standard Sharpe SE formula (not a full Sharpe influence-series HAC variance)."
            )

        effective_trials: float = float(trials_count)
        if trial_correlation_matrix is not None:
            def _invalid_corr(msg: str) -> DeflatedSharpeResult:
                return DeflatedSharpeResult(
                    observed_sharpe=round(observed_sharpe, 4),
                    deflated_sharpe_p_value=0.0,
                    haircut_sharpe=0.0,
                    trials_tested=trials_count,
                    is_statistically_significant=False,
                    effective_sample_length=effective_n,
                    effective_trials_count=None,
                    dependence_estimator=dependence_estimator,
                    dependence_approximation_note=dependence_note,
                    status="INSUFFICIENT_EVIDENCE",
                    reason=msg,
                )

            try:
                mat = np.asarray(trial_correlation_matrix, dtype=np.float64)
            except (TypeError, ValueError):
                return _invalid_corr("Invalid trial_correlation_matrix: non-numeric entries")
            if mat.ndim != 2 or mat.shape[0] < 1 or mat.shape[0] != mat.shape[1]:
                return _invalid_corr("Invalid trial_correlation_matrix: must be a non-empty square matrix")
            if mat.shape[0] != trials_count:
                return _invalid_corr(
                    f"Invalid trial_correlation_matrix: partial matrix ({mat.shape[0]}x{mat.shape[1]}) does not cover all trials_count={trials_count}"
                )
            if not np.all(np.isfinite(mat)):
                return _invalid_corr("Invalid trial_correlation_matrix: contains non-finite values")
            if not np.all((mat >= -1.0 - 1e-12) & (mat <= 1.0 + 1e-12)):
                return _invalid_corr("Invalid trial_correlation_matrix: entries outside [-1, 1]")
            if not np.allclose(mat, mat.T, atol=1e-8):
                return _invalid_corr("Invalid trial_correlation_matrix: matrix is not symmetric within 1e-8")
            if not np.allclose(np.diag(mat), 1.0, atol=1e-8):
                return _invalid_corr("Invalid trial_correlation_matrix: diagonal entries must equal 1 within 1e-8")
            eigs_raw = np.linalg.eigvalsh(0.5 * (mat + mat.T))
            if float(np.min(eigs_raw)) < -1e-8:
                return _invalid_corr(
                    f"Invalid trial_correlation_matrix: not positive semidefinite (min_eig={float(np.min(eigs_raw)):.3e})"
                )
            eigs = np.maximum(0.0, eigs_raw)
            denom_eigs = float(np.sum(eigs ** 2))
            if denom_eigs <= 1e-12:
                return _invalid_corr("Invalid trial_correlation_matrix: degenerate eigenvalue spectrum")
            n_eff = (float(np.sum(eigs)) ** 2) / denom_eigs
            effective_trials = max(1.0, min(float(trials_count), n_eff))

        # Convert annualized Sharpe to per-period Sharpe
        periodic_sr = observed_sharpe / math.sqrt(annualization_factor) if annualized else observed_sharpe

        # Standard error of per-period Sharpe estimator (non-excess kurtosis convention: normal=3.0)
        denom = 1.0 - skewness * periodic_sr + ((kurtosis - 1.0) / 4.0) * (periodic_sr ** 2)
        if not math.isfinite(denom) or denom <= 0.0:
            return DeflatedSharpeResult(
                observed_sharpe=round(observed_sharpe, 4),
                deflated_sharpe_p_value=0.0,
                haircut_sharpe=0.0,
                trials_tested=trials_count,
                is_statistically_significant=False,
                effective_sample_length=effective_n,
                dependence_estimator=dependence_estimator,
                dependence_approximation_note=dependence_note,
                status="INSUFFICIENT_EVIDENCE",
                reason=f"Invalid DSR variance denominator (d={denom})",
            )
        sr_std = math.sqrt(denom / max(effective_n - 1, 1))

        # Expected maximum per-period Sharpe under null hypothesis (Bailey & López de Prado 2014)
        euler_mascheroni = 0.5772156649
        if effective_trials <= 1.0 + 1e-12:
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
            is_statistically_significant=p_val >= 0.95,
            effective_sample_length=effective_n,
            effective_trials_count=round(effective_trials, 6),
            dependence_estimator=dependence_estimator,
            dependence_approximation_note=dependence_note,
            status="EVALUATED",
        )

    @staticmethod
    def evaluate_cscv_pbo(
        strategy_block_matrix: Dict[str, List[List[float]]],
        n_splits: int = 8,
        min_candidates: int = 2,
        max_pbo: float = 0.50,
    ) -> Dict[str, Any]:
        """
        Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting (PBO)
        over a matrix of >=min_candidates candidate strategies evaluated on the same >=8 contiguous data blocks.
        Maximum workload bound: MAX_CSCV_COMBINATIONS = 12870 (C(16, 8)).
        """
        import hashlib
        import json
        from itertools import combinations

        MAX_CSCV_COMBINATIONS = 12_870

        if isinstance(max_pbo, bool) or not isinstance(max_pbo, (int, float)) or not math.isfinite(float(max_pbo)) or not (0.0 <= float(max_pbo) <= 1.0):
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": f"Invalid max_pbo={max_pbo}: must be finite in [0, 1]", "pbo": None, "is_valid": False}
        if isinstance(min_candidates, bool) or not isinstance(min_candidates, int) or min_candidates < 2:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": f"Invalid min_candidates={min_candidates}: must be integer >= 2", "pbo": None, "is_valid": False}
        if isinstance(n_splits, bool) or not isinstance(n_splits, int) or n_splits < 8 or n_splits % 2 != 0:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": f"Invalid n_splits={n_splits}: must be even integer >= 8", "pbo": None, "is_valid": False}

        if not isinstance(strategy_block_matrix, dict) or len(strategy_block_matrix) < min_candidates:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": f"Requires >= {min_candidates} candidate strategies",
                "pbo": None,
                "is_valid": False,
            }

        strat_ids = sorted(strategy_block_matrix.keys())
        block_counts = {len(strategy_block_matrix[sid]) for sid in strat_ids}
        if len(block_counts) != 1:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "Incomplete candidate-by-block matrix", "pbo": None, "is_valid": False}
        block_shapes = {tuple(len(b) for b in strategy_block_matrix[sid]) for sid in strat_ids}
        if len(block_shapes) != 1:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "Candidates have mismatched block boundaries", "pbo": None, "is_valid": False}
        sample_shape = next(iter(block_shapes))
        if not sample_shape or min(sample_shape) == 0 or (max(sample_shape) - min(sample_shape)) > 1:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": "CSCV blocks must be non-empty and equal-sized (diff <= 1)", "pbo": None, "is_valid": False}
        s_blocks = next(iter(block_counts))
        if s_blocks < n_splits or s_blocks % 2 != 0:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": f"Requires even >= {n_splits} contiguous blocks, got {s_blocks}", "pbo": None, "is_valid": False}
        expected_combos = math.comb(s_blocks, s_blocks // 2)
        if expected_combos > MAX_CSCV_COMBINATIONS:
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": f"CSCV combination count {expected_combos} exceeds maximum bound {MAX_CSCV_COMBINATIONS}",
                "pbo": None,
                "is_valid": False,
            }

        for sid in strat_ids:
            for block in strategy_block_matrix[sid]:
                for val in block:
                    try:
                        fval = float(val)
                    except (TypeError, ValueError):
                        return {"status": "INSUFFICIENT_EVIDENCE", "reason": "Non-numeric return in CSCV matrix", "pbo": None, "is_valid": False}
                    if not math.isfinite(fval) or fval <= -1.0:
                        return {"status": "INSUFFICIENT_EVIDENCE", "reason": "Non-finite or <= -100% return in CSCV matrix", "pbo": None, "is_valid": False}

        def _sharpe(vals: List[float]) -> Optional[float]:
            if len(vals) < 2:
                return None
            arr = np.array(vals, dtype=np.float64)
            sd = float(np.std(arr, ddof=1))
            if not math.isfinite(sd) or sd <= 1e-12:
                return None
            return float(np.mean(arr)) / sd

        half = s_blocks // 2
        overfit_count = 0
        total_combos = 0
        logits: List[float] = []
        n_strats = len(strat_ids)

        for is_idx in combinations(range(s_blocks), half):
            oos_idx = [j for j in range(s_blocks) if j not in is_idx]
            is_scores = {}
            oos_scores = {}
            for sid in strat_ids:
                is_vals = [x for j in is_idx for x in strategy_block_matrix[sid][j]]
                oos_vals = [x for j in oos_idx for x in strategy_block_matrix[sid][j]]
                is_sr = _sharpe(is_vals)
                oos_sr = _sharpe(oos_vals)
                if is_sr is None or oos_sr is None:
                    return {
                        "status": "INSUFFICIENT_EVIDENCE",
                        "reason": f"Degenerate zero/constant variance or too-few returns for candidate {sid}",
                        "pbo": None,
                        "is_valid": False,
                    }
                is_scores[sid] = is_sr
                oos_scores[sid] = oos_sr

            best_is_sid = max(strat_ids, key=lambda s: is_scores[s])
            # Deterministic average-rank tie handling (1 = worst, N = best)
            target_score = oos_scores[best_is_sid]
            less_count = sum(1 for s in strat_ids if oos_scores[s] < target_score)
            eq_count = sum(1 for s in strat_ids if oos_scores[s] == target_score)
            rank = less_count + (eq_count + 1.0) / 2.0
            w = rank / (n_strats + 1.0)
            logit = math.log(w / (1.0 - w))
            logits.append(round(logit, 4))
            total_combos += 1
            if w < 0.5:
                overfit_count += 1

        pbo = round(overfit_count / max(1, total_combos), 4)
        matrix_id = hashlib.sha256(json.dumps(strategy_block_matrix, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        return {
            "status": "EVALUATED",
            "matrix_id": matrix_id,
            "candidate_count": n_strats,
            "block_count": s_blocks,
            "split_count": total_combos,
            "pbo": pbo,
            "max_pbo": max_pbo,
            "median_logit": round(float(np.median(logits)), 4) if logits else 0.0,
            "is_valid": pbo <= max_pbo,
        }

    @staticmethod
    def evaluate_regime_robustness(
        periodic_returns: List[float],
        market_volatility: Optional[List[float]] = None,
        lookback: int = 10,
        min_per_regime: int = 10,
    ) -> Dict[str, Any]:
        """
        Classifies each period into calm/normal/volatile using prior-only rolling quantiles of an
        independent market volatility series. Never infers regimes by splitting strategy returns in half.
        """
        if market_volatility is None or len(market_volatility) != len(periodic_returns) or len(periodic_returns) < lookback + (min_per_regime * 3):
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": "Independent market_volatility series unavailable or insufficient length",
                "is_valid": False,
            }

        regimes: Dict[str, List[float]] = {"calm": [], "normal": [], "volatile": []}
        regime_account_dds: Dict[str, List[float]] = {"calm": [], "normal": [], "volatile": []}
        episodes: Dict[str, List[List[float]]] = {"calm": [], "normal": [], "volatile": []}
        prev_label: Optional[str] = None
        account_eq = 1.0
        account_hwm = 1.0
        for t in range(lookback, len(periodic_returns)):
            prior_vol = [float(v) for v in market_volatility[max(0, t - lookback) : t] if math.isfinite(float(v))]
            curr_vol = float(market_volatility[t])
            curr_ret = float(periodic_returns[t])
            if not prior_vol or not math.isfinite(curr_vol) or not math.isfinite(curr_ret):
                prev_label = None
                continue
            account_eq *= max(0.0, 1.0 + curr_ret)
            if account_eq > account_hwm:
                account_hwm = account_eq
            dd_t = abs((account_eq / account_hwm) - 1.0) if account_hwm > 0 else 0.0

            q33 = float(np.quantile(prior_vol, 0.33))
            q67 = float(np.quantile(prior_vol, 0.67))
            if curr_vol <= q33:
                label = "calm"
            elif curr_vol >= q67:
                label = "volatile"
            else:
                label = "normal"
            regimes[label].append(curr_ret)
            regime_account_dds[label].append(dd_t)
            if label != prev_label:
                episodes[label].append([curr_ret])
            else:
                episodes[label][-1].append(curr_ret)
            prev_label = label

        counts = {k: len(v) for k, v in regimes.items()}
        episode_counts = {k: len(v) for k, v in episodes.items()}
        if any(c < min_per_regime for c in counts.values()):
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "threshold_method": "prior_rolling_terciles",
                "lookback": lookback,
                "regime_counts": counts,
                "episode_counts": episode_counts,
                "is_valid": False,
            }

        means = {k: round(float(np.mean(v)), 6) for k, v in regimes.items()}
        std_errors = {
            k: round(float(np.std(v, ddof=1) / math.sqrt(len(v))) if len(v) > 1 else 0.0, 6)
            for k, v in regimes.items()
        }
        max_dds = {
            k: round(max(vals) if vals else 0.0, 4)
            for k, vals in regime_account_dds.items()
        }
        episode_local_dds = {}
        for k, ep_list in episodes.items():
            worst_dd = 0.0
            for ep in ep_list:
                eq = np.concatenate([np.array([1.0], dtype=np.float64), np.cumprod(1.0 + np.array(ep, dtype=np.float64))])
                rm = np.maximum.accumulate(eq)
                dd = float(abs(np.min((eq / rm) - 1.0))) if len(eq) > 0 else 0.0
                if dd > worst_dd:
                    worst_dd = dd
            episode_local_dds[k] = round(worst_dd, 4)
        valid = all(m > -0.005 for m in means.values()) and all(d <= 0.15 for d in max_dds.values())
        return {
            "status": "EVALUATED",
            "threshold_method": "prior_rolling_terciles",
            "lookback": lookback,
            "min_per_regime": min_per_regime,
            "regime_counts": counts,
            "episode_counts": episode_counts,
            "regime_means": means,
            "regime_std_errors": std_errors,
            "regime_max_drawdowns": max_dds,
            "episode_local_drawdown": episode_local_dds,
            "is_valid": valid,
        }


class _ExperimentRegistryAdapter:
    """Explicit storage contract for ExperimentRegistry backends."""

    def record_trial(self, trial_doc: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def get_trial_count(self, strategy_family: Optional[str] = None, evaluation_status: str = "TESTED") -> int:
        raise NotImplementedError

    def list_candidate_trials(
        self,
        strategy_id: str,
        evaluation_status: str = "TESTED",
        eval_config_hash: Optional[str] = None,
        data_hash: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError


class _ConvexExperimentRegistryAdapter(_ExperimentRegistryAdapter):
    """Authoritative Convex-backed experiment registry adapter."""

    def __init__(self, convex_store: Any) -> None:
        if convex_store is None:
            raise RuntimeError("ConvexStore is required for Convex ExperimentRegistry mode.")
        self.convex = convex_store

    def record_trial(self, trial_doc: Dict[str, Any]) -> Dict[str, Any]:
        return self.convex.record_experiment_trial(trial_doc)

    def get_trial_count(self, strategy_family: Optional[str] = None, evaluation_status: str = "TESTED") -> int:
        return int(
            self.convex.count_experiment_trials(
                strategy_family=strategy_family,
                evaluation_status=evaluation_status,
            )
        )

    def list_candidate_trials(
        self,
        strategy_id: str,
        evaluation_status: str = "TESTED",
        eval_config_hash: Optional[str] = None,
        data_hash: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        import json
        out: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        page_limit = min(max(1, int(limit)), 200)
        while True:
            page = self.convex.query_experiment_candidates_page(
                strategy_id=strategy_id,
                evaluation_status=evaluation_status,
                eval_config_hash=eval_config_hash,
                data_hash=data_hash,
                cursor=cursor,
                limit=page_limit,
            )
            for r in page.get("items", []):
                try:
                    payload = json.loads(r.get("parameters_json", "{}"))
                except Exception:
                    continue
                params = payload.get("params") if isinstance(payload, dict) else None
                if not isinstance(params, dict):
                    continue
                data_win = str(r.get("data_window") or payload.get("data_window", "")).lower()
                if "holdout" in data_win:
                    continue
                sc = int(r.get("sample_count") if r.get("sample_count") is not None else payload.get("sample_count", 0))
                ev_st = str(r.get("evaluation_status") or ("TESTED" if sc > 0 else "PROPOSED"))
                if evaluation_status == "TESTED" and (ev_st != "TESTED" or sc <= 0):
                    continue
                out.append({
                    "experiment_id": r["experiment_id"],
                    "params": params,
                    "sharpe_ratio": float(r["sharpe_ratio"]),
                    "selected": bool(r.get("selected", 0)),
                    "sample_count": sc,
                    "evaluation_status": ev_st,
                    "eval_config_hash": r.get("eval_config_hash") or payload.get("eval_config_hash", ""),
                    "data_hash": r.get("data_hash") or payload.get("data_hash", ""),
                    "data_window": data_win,
                    "universe": payload.get("universe", []),
                    "timeframe": r.get("timeframe") or payload.get("timeframe", ""),
                    "created_at_utc": r.get("created_at_utc", ""),
                })
            if page["is_done"]:
                break
            nxt = page.get("continue_cursor")
            if not isinstance(nxt, str) or not nxt or nxt in seen_cursors:
                raise RuntimeError("Convex pagination stalled or missing cursor on queryExperimentCandidatesPage")
            seen_cursors.add(nxt)
            cursor = nxt
        return out


class _SQLiteExperimentRegistryAdapter(_ExperimentRegistryAdapter):
    """Explicit local/test-only SQLite adapter for ExperimentRegistry."""

    def __init__(self, ledger: Any = None, db_path: str = "data/sukoon_ledger.db") -> None:
        self.ledger = ledger
        self.db_path = db_path
        if self.ledger is None:
            import os
            import sqlite3
            if db_path == ":convex:":
                raise RuntimeError("Refusing to open ':convex:' with sqlite3.connect.")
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

    def record_trial(self, trial_doc: Dict[str, Any]) -> Dict[str, Any]:
        import json
        conn, should_close = self._get_conn()
        try:
            existing = conn.execute(
                "SELECT strategy_id, strategy_family, parameters_json, sharpe_ratio, max_drawdown, selected "
                "FROM experiment_registry WHERE experiment_id = ?",
                (trial_doc["experiment_id"],),
            ).fetchone()
            if existing is not None:
                same = (
                    existing[0] == trial_doc["strategy_id"]
                    and existing[1] == trial_doc["strategy_family"]
                    and existing[2] == trial_doc["parameters_json"]
                    and float(existing[3]) == float(trial_doc["sharpe_ratio"])
                    and float(existing[4]) == float(trial_doc["max_drawdown"])
                    and int(existing[5]) == int(trial_doc["selected"])
                )
                if not same:
                    raise ValueError(
                        f"EXPERIMENT_ID_CONFLICT: experiment_id={trial_doc['experiment_id']} exists with different canonical payload"
                    )
                return {"ok": True, "idempotent_retry": True, "experiment_id": trial_doc["experiment_id"]}
            conn.execute(
                """
                INSERT INTO experiment_registry (
                    experiment_id, strategy_id, strategy_family,
                    parameters_json, sharpe_ratio, max_drawdown,
                    selected, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trial_doc["experiment_id"],
                    trial_doc["strategy_id"],
                    trial_doc["strategy_family"],
                    trial_doc["parameters_json"],
                    float(trial_doc["sharpe_ratio"]),
                    float(trial_doc["max_drawdown"]),
                    int(trial_doc["selected"]),
                    trial_doc["created_at_utc"],
                ),
            )
            conn.commit()
            return {"ok": True, "idempotent_retry": False, "experiment_id": trial_doc["experiment_id"]}
        finally:
            if should_close:
                conn.close()

    def get_trial_count(self, strategy_family: Optional[str] = None, evaluation_status: str = "TESTED") -> int:
        import json
        conn, should_close = self._get_conn()
        try:
            if strategy_family:
                rows = conn.execute(
                    "SELECT parameters_json FROM experiment_registry WHERE strategy_family = ?",
                    (strategy_family,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT parameters_json FROM experiment_registry").fetchall()
            count = 0
            for r in rows:
                try:
                    p = json.loads(r[0])
                except Exception:
                    continue
                sc = int(p.get("sample_count", 0)) if isinstance(p, dict) else 0
                ev_st = str(p.get("evaluation_status") or ("TESTED" if sc > 0 else "PROPOSED"))
                if ev_st == evaluation_status and (evaluation_status != "TESTED" or sc > 0):
                    count += 1
            return count
        finally:
            if should_close:
                conn.close()

    def list_candidate_trials(
        self,
        strategy_id: str,
        evaluation_status: str = "TESTED",
        eval_config_hash: Optional[str] = None,
        data_hash: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        import json
        conn, should_close = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT experiment_id, parameters_json, sharpe_ratio, selected, created_at_utc "
                "FROM experiment_registry WHERE strategy_id = ? ORDER BY created_at_utc ASC",
                (strategy_id,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                try:
                    payload = json.loads(r[1])
                except Exception:
                    continue
                params = payload.get("params") if isinstance(payload, dict) else None
                if not isinstance(params, dict):
                    continue
                data_win = str(payload.get("data_window", "")).lower()
                if "holdout" in data_win:
                    continue
                sc = int(payload.get("sample_count", 0))
                ev_st = str(payload.get("evaluation_status") or ("TESTED" if sc > 0 else "PROPOSED"))
                if evaluation_status == "TESTED" and (ev_st != "TESTED" or sc <= 0):
                    continue
                if eval_config_hash and str(payload.get("eval_config_hash", "")) != eval_config_hash:
                    continue
                if data_hash and str(payload.get("data_hash", "")) != data_hash:
                    continue
                out.append({
                    "experiment_id": r[0],
                    "params": params,
                    "sharpe_ratio": float(r[2]),
                    "selected": bool(r[3]),
                    "sample_count": sc,
                    "evaluation_status": ev_st,
                    "eval_config_hash": str(payload.get("eval_config_hash", "")),
                    "data_hash": str(payload.get("data_hash", "")),
                    "data_window": data_win,
                    "universe": payload.get("universe", []),
                    "timeframe": str(payload.get("timeframe", "")),
                    "created_at_utc": r[4],
                })
            return out
        finally:
            if should_close:
                conn.close()


class ExperimentRegistry:
    """Durable registry of research hypothesis trials and proposals (Convex in deployed mode, SQLite in local/test)."""

    def __init__(self, ledger: Any = None, db_path: str = "data/sukoon_ledger.db") -> None:
        self.ledger = ledger
        self.db_path = db_path
        backend_type = getattr(ledger, "backend_type", "sqlite") if ledger is not None else "sqlite"
        if backend_type == "convex":
            convex_store = getattr(ledger, "convex", None)
            if convex_store is None:
                raise RuntimeError("Convex backend selected for ExperimentRegistry, but ledger.convex is None.")
            self._adapter: _ExperimentRegistryAdapter = _ConvexExperimentRegistryAdapter(convex_store)
        else:
            self._adapter = _SQLiteExperimentRegistryAdapter(ledger=ledger, db_path=db_path)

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
        code_version: str = "",
        strategy_version: str = "1.0.0",
        timeframe: str = "1Day",
        eval_config_hash: str = "default",
        data_hash: str = "",
        fill_model_version: str = "fill_cost_v3",
        evaluation_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        import hashlib
        import json
        from datetime import datetime, timezone
        if not code_version:
            from sukoon.core.convex_store import get_runtime_build_sha
            code_version = get_runtime_build_sha()

        resolved_status = evaluation_status or ("TESTED" if int(sample_count) > 0 else "PROPOSED")
        if resolved_status == "TESTED" and int(sample_count) <= 0:
            raise ValueError("TESTED experiment trial requires sample_count > 0; proposals must use evaluation_status='PROPOSED'.")

        norm_universe = sorted([str(u).upper() for u in symbol_universe])
        param_hash = hashlib.sha256(json.dumps(parameters, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        now_utc = datetime.now(timezone.utc).isoformat()
        payload = {
            "params": parameters,
            "parameter_hash": param_hash,
            "universe": norm_universe,
            "timeframe": timeframe,
            "eval_config_hash": eval_config_hash,
            "data_hash": data_hash,
            "fill_model_version": fill_model_version,
            "evaluation_status": resolved_status,
            "sample_count": int(sample_count),
            "deflated_sharpe_p_value": float(deflated_sharpe_p_value),
            "skewness": float(skewness),
            "kurtosis": float(kurtosis),
            "outcome": outcome or ("PROPOSED" if resolved_status == "PROPOSED" else ("SELECTED" if passed_validation else "REJECTED")),
            "data_window": data_window,
            "code_version": code_version,
        }
        trial_doc = {
            "experiment_id": experiment_id,
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "strategy_family": strategy_family,
            "parameters_json": json.dumps(payload, sort_keys=True),
            "parameter_hash": param_hash,
            "universe_json": json.dumps(norm_universe),
            "timeframe": timeframe,
            "eval_config_hash": eval_config_hash,
            "data_window": data_window,
            "data_hash": data_hash,
            "fill_model_version": fill_model_version,
            "code_revision": code_version,
            "evaluation_status": resolved_status,
            "sample_count": int(sample_count),
            "sharpe_ratio": float(observed_sharpe),
            "deflated_sharpe_json": json.dumps({"p_value": float(deflated_sharpe_p_value), "skewness": float(skewness), "kurtosis": float(kurtosis)}, sort_keys=True),
            "max_drawdown": float(max_drawdown),
            "outcome": payload["outcome"],
            "selected": 1 if (passed_validation and resolved_status == "TESTED") else 0,
            "created_at_utc": now_utc,
            "evaluated_at_utc": now_utc,
        }
        return self._adapter.record_trial(trial_doc)

    @staticmethod
    def compute_experiment_id(
        strategy_id: str,
        strategy_version: str,
        strategy_family: str,
        parameters: Dict[str, Any],
        data_window: str = "",
        eval_config: str = "default",
        universe: Optional[List[str]] = None,
        timeframe: str = "",
        data_hash: str = "",
        fill_model_version: str = "",
        code_revision: str = "",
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
                "universe": sorted([str(u).upper() for u in (universe or [])]),
                "timeframe": timeframe,
                "data_hash": data_hash,
                "fill_model_version": fill_model_version,
                "code_revision": code_revision,
            },
            sort_keys=True,
        )
        return f"exp-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:32]}"

    def get_trial_count(self, strategy_family: Optional[str] = None, evaluation_status: str = "TESTED") -> int:
        return self._adapter.get_trial_count(strategy_family=strategy_family, evaluation_status=evaluation_status)

    def list_candidate_trials(
        self,
        strategy_id: str,
        evaluation_status: str = "TESTED",
        eval_config_hash: Optional[str] = None,
        data_hash: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        return self._adapter.list_candidate_trials(
            strategy_id=strategy_id,
            evaluation_status=evaluation_status,
            eval_config_hash=eval_config_hash,
            data_hash=data_hash,
            limit=limit,
        )
