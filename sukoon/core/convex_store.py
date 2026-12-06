"""
Project Sukoon — Durable Convex HTTP Storage Adapter
Provides synchronous, fail-closed access to a Convex deployment via HTTPS
(/api/query and /api/mutation) using httpx (zero extra native dependencies, <512 MB RAM).
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx


class ConvexStorageError(RuntimeError):
    """Raised when Convex storage configuration, connectivity, or mutation execution fails."""


def get_runtime_build_sha() -> str:
    """
    Returns the immutable deployed build identity (RENDER_GIT_COMMIT on Render,
    SUKOON_BUILD_SHA in explicit local/CI overrides). Fails closed in deployed modes
    if no build SHA is configured.
    """
    sha = os.getenv("RENDER_GIT_COMMIT", "").strip() or os.getenv("SUKOON_BUILD_SHA", "").strip()
    if sha:
        return sha
    deploy_env = os.getenv("SUKOON_DEPLOY_ENV", "").strip().upper()
    if not deploy_env and os.getenv("RENDER", "").lower() == "true":
        deploy_env = "DEPLOYED_PAPER"
    if deploy_env in ("DEPLOYED_PAPER", "LIVE") or os.getenv("RENDER", "").lower() == "true":
        raise RuntimeError("MISSING_BUILD_SHA: RENDER_GIT_COMMIT or SUKOON_BUILD_SHA is required in deployed mode.")
    return "local-dev"


class ConvexStore:
    """Authoritative Convex durable datastore client for Project Sukoon."""

    SUPPORTED_SCHEMA_VERSION = 8

    def __init__(
        self,
        convex_url: Optional[str] = None,
        deploy_key: Optional[str] = None,
        timeout_seconds: float = 10.0,
        client: Optional[httpx.Client] = None,
        gateway_secret: Optional[str] = None,
        site_url: Optional[str] = None,
    ) -> None:
        self.convex_url = (convex_url or os.getenv("CONVEX_URL", "")).strip().rstrip("/")
        self.site_url = (site_url or os.getenv("CONVEX_SITE_URL", "")).strip().rstrip("/")
        self.gateway_secret = (
            gateway_secret
            or os.getenv("SUKOON_CONVEX_GATEWAY_SECRET", "")
            or os.getenv("CONVEX_GATEWAY_SECRET", "")
        ).strip()
        self.deploy_key = (
            deploy_key
            or os.getenv("CONVEX_DEPLOY_KEY", "")
            or os.getenv("CONVEX_ADMIN_KEY", "")
        ).strip()
        self.timeout_seconds = timeout_seconds

        if not self.site_url and self.convex_url.endswith(".convex.cloud"):
            self.site_url = self.convex_url[: -len(".convex.cloud")] + ".convex.site"

        deploy_env = os.getenv("SUKOON_DEPLOY_ENV", "").strip().upper()
        if not deploy_env and os.getenv("RENDER", "").lower() == "true":
            deploy_env = "DEPLOYED_PAPER"
        is_deployed = deploy_env in ("DEPLOYED_PAPER", "LIVE")

        self.use_gateway = bool(self.gateway_secret and self.site_url)
        if is_deployed and not self.gateway_secret:
            raise ConvexStorageError(
                f"SUKOON_CONVEX_GATEWAY_SECRET must be configured in {deploy_env} mode (deploy-key runtime fallback is disabled)."
            )
        if is_deployed and not self.site_url:
            raise ConvexStorageError(
                f"CONVEX_SITE_URL (or valid *.convex.cloud CONVEX_URL) must be configured in {deploy_env} mode."
            )
        target_url = self.site_url if self.use_gateway else self.convex_url

        if not target_url or not target_url.startswith("https://"):
            if not (client is not None and target_url.startswith("http://")):
                raise ConvexStorageError(
                    "CONVEX_URL (or CONVEX_SITE_URL) must be configured as an https:// URL."
                )
        if not self.use_gateway and not self.deploy_key:
            raise ConvexStorageError(
                "SUKOON_CONVEX_GATEWAY_SECRET (preferred) or CONVEX_DEPLOY_KEY (local dev only) must be configured for durable Convex access."
            )
        self._client = client or httpx.Client(timeout=self.timeout_seconds)
        self._owns_client = client is None

    def _headers(self) -> Dict[str, str]:
        if self.use_gateway:
            return {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.gateway_secret}",
            }
        return {
            "Content-Type": "application/json",
            "Authorization": f"Convex {self.deploy_key}",
        }

    def _call(self, endpoint: str, path: str, args: Optional[Dict[str, Any]] = None) -> Any:
        if self.use_gateway:
            url = f"{self.site_url}/api/sukoon/rpc"
            payload: Dict[str, Any] = {"op": path, "args": args or {}}
        else:
            url = f"{self.convex_url}/api/{endpoint}"
            payload = {"path": path, "args": args or {}, "format": "json"}
        try:
            resp = self._client.post(url, json=payload, headers=self._headers())
        except Exception as exc:
            raise ConvexStorageError(f"Convex {endpoint} '{path}' network error: {exc}") from exc

        if resp.status_code >= 400:
            raise ConvexStorageError(
                f"Convex {endpoint} '{path}' HTTP {resp.status_code}: {resp.text[:300]}"
            )
        try:
            body = resp.json()
        except Exception as exc:
            raise ConvexStorageError(f"Convex {endpoint} '{path}' invalid JSON response: {exc}") from exc

        if body.get("status") != "success":
            raise ConvexStorageError(
                f"Convex {endpoint} '{path}' failed: {body.get('errorMessage') or body}"
            )
        return body.get("value")

    def query(self, path: str, args: Optional[Dict[str, Any]] = None) -> Any:
        return self._call("query", path, args)

    def mutation(self, path: str, args: Optional[Dict[str, Any]] = None) -> Any:
        return self._call("mutation", path, args)

    def ping(self) -> Dict[str, Any]:
        res = self.query("sukoon:ping", {})
        if not isinstance(res, dict) or not res.get("ok"):
            raise ConvexStorageError(f"Convex ping returned unexpected response: {res}")
        remote_ver = int(res.get("schema_version", 0) or 0)
        if remote_ver > self.SUPPORTED_SCHEMA_VERSION:
            raise ConvexStorageError(
                f"Unsupported future Convex schema version {remote_ver} > {self.SUPPORTED_SCHEMA_VERSION}; failing closed."
            )
        return res

    def ensure_schema_migrations(self, target_version: int = 8) -> int:
        if target_version > self.SUPPORTED_SCHEMA_VERSION:
            raise ConvexStorageError(
                f"Target schema version {target_version} exceeds supported version {self.SUPPORTED_SCHEMA_VERSION}."
            )
        self.ping()
        now_iso = datetime.now(timezone.utc).isoformat()
        for ver in range(1, target_version + 1):
            self.mutation("sukoon:ensureSchemaVersion", {"version": ver, "applied_at_utc": now_iso})
        return target_version

    # ── Strategy lifecycle ────────────────────────────────────────────────

    def upsert_strategy_lifecycle(
        self,
        strategy_id: str,
        lifecycle: str,
        payload_json: str,
        updated_at_utc: str,
    ) -> None:
        self.mutation(
            "governance:upsertStrategyLifecycle",
            {
                "strategy_id": strategy_id,
                "lifecycle": lifecycle,
                "payload_json": payload_json,
                "updated_at_utc": updated_at_utc,
            },
        )

    def list_strategy_lifecycles(self) -> list:
        result = self.query("governance:listStrategyLifecycles", {})
        return result if isinstance(result, list) else []

    def save_strategy_reviews(self, reviews: list) -> int:
        """Persist specialist reviews (append-only, idempotent by review_id). Returns newly saved count."""
        if not reviews:
            return 0
        res = self.mutation("governance:saveStrategyReviews", {"reviews": reviews})
        return int((res or {}).get("saved", 0))

    def list_strategy_reviews(self, strategy_id: str, limit: int = 50) -> list:
        res = self.query("governance:listStrategyReviewsByStrategy", {"strategy_id": strategy_id, "limit": limit})
        return res if isinstance(res, list) else []

    def revoke_session(self, jti: str, revoked_at_epoch: int, expires_at_epoch: int) -> None:
        self.mutation(
            "sukoon:revokeSession",
            {"jti": jti, "revoked_at_epoch": revoked_at_epoch, "expires_at_epoch": expires_at_epoch},
        )

    def is_session_revoked(self, jti: str) -> bool:
        res = self.query("sukoon:isSessionRevoked", {"jti": jti})
        return bool((res or {}).get("revoked", False))

    def check_login_throttle(self, client_key: str, now_epoch: int) -> Dict[str, Any]:
        res = self.query("sukoon:checkLoginThrottle", {"client_key": client_key, "now_epoch": now_epoch})
        return res if isinstance(res, dict) else {"blocked": False, "retry_after_seconds": 0, "failed_attempts": 0}

    def record_login_failure(
        self,
        client_key: str,
        now_epoch: int,
        max_attempts: int = 5,
        window_seconds: int = 300,
        cooldown_seconds: int = 300,
    ) -> Dict[str, Any]:
        res = self.mutation(
            "sukoon:recordLoginFailure",
            {
                "client_key": client_key,
                "now_epoch": now_epoch,
                "max_attempts": max_attempts,
                "window_seconds": window_seconds,
                "cooldown_seconds": cooldown_seconds,
            },
        )
        return res if isinstance(res, dict) else {"blocked": False, "failed_attempts": 1, "retry_after_seconds": 0}

    def reset_login_throttle(self, client_key: str) -> None:
        self.mutation("sukoon:resetLoginThrottle", {"client_key": client_key})

    def get_qualification_for_deploy(
        self,
        strategy_id: str,
        strategy_version: str,
        parameter_hash: str,
        code_version: Optional[str] = None,
        backtest_config_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        args: Dict[str, Any] = {
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "parameter_hash": parameter_hash,
        }
        if code_version is not None:
            args["code_version"] = code_version
        if backtest_config_hash is not None:
            args["backtest_config_hash"] = backtest_config_hash
        result = self.query("governance:getQualificationForDeploy", args)
        return result if isinstance(result, dict) else None

    def get_qualification_and_lifecycle(
        self,
        qualification_id: str,
        strategy_id: str,
    ) -> Dict[str, Any]:
        result = self.query(
            "governance:getQualificationAndLifecycle",
            {"qualification_id": qualification_id, "strategy_id": strategy_id},
        )
        return result if isinstance(result, dict) else {"qual": None, "lifecycle": None}

    def save_qualification_and_consume_holdout(
        self,
        qualification_id: str,
        strategy_id: str,
        strategy_version: str,
        parameter_hash: str,
        experiment_id: str,
        backtest_config_hash: str,
        code_version: str,
        decision: str,
        payload_json: str,
        evaluated_at_utc: str,
        attempt_id: str,
        holdout_key: Optional[str] = None,
        reservation_id: Optional[str] = None,
        dataset_manifest_id: Optional[str] = None,
        start_epoch_ms: Optional[int] = None,
        end_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        args: Dict[str, Any] = {
            "qualification_id": qualification_id,
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "parameter_hash": parameter_hash,
            "experiment_id": experiment_id,
            "backtest_config_hash": backtest_config_hash,
            "code_version": code_version,
            "decision": decision,
            "payload_json": payload_json,
            "evaluated_at_utc": evaluated_at_utc,
            "attempt_id": attempt_id,
        }
        if holdout_key is not None:
            args["holdout_key"] = holdout_key
        if reservation_id is not None:
            args["reservation_id"] = reservation_id
        if dataset_manifest_id is not None:
            args["dataset_manifest_id"] = dataset_manifest_id
        if start_epoch_ms is not None:
            args["start_epoch_ms"] = int(start_epoch_ms)
        if end_epoch_ms is not None:
            args["end_epoch_ms"] = int(end_epoch_ms)
        result = self.mutation("governance:saveQualificationAndConsumeHoldout", args)
        return result if isinstance(result, dict) else {"ok": True, "holdout_conflict": False}

    def reserve_holdout(
        self,
        holdout_key: str,
        reservation_id: str,
        strategy_id: str,
        strategy_version: str,
        parameter_hash: str,
        dataset_manifest_id: str,
        start_epoch_ms: int,
        end_epoch_ms: int,
        embargo_ms: int,
        reserved_at_utc: str,
    ) -> Dict[str, Any]:
        result = self.mutation(
            "governance:reserveHoldout",
            {
                "holdout_key": holdout_key,
                "reservation_id": reservation_id,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "parameter_hash": parameter_hash,
                "dataset_manifest_id": dataset_manifest_id,
                "start_epoch_ms": int(start_epoch_ms),
                "end_epoch_ms": int(end_epoch_ms),
                "embargo_ms": int(embargo_ms),
                "reserved_at_utc": reserved_at_utc,
            },
        )
        return result if isinstance(result, dict) else {"reserved": False, "conflict": True}

    def finalize_holdout(
        self,
        holdout_key: str,
        reservation_id: str,
        state: str,
        finalized_at_utc: str,
        qualification_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        args: Dict[str, Any] = {
            "holdout_key": holdout_key,
            "reservation_id": reservation_id,
            "state": state,
            "finalized_at_utc": finalized_at_utc,
        }
        if qualification_id is not None:
            args["qualification_id"] = qualification_id
        result = self.mutation("governance:finalizeHoldout", args)
        return result if isinstance(result, dict) else {"ok": True}

    def record_experiment_trial(self, trial_doc: Dict[str, Any]) -> Dict[str, Any]:
        result = self.mutation("governance:recordExperimentTrial", trial_doc)
        if not isinstance(result, dict) or "experiment_id" not in result:
            raise ConvexStorageError("Invalid response contract from governance:recordExperimentTrial")
        return result

    def count_experiment_trials(
        self,
        strategy_family: Optional[str] = None,
        evaluation_status: str = "TESTED",
    ) -> int:
        total = 0
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        while True:
            args: Dict[str, Any] = {"evaluation_status": evaluation_status, "cursor": cursor, "limit": 200}
            if strategy_family is not None:
                args["strategy_family"] = strategy_family
            page = self.query("governance:countExperimentTrials", args)
            if not isinstance(page, dict) or not isinstance(page.get("count"), int) or not isinstance(page.get("is_done"), bool):
                raise ConvexStorageError("Invalid response contract from governance:countExperimentTrials")
            total += int(page["count"])
            if page["is_done"]:
                break
            nxt = page.get("continue_cursor")
            if not isinstance(nxt, str) or not nxt or nxt in seen_cursors:
                raise ConvexStorageError("Convex pagination stalled or repeated cursor on governance:countExperimentTrials")
            seen_cursors.add(nxt)
            cursor = nxt
        return total

    def query_experiment_candidates_page(
        self,
        strategy_id: str,
        evaluation_status: str = "TESTED",
        eval_config_hash: Optional[str] = None,
        data_hash: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        args: Dict[str, Any] = {
            "strategy_id": strategy_id,
            "evaluation_status": evaluation_status,
            "cursor": cursor,
            "limit": int(limit),
        }
        if eval_config_hash is not None:
            args["eval_config_hash"] = eval_config_hash
        if data_hash is not None:
            args["data_hash"] = data_hash
        page = self.query("governance:queryExperimentCandidatesPage", args)
        if (
            not isinstance(page, dict)
            or not isinstance(page.get("items"), list)
            or not isinstance(page.get("is_done"), bool)
        ):
            raise ConvexStorageError("Invalid response contract from governance:queryExperimentCandidatesPage")
        return page

    # ── Housekeeping ──────────────────────────────────────────────────────

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
