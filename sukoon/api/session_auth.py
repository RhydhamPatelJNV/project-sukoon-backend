"""
Project Sukoon — Signed HttpOnly Operator Session & CSRF Protection
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import Request, Response

SESSION_COOKIE_NAME = "sukoon_operator_session"
CSRF_HEADER_NAME = "X-Sukoon-CSRF-Token"

# Ephemeral per-process fallback used ONLY in LOCAL_DEVELOPMENT / testing when SUKOON_SESSION_SECRET is unset.
_LOCAL_EPHEMERAL_SESSION_SECRET = secrets.token_urlsafe(32)


def get_session_ttl_seconds() -> int:
    raw = os.getenv("SUKOON_SESSION_TTL_SECONDS", "3600").strip()
    try:
        val = int(raw)
        return max(300, min(val, 86400))
    except ValueError:
        return 3600


def get_session_signing_secret(deploy_env: str, is_placeholder_fn) -> Optional[str]:
    """
    Returns the HMAC-SHA256 signing secret for operator sessions.
    In DEPLOYED_PAPER / LIVE, SUKOON_SESSION_SECRET must be explicitly configured (>= 32 chars).
    """
    configured = os.getenv("SUKOON_SESSION_SECRET", "").strip()
    if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
        if is_placeholder_fn(configured):
            return None
        return configured
    if configured and not is_placeholder_fn(configured):
        return configured
    return _LOCAL_EPHEMERAL_SESSION_SECRET


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def create_session_token(signing_secret: str, ttl_seconds: Optional[int] = None) -> Tuple[str, Dict[str, Any]]:
    ttl = ttl_seconds if ttl_seconds is not None else get_session_ttl_seconds()
    now = int(time.time())
    exp = now + ttl
    payload = {
        "sub": "operator",
        "iat": now,
        "exp": exp,
        "jti": secrets.token_hex(12),
        "csrf": secrets.token_urlsafe(24),
    }
    body_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig = hmac.new(signing_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body_b64}.{sig}", payload


def verify_session_token(token: str, signing_secret: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Verifies signature and expiration of a session token.
    Returns (payload, None) on success, or (None, reason_code) on failure.
    """
    if not token or "." not in token:
        return None, "INVALID_SESSION"
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None, "INVALID_SESSION"
    body_b64, sig_hex = parts
    expected_sig = hmac.new(
        signing_secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig_hex, expected_sig):
        return None, "INVALID_SESSION"
    try:
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("sub") != "operator":
            return None, "INVALID_SESSION"
        exp = int(payload.get("exp", 0))
        if int(time.time()) >= exp:
            return None, "SESSION_EXPIRED"
        if not payload.get("csrf"):
            return None, "INVALID_SESSION"
        return payload, None
    except Exception:
        return None, "INVALID_SESSION"


def _is_https_request(request: Request, deploy_env: str) -> bool:
    if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
        return True
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def set_session_cookie(response: Response, request: Request, token: str, deploy_env: str, ttl_seconds: int) -> None:
    is_https = _is_https_request(request, deploy_env)
    samesite = os.getenv("SUKOON_COOKIE_SAMESITE", "none" if is_https else "lax").strip().lower()
    if samesite not in ("lax", "strict", "none"):
        samesite = "none" if is_https else "lax"
    if samesite == "none" and not is_https:
        samesite = "lax"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        secure=is_https,
        samesite=samesite,
        path="/",
    )


def clear_session_cookie(response: Response, request: Request, deploy_env: str) -> None:
    is_https = _is_https_request(request, deploy_env)
    samesite = os.getenv("SUKOON_COOKIE_SAMESITE", "none" if is_https else "lax").strip().lower()
    if samesite not in ("lax", "strict", "none"):
        samesite = "none" if is_https else "lax"
    if samesite == "none" and not is_https:
        samesite = "lax"
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        secure=is_https,
        httponly=True,
        samesite=samesite,
    )


def format_exp_utc(exp_ts: int) -> str:
    return datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat()


# Local in-process fallback stores when Convex is not active (e.g. local dev/testing)
_LOCAL_REVOKED_JTIS: Dict[str, int] = {}
_LOCAL_LOGIN_THROTTLE: Dict[str, Dict[str, int]] = {}


def revoke_session_jti(jti: str, exp_epoch: int, ledger: Any = None) -> None:
    now_epoch = int(time.time())
    if ledger is not None and getattr(ledger, "backend_type", "sqlite") == "convex" and getattr(ledger, "convex", None) is not None:
        ledger.convex.revoke_session(jti=jti, revoked_at_epoch=now_epoch, expires_at_epoch=exp_epoch)
        return
    _LOCAL_REVOKED_JTIS[jti] = exp_epoch
    # Opportunistic cleanup of expired local revocations
    for k in [k for k, v in _LOCAL_REVOKED_JTIS.items() if v < now_epoch]:
        _LOCAL_REVOKED_JTIS.pop(k, None)


def is_session_jti_revoked(jti: str, ledger: Any = None) -> bool:
    if not jti:
        return True
    if ledger is not None and getattr(ledger, "backend_type", "sqlite") == "convex" and getattr(ledger, "convex", None) is not None:
        # Fail closed on Convex outage: never trust a session if revocation state cannot be verified
        return ledger.convex.is_session_revoked(jti)
    exp = _LOCAL_REVOKED_JTIS.get(jti)
    if exp is None:
        return False
    return True


def _is_trusted_proxy_peer(peer_ip: str) -> bool:
    import ipaddress
    try:
        peer_addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False

    cidrs_raw = os.getenv("SUKOON_TRUSTED_PROXY_CIDRS", "").strip()
    if cidrs_raw:
        for entry in cidrs_raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            try:
                if peer_addr in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        return False

    if os.getenv("SUKOON_TRUSTED_INGRESS_GUARANTEED", "").strip() == "1":
        return True

    trust_env = os.getenv("SUKOON_TRUST_PROXY_HEADERS", "").strip() == "1" or os.getenv("RENDER", "").lower() == "true"
    if trust_env and (peer_addr.is_private or peer_addr.is_loopback):
        return True
    return False


def _client_throttle_key(request: Request) -> str:
    import ipaddress
    peer_ip = request.client.host if request.client else "degraded_unknown_peer"
    ip = peer_ip
    if _is_trusted_proxy_peer(peer_ip):
        cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            try:
                ip = str(ipaddress.ip_address(cf_ip))
            except ValueError:
                ip = peer_ip
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()[:24]


def check_login_throttle(request: Request, ledger: Any = None) -> Tuple[bool, int]:
    now_epoch = int(time.time())
    key = _client_throttle_key(request)
    if ledger is not None and getattr(ledger, "backend_type", "sqlite") == "convex" and getattr(ledger, "convex", None) is not None:
        res = ledger.convex.check_login_throttle(client_key=key, now_epoch=now_epoch)
        return bool(res.get("blocked", False)), int(res.get("retry_after_seconds", 0))
    entry = _LOCAL_LOGIN_THROTTLE.get(key)
    if not entry:
        return False, 0
    if entry["locked_until"] > now_epoch:
        return True, entry["locked_until"] - now_epoch
    return False, 0


def record_login_failure(request: Request, ledger: Any = None, max_attempts: int = 5, window_seconds: int = 300, cooldown_seconds: int = 300) -> Tuple[bool, int]:
    now_epoch = int(time.time())
    key = _client_throttle_key(request)
    if ledger is not None and getattr(ledger, "backend_type", "sqlite") == "convex" and getattr(ledger, "convex", None) is not None:
        res = ledger.convex.record_login_failure(
            client_key=key,
            now_epoch=now_epoch,
            max_attempts=max_attempts,
            window_seconds=window_seconds,
            cooldown_seconds=cooldown_seconds,
        )
        return bool(res.get("blocked", False)), int(res.get("retry_after_seconds", 0))
    entry = _LOCAL_LOGIN_THROTTLE.get(key)
    if not entry or (now_epoch - entry["first_failed"]) > window_seconds:
        _LOCAL_LOGIN_THROTTLE[key] = {"count": 1, "first_failed": now_epoch, "locked_until": 0}
        return False, 0
    entry["count"] += 1
    if entry["count"] >= max_attempts:
        entry["locked_until"] = now_epoch + cooldown_seconds
        return True, cooldown_seconds
    return False, 0


def reset_login_throttle(request: Request, ledger: Any = None) -> None:
    key = _client_throttle_key(request)
    if ledger is not None and getattr(ledger, "backend_type", "sqlite") == "convex" and getattr(ledger, "convex", None) is not None:
        ledger.convex.reset_login_throttle(client_key=key)
        return
    _LOCAL_LOGIN_THROTTLE.pop(key, None)
