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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
