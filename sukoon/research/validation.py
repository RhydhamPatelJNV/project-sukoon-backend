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
    ) -> DeflatedSharpeResult:
        """
        Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR).
        Computes the probability that observed Sharpe exceeds expected maximum Sharpe of N trials.
        Uses honest full trial count unless a measured `trial_correlation_matrix` is supplied,
        in which case effective independent trials are computed via eigenvalue participation ratio.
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
        if trial_correlation_matrix is not None and len(trial_correlation_matrix) > 1:
            mat = np.array(trial_correlation_matrix, dtype=np.float64)
            if mat.ndim == 2 and mat.shape[0] == mat.shape[1] and np.all(np.isfinite(mat)):
                eigs = np.maximum(0.0, np.linalg.eigvalsh(mat))
                denom_eigs = float(np.sum(eigs ** 2))
                if denom_eigs > 1e-12:
                    n_eff = (float(np.sum(eigs)) ** 2) / denom_eigs
                    effective_trials = max(1, min(trials_count, int(round(n_eff))))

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
    def evaluate_cscv_pbo(
        strategy_block_matrix: Dict[str, List[List[float]]],
        n_splits: int = 8,
        min_candidates: int = 2,
        max_pbo: float = 0.50,
    ) -> Dict[str, Any]:
        """
        Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting (PBO)
        over a matrix of >=min_candidates candidate strategies evaluated on the same >=8 contiguous data blocks.
        """
        import hashlib
        import json
        from itertools import combinations

        if not isinstance(strategy_block_matrix, dict) or len(strategy_block_matrix) < max(2, min_candidates):
            return {
                "status": "INSUFFICIENT_EVIDENCE",
                "reason": f"Requires >= {max(2, min_candidates)} candidate strategies",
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
        if s_blocks < max(8, n_splits) or s_blocks % 2 != 0:
            return {"status": "INSUFFICIENT_EVIDENCE", "reason": f"Requires even >= 8 contiguous blocks, got {s_blocks}", "pbo": None, "is_valid": False}

        def _sharpe(vals: List[float]) -> float:
            if len(vals) < 2:
                return 0.0
            arr = np.array(vals, dtype=np.float64)
            sd = float(np.std(arr, ddof=1))
            return (float(np.mean(arr)) / sd) if sd > 1e-12 else 0.0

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
                is_scores[sid] = _sharpe(is_vals)
                oos_scores[sid] = _sharpe(oos_vals)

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

    def list_candidate_trials(self, strategy_id: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Returns persisted development-only candidate trials for `strategy_id` from experiment_registry."""
        import json
        conn, should_close = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT experiment_id, parameters_json, sharpe_ratio, selected, created_at_utc "
                "FROM experiment_registry WHERE strategy_id = ? ORDER BY created_at_utc ASC LIMIT ?",
                (strategy_id, int(limit)),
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
                out.append({
                    "experiment_id": r[0],
                    "params": params,
                    "sharpe_ratio": float(r[2]),
                    "selected": bool(r[3]),
                    "created_at_utc": r[4],
                })
            return out
        finally:
            if should_close:
                conn.close()
