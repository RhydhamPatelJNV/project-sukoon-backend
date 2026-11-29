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


class ConvexStore:
    """Authoritative Convex durable datastore client for Project Sukoon."""

    def __init__(
        self,
        convex_url: Optional[str] = None,
        deploy_key: Optional[str] = None,
        timeout_seconds: float = 10.0,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.convex_url = (convex_url or os.getenv("CONVEX_URL", "")).strip().rstrip("/")
        self.deploy_key = (
            deploy_key
            or os.getenv("CONVEX_DEPLOY_KEY", "")
            or os.getenv("CONVEX_ADMIN_KEY", "")
        ).strip()
        self.timeout_seconds = timeout_seconds
        if not self.convex_url or not self.convex_url.startswith("https://"):
            if not (client is not None and self.convex_url.startswith("http://")):
                raise ConvexStorageError(
                    "CONVEX_URL must be configured as an https://<deployment>.convex.cloud URL."
                )
        if not self.deploy_key:
            raise ConvexStorageError(
                "CONVEX_DEPLOY_KEY (or CONVEX_ADMIN_KEY) must be configured for durable Convex access."
            )
        self._client = client or httpx.Client(timeout=self.timeout_seconds)
        self._owns_client = client is None

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Convex {self.deploy_key}",
        }

    def _call(self, endpoint: str, path: str, args: Optional[Dict[str, Any]] = None) -> Any:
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
        return res

    def ensure_schema_migrations(self, target_version: int = 7) -> int:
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

    def save_strategy_reviews(self, reviews: list) -> None:
        """Persist specialist reviews (append-only, idempotent by review_id)."""
        if not reviews:
            return
        self.mutation("governance:saveStrategyReviews", {"reviews": reviews})

    def get_qualification_for_deploy(
        self,
        strategy_id: str,
        strategy_version: str,
        parameter_hash: str,
    ) -> Optional[Dict[str, Any]]:
        result = self.query(
            "governance:getQualificationForDeploy",
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "parameter_hash": parameter_hash,
            },
        )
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
        result = self.mutation("governance:saveQualificationAndConsumeHoldout", args)
        return result if isinstance(result, dict) else {"ok": True, "holdout_conflict": False}

    # ── Housekeeping ──────────────────────────────────────────────────────

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
