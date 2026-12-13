"""
Project Sukoon — FastAPI Control Plane & Telemetry Backend
Implements REST and SSE endpoints versioned under /api/v1 complying with System Architecture §5, §6, §7.
Includes persistent SQLite ledger, persistent paper portfolio, and autonomous quantitative trader loop.
"""
from __future__ import annotations

import hmac
import os
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import httpx
import psutil
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from sukoon.api.session_auth import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    check_login_throttle,
    clear_session_cookie,
    create_session_token,
    format_exp_utc,
    get_session_signing_secret,
    get_session_ttl_seconds,
    is_session_jti_revoked,
    record_login_failure,
    reset_login_throttle,
    revoke_session_jti,
    set_session_cookie,
    verify_session_token,
)

from sukoon.core.clock import USMarketCalendar
from sukoon.core.convex_store import ConvexStorageError
from sukoon.core.events import EventEnvelope, EventType
from sukoon.core.ledger import EventLedger
from sukoon.cortex.catalog import get_specialist, list_all_specialists
from sukoon.cortex.runtime import CortexRuntime, CortexRuntimeError
from sukoon.cortex.specialist_monitor import SpecialistMonitor
from sukoon.data.symbols import SymbolMaster
from sukoon.data.quality import DataQualityEngine
from sukoon.guardian.engine import SukoonGuardianEngine
from sukoon.guardian.models import GuardianPolicy
from sukoon.ops.autonomous_trader import AutonomousTrader
from sukoon.ops.execution_control import ExecutionControl, ExecutionReadinessGate, is_placeholder_secret
from sukoon.ops.telegram import TelegramAlertDispatcher
from sukoon.ops.safe_mode import SystemStateManager, IncidentClass, SafeModeManager
from sukoon.adapters.finnhub_news import FinnhubNewsAdapter
from sukoon.evolution.strategy_manager import StrategyEvolutionManager
from sukoon.orders.models import Order, OrderAction, OrderType
from sukoon.orders.paper_adapter import PaperPortfolio, PersistenceError

# Initialize FastAPI App
app = FastAPI(
    title="Project Sukoon Backend",
    version="1.0.0",
    description="Deterministic Quantitative Research, Risk Governance, and Paper Trading Platform"
)

# Explicit CORS allowlist (no wildcard, no localhost in deployed defaults)
def build_allowed_cors_origins() -> List[str]:
    deploy_env = os.getenv("SUKOON_DEPLOY_ENV", "").strip().upper()
    if not deploy_env and os.getenv("RENDER", "").lower() == "true":
        deploy_env = "DEPLOYED_PAPER"
    extra = [o.strip() for o in os.getenv("SUKOON_CORS_ORIGINS", "").split(",") if o.strip() and o.strip() != "*"]
    if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
        base = [
            "https://sukoon-m98f.onrender.com",
            "https://project-sukoon-dashboard.vercel.app",
        ]
    else:
        base = [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://sukoon-m98f.onrender.com",
            "https://project-sukoon-dashboard.vercel.app",
        ]
    seen = set()
    origins: List[str] = []
    for o in [*base, *extra]:
        if o not in seen:
            seen.add(o)
            origins.append(o)
    return origins


ALLOWED_CORS_ORIGINS = build_allowed_cors_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Sukoon-Operator-Key", "X-Sukoon-CSRF-Token"],
)

# Persistent storage configuration
BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.getenv("SUKOON_DATA_DIR", os.path.join(BACKEND_ROOT, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
LEDGER_DB_PATH = os.path.join(DATA_DIR, "sukoon_ledger.db")
PORTFOLIO_PATH = os.path.join(DATA_DIR, "paper_portfolio.json")
STRATEGY_PATH = os.path.join(DATA_DIR, "strategies_lifecycle.json")
SYSTEM_STATE_PATH = os.path.join(DATA_DIR, "system_state.json")

# Shared durable service state (backed by SQLite ledger & disk persistence - Section 24.1 & 28.6)
ledger = EventLedger(LEDGER_DB_PATH, database_url=os.getenv("SUKOON_DATABASE_URL"))
state_mgr = SystemStateManager(persistence_path=SYSTEM_STATE_PATH, ledger=ledger)
symbol_master = SymbolMaster()
data_quality_engine = DataQualityEngine()
guardian = SukoonGuardianEngine(symbol_master=symbol_master)
if state_mgr.safe_mode:
    guardian.kill_switch.engage(state_mgr._state.get("safe_mode_reason", "Durable safe mode active"), triggered_by="STATE_RELOAD")

cortex_runtime = CortexRuntime()
paper_portfolio = PaperPortfolio(initial_cash=100000.0, persistence_path=PORTFOLIO_PATH, ledger=ledger)
strategy_evolution_mgr = StrategyEvolutionManager(persistence_path=STRATEGY_PATH, ledger=ledger, cortex_runtime=cortex_runtime)
specialist_monitor = SpecialistMonitor()
telegram_dispatcher = TelegramAlertDispatcher(ledger=ledger)
news_adapter = FinnhubNewsAdapter()

def get_deployment_classification() -> str:
    """Classifies runtime into LOCAL_DEVELOPMENT, DEPLOYED_PAPER, or LIVE."""
    env_mode = os.getenv("SUKOON_ENV", "PAPER").upper()
    if env_mode in ("LIVE", "PRODUCTION"):
        return "LIVE"
    explicit_deploy = os.getenv("SUKOON_DEPLOY_ENV", "").upper()
    if explicit_deploy in ("DEPLOYED_PAPER", "LIVE", "LOCAL_DEVELOPMENT"):
        return explicit_deploy
    if os.getenv("RENDER", "").lower() == "true" or os.getenv("SUKOON_DEPLOYED", "").lower() == "true":
        return "DEPLOYED_PAPER"
    return "LOCAL_DEVELOPMENT"

readiness_gate = ExecutionReadinessGate(
    state_mgr=state_mgr,
    portfolio=paper_portfolio,
    guardian=guardian,
    ledger=ledger,
    telegram=telegram_dispatcher,
    deploy_classifier=get_deployment_classification,
)
execution_control = ExecutionControl(
    state_mgr=state_mgr,
    portfolio=paper_portfolio,
    guardian=guardian,
    ledger=ledger,
    readiness_gate=readiness_gate,
)

# Instantiate Autonomous Trader Agent with Strategy Evolution Manager, ExecutionControl & Telegram
autonomous_trader = AutonomousTrader(
    portfolio=paper_portfolio,
    guardian=guardian,
    ledger=ledger,
    evolution_mgr=strategy_evolution_mgr,
    scan_interval_seconds=30,
    telegram_dispatcher=telegram_dispatcher,
    data_quality_engine=data_quality_engine,
    execution_control=execution_control,
    specialist_monitor=specialist_monitor,
    deploy_classifier=get_deployment_classification,
)

@app.on_event("startup")
async def on_startup() -> None:
    """Executes strict startup recovery lifecycle, Telegram verification, and starts research loop."""
    if telegram_dispatcher.is_configured:
        try:
            alert = telegram_dispatcher.dispatch(
                severity="INFO",
                title="System Startup",
                body=f"Project Sukoon Control Plane booting in {state_mgr.environment} mode (SafeMode={state_mgr.safe_mode}, Paused={state_mgr.is_paused}).",
                alert_key="system_startup",
            )
            readiness_gate.telegram_startup_verified = alert.telegram_dispatched
        except Exception:
            readiness_gate.telegram_startup_verified = False

    if hasattr(telegram_dispatcher, "start_retry_worker"):
        telegram_dispatcher.start_retry_worker()

    recovery_res = execution_control.run_startup_recovery()
    if recovery_res.final_state != "EXECUTION_ENABLED":
        print(f"[StartupRecovery] Execution remains DISABLED at {recovery_res.stage_reached}: {recovery_res.errors}")

    import asyncio
    autonomous_trader.bind_event_loop(asyncio.get_running_loop())
    mon_state = autonomous_trader.restore_monitor_state()
    if mon_state.get("state") == "RUNNING":
        autonomous_trader.start_background_task()

@app.on_event("shutdown")
async def on_shutdown() -> None:
    """Gracefully halts the autonomous trader task without overwriting persisted monitor preference."""
    task = autonomous_trader._task
    autonomous_trader._task = None
    if task is not None and not task.done():
        task.cancel()
    if hasattr(telegram_dispatcher, "stop_retry_worker"):
        telegram_dispatcher.stop_retry_worker()
    paper_portfolio._save_to_disk()
    strategy_evolution_mgr.save_to_disk()
    state_mgr._save_to_disk()

def require_operator_auth(request: Request) -> str:
    """
    Enforces strict server-side authentication on sensitive routes (Section 7 & 8).
    Uses SUKOON_OPERATOR_API_KEY exclusively (no shared fallback with Guardian secret).
    """
    deploy_env = get_deployment_classification()
    configured_key = os.getenv("SUKOON_OPERATOR_API_KEY")
    guardian_key = os.getenv("SUKOON_GUARDIAN_SECRET_KEY", "")

    if configured_key and guardian_key and hmac.compare_digest(configured_key.strip(), guardian_key.strip()):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Security misconfiguration: operator and Guardian secrets must be independent."
        )

    if deploy_env in ("DEPLOYED_PAPER", "LIVE"):
        if is_placeholder_secret(configured_key):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"SUKOON_OPERATOR_API_KEY missing or insecure in {deploy_env} environment."
            )
    else:
        if is_placeholder_secret(configured_key):
            if os.getenv("SUKOON_ALLOW_LOCAL_DEV_AUTH_BYPASS") == "1" or os.getenv("SUKOON_TESTING") == "1":
                return "LOCAL_DEV_EXPLICIT_BYPASS"
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Operator authentication required (set SUKOON_OPERATOR_API_KEY)."
            )

    provided = request.headers.get("X-Sukoon-Operator-Key", "")
    if not provided:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()

    if provided:
        if guardian_key and hmac.compare_digest(provided, guardian_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Guardian secret cannot be used as operator authentication credentials."
            )

        if not hmac.compare_digest(provided, configured_key or ""):
            ledger.append(EventEnvelope.create(
                event_type=EventType.GUARDIAN_VETOED,
                source="api_auth_gate",
                environment=state_mgr.environment,
                payload={"path": str(request.url.path), "reason": "INVALID_OPERATOR_AUTH"}
            ))
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid operator authentication credentials."
            )
        return "AUTHENTICATED_OPERATOR"

    # Fall back to signed HttpOnly operator session cookie (dashboard browser flow)
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not cookie_token:
        ledger.append(EventEnvelope.create(
            event_type=EventType.GUARDIAN_VETOED,
            source="api_auth_gate",
            environment=state_mgr.environment,
            payload={"path": str(request.url.path), "reason": "MISSING_OPERATOR_AUTH"}
        ))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing operator authentication credentials."
        )

    signing_secret = get_session_signing_secret(deploy_env, is_placeholder_secret)
    if not signing_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"SUKOON_SESSION_SECRET missing or insecure in {deploy_env} environment."
        )

    session_payload, err_code = verify_session_token(cookie_token, signing_secret)
    if not session_payload:
        detail_msg = (
            "Operator session expired. Please sign in again."
            if err_code == "SESSION_EXPIRED"
            else "Invalid operator session. Please sign in again."
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail_msg,
        )

    if is_session_jti_revoked(str(session_payload.get("jti", "")), ledger=ledger):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Operator session has been revoked. Please sign in again.",
        )

    if request.method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        csrf_header = request.headers.get(CSRF_HEADER_NAME, "").strip()
        if not csrf_header or not hmac.compare_digest(csrf_header, str(session_payload.get("csrf", ""))):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF token missing or invalid.",
            )

    return "AUTHENTICATED_OPERATOR_SESSION"


class OperatorLoginRequest(BaseModel):
    operator_key: str = Field(..., min_length=1, max_length=512)


@app.post("/api/v1/auth/login")
def operator_login(req: OperatorLoginRequest, request: Request, response: Response) -> Dict[str, Any]:
    """Validates operator credential server-side and issues a signed HttpOnly session cookie."""
    blocked, retry_after = check_login_throttle(request, ledger=ledger)
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Retry after {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )

    deploy_env = get_deployment_classification()
    configured_key = os.getenv("SUKOON_OPERATOR_API_KEY")
    guardian_key = os.getenv("SUKOON_GUARDIAN_SECRET_KEY", "")

    if configured_key and guardian_key and hmac.compare_digest(configured_key.strip(), guardian_key.strip()):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Security misconfiguration: operator and Guardian secrets must be independent.",
        )

    if is_placeholder_secret(configured_key):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"SUKOON_OPERATOR_API_KEY missing or insecure in {deploy_env} environment.",
        )

    signing_secret = get_session_signing_secret(deploy_env, is_placeholder_secret)
    if not signing_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"SUKOON_SESSION_SECRET missing or insecure in {deploy_env} environment.",
        )

    candidate = req.operator_key.strip()
    if guardian_key and hmac.compare_digest(candidate, guardian_key.strip()):
        record_login_failure(request, ledger=ledger)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Guardian secret cannot be used as operator login credential.",
        )

    if not hmac.compare_digest(candidate, (configured_key or "").strip()):
        record_login_failure(request, ledger=ledger)
        ledger.append(EventEnvelope.create(
            event_type=EventType.GUARDIAN_VETOED,
            source="api_auth_gate",
            environment=state_mgr.environment,
            payload={"path": "/api/v1/auth/login", "reason": "INVALID_OPERATOR_LOGIN"},
        ))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid operator authentication credentials.",
        )

    reset_login_throttle(request, ledger=ledger)
    ttl = get_session_ttl_seconds()
    token, payload = create_session_token(signing_secret, ttl_seconds=ttl)
    set_session_cookie(response, request, token, deploy_env, ttl)
    return {
        "authenticated": True,
        "auth_method": "cookie",
        "expires_at_utc": format_exp_utc(int(payload["exp"])),
        "csrf_token": payload["csrf"],
    }


@app.get("/api/v1/auth/session")
def operator_session_status(request: Request) -> Dict[str, Any]:
    """Checks current operator session cleanly without emitting 401 errors on initial load."""
    deploy_env = get_deployment_classification()
    configured_key = os.getenv("SUKOON_OPERATOR_API_KEY")

    # Header-based auth check (if caller uses server-to-server headers)
    provided = request.headers.get("X-Sukoon-Operator-Key", "")
    if provided and not is_placeholder_secret(configured_key) and hmac.compare_digest(provided, configured_key or ""):
        return {"authenticated": True, "auth_method": "header", "expires_at_utc": None, "csrf_token": None}

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not cookie_token:
        return {"authenticated": False, "auth_method": None, "reason": "UNAUTHENTICATED"}

    signing_secret = get_session_signing_secret(deploy_env, is_placeholder_secret)
    if not signing_secret:
        return {"authenticated": False, "auth_method": None, "reason": "SESSION_SECRET_UNCONFIGURED"}

    payload, err_code = verify_session_token(cookie_token, signing_secret)
    if not payload:
        return {"authenticated": False, "auth_method": None, "reason": err_code or "INVALID_SESSION"}
    if is_session_jti_revoked(str(payload.get("jti", "")), ledger=ledger):
        return {"authenticated": False, "auth_method": None, "reason": "SESSION_REVOKED"}

    return {
        "authenticated": True,
        "auth_method": "cookie",
        "expires_at_utc": format_exp_utc(int(payload["exp"])),
        "csrf_token": payload["csrf"],
    }


@app.post("/api/v1/auth/logout")
def operator_logout(request: Request, response: Response) -> Dict[str, Any]:
    """Revokes the current session jti and clears the HttpOnly operator session cookie."""
    deploy_env = get_deployment_classification()
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if cookie_token:
        signing_secret = get_session_signing_secret(deploy_env, is_placeholder_secret)
        if signing_secret:
            payload, _ = verify_session_token(cookie_token, signing_secret)
            if payload:
                csrf_header = request.headers.get(CSRF_HEADER_NAME, "").strip()
                if not csrf_header or not hmac.compare_digest(csrf_header, str(payload.get("csrf", ""))):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="CSRF token missing or invalid.",
                    )
                try:
                    revoke_session_jti(
                        jti=str(payload.get("jti", "")),
                        exp_epoch=int(payload.get("exp", 0)),
                        ledger=ledger,
                    )
                except Exception:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Unable to persist session revocation; logout failed closed.",
                    )
    clear_session_cookie(response, request, deploy_env)
    return {"authenticated": False}

# --- Request / Response Models ---
class SystemPauseRequest(BaseModel):
    reason: str
    authorized_by: str

class SafeModeRequest(BaseModel):
    reason: str
    triggered_by: str

class PaperOrderRequest(BaseModel):
    strategy_id: str
    strategy_version: str
    symbol: str
    action: OrderAction
    quantity: int
    limit_price: float
    order_type: OrderType = OrderType.LIMIT
    idempotency_key: str

@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "name": "Project Sukoon Production Control Plane",
        "status": "OPERATIONAL",
        "environment": os.getenv("SUKOON_ENV", "PAPER"),
        "documentation": "/docs",
        "telemetry": "/api/v1/system/resources",
        "health": "/api/v1/system/health",
        "autonomous_agent": "/api/v1/autonomous/status"
    }

# ==========================================
# 1. System Health & Resource Endpoints
# ==========================================

@app.get("/api/v1/system/health")
def get_system_health() -> Dict[str, Any]:
    """Minimal public liveness/health check disclosing no secrets, paths, or operational internals."""
    return {
        "status": "HEALTHY" if not state_mgr.safe_mode else "SAFE_MODE",
        "environment": state_mgr.environment,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

@app.get("/api/v1/system/state")
def get_system_state(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Returns durable operational state (authenticated)."""
    return state_mgr.to_dict()

@app.get("/api/v1/system/readiness")
def get_system_readiness(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    res = readiness_gate.evaluate().to_dict()
    active_syms = symbol_master.list_active_symbols()
    cortex_info = cortex_runtime.check_connectivity(force=False)
    is_render = os.getenv("RENDER", "").lower() == "true"
    continuous_ok = (not is_render) or (os.getenv("SUKOON_CONTINUOUS_RUNTIME_VERIFIED", "0") == "1")
    from sukoon.core.convex_store import get_runtime_build_sha
    try:
        build_sha = get_runtime_build_sha()
    except RuntimeError:
        build_sha = "MISSING_BUILD_SHA"
    res.update({
        "build_sha": build_sha,
        "database": "CONNECTED" if res["checks"].get("storage_verification") == "PASS" and res["checks"].get("ledger_recovery") == "PASS" else "ERROR",
        "database_backend": getattr(ledger, "backend_type", "sqlite"),
        "groq_cloud_runtime": cortex_info["status"],
        "cortex": cortex_info,
        "symbol_master": f"READY ({len(active_syms)} symbols)" if active_syms else "EMPTY",
        "guardian_engine": "OPERATIONAL" if not guardian.kill_switch.is_active else "KILL_SWITCH_ENGAGED",
        "kill_switch_active": guardian.kill_switch.is_active,
        "kill_switch_reason": guardian.kill_switch.trigger_reason,
        "kill_switch_incidents": ledger.list_kill_switch_incidents(limit=10) if hasattr(ledger, "list_kill_switch_incidents") else [],
        "durable_backend": getattr(ledger, "backend_type", "sqlite"),
        "recovery_requirements": [
            r for r in res.get("blocking_reasons", [])
            if not r.startswith("Guardian kill-switch active:") and not r.startswith("System is in SAFE_MODE")
        ],
        "autonomous_trader": "ACTIVE" if autonomous_trader.is_running else "PAUSED",
        "runtime_capabilities": {
            "continuous_autonomous_supported": continuous_ok,
            "ephemeral_local_fs": is_render,
            "note": "Render Free spins down on idle and has ephemeral local disk; continuous autonomous execution requires an always-on host." if is_render else "Local/continuous host",
        },
        "startup_recovery": readiness_gate.last_recovery_result.to_dict() if readiness_gate.last_recovery_result else None,
        "telegram_outbox": telegram_dispatcher.outbox_summary() if hasattr(telegram_dispatcher, "outbox_summary") else {},
    })
    return res

@app.get("/api/v1/system/resources")
def get_system_resources(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Returns real verified container telemetry (Section 4 & 28.4). No fabricated numbers."""
    mem = psutil.virtual_memory()
    total_mb = int(mem.total / (1024 * 1024))
    used_mb = int(mem.used / (1024 * 1024))
    headroom_pct = round((mem.available / mem.total) * 100, 2)
    
    # Real cloud container allocation (Render free tier: 512 MB ceiling)
    cloud_ceiling_mb = int(os.getenv("SUKOON_RAM_CEILING_MB", "512"))
    
    # Check model inference health via CortexRuntime (real auth/reachability, cached 30s)
    cortex_info = cortex_runtime.check_connectivity(force=False)
    llama_status = "ONLINE_READY" if cortex_info["connected"] else cortex_info["status"]
    active_model = cortex_info["model_id"]

    try:
        disk_info = psutil.disk_usage(BACKEND_ROOT)
        storage_used_gb = round(disk_info.used / (1024**3), 2)
        storage_total_gb = round(disk_info.total / (1024**3), 2)
    except Exception:
        storage_used_gb = None
        storage_total_gb = None
    
    return {
        "cpu_usage_pct": psutil.cpu_percent(),
        "memory_used_mb": used_mb,
        "memory_total_mb": total_mb,
        "memory_headroom_pct": headroom_pct,
        "cloud_ceiling_mb": cloud_ceiling_mb,
        "storage_used_gb": storage_used_gb,
        "storage_total_gb": storage_total_gb,
        "sqlite_ledger_bytes": os.path.getsize(LEDGER_DB_PATH) if os.path.exists(LEDGER_DB_PATH) else 0,
        "llama_concurrency_slots": 1,
        "active_model_id": active_model,
        "llama_server_status": llama_status,
        "cortex": cortex_info,
    }

# ==========================================
# 2. Specialist Intelligence Catalog & Inference
# ==========================================
class CortexChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    system_prompt: Optional[str] = Field(
        default="You are Project Sukoon Quantitative Risk & Market Specialist. Respond in 1-2 concise sentences.",
        max_length=500,
    )
    max_tokens: Optional[int] = Field(default=120, ge=1, le=250)
    temperature: Optional[float] = Field(default=0.2, ge=0.0, le=1.0)

@app.get("/api/v1/cortex/status")
def get_cortex_status(
    refresh: bool = Query(False),
    _auth: str = Depends(require_operator_auth),
) -> Dict[str, Any]:
    """Returns real Cortex inference provider connectivity and auth status (non-secret)."""
    return cortex_runtime.check_connectivity(force=refresh)


@app.post("/api/v1/cortex/chat")
def cortex_chat(req: CortexChatRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    try:
        return cortex_runtime.chat(
            prompt=req.prompt,
            system_prompt=req.system_prompt or "You are Project Sukoon Quantitative Risk & Market Specialist. Respond in 1-2 concise sentences.",
            max_tokens=req.max_tokens or 120,
            temperature=req.temperature if req.temperature is not None else 0.2,
        )
    except CortexRuntimeError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message)

@app.get("/api/v1/agents")
def list_agents(group_id: Optional[str] = None, _auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    """Returns all 100 specialist roles with genuine execution telemetry."""
    return specialist_monitor.get_all_specialists(group_id)

@app.get("/api/v1/agents/{agent_id}")
def get_agent_card(agent_id: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    agent = specialist_monitor.get_specialist_detail(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Specialist {agent_id} not found.")
    return agent

# ==========================================
# 3. Market & Data Quality Endpoints
# ==========================================

@app.get("/api/v1/market/hours")
def get_market_hours() -> Dict[str, Any]:
    return USMarketCalendar.current_status()

@app.get("/api/v1/market/symbols")
def get_symbols() -> List[Dict[str, Any]]:
    """Returns approved tradable symbol universe from Symbol Master (Section 14 & 28.7)."""
    return symbol_master.list_active_symbols()

@app.get("/api/v1/market/data-quality")
def get_data_quality() -> Dict[str, Any]:
    """Returns real-time data quality telemetry (Section 6.4 & 28.4). No fabricated counts."""
    return data_quality_engine.get_report()

# ==========================================
# 4. Guardian Risk & Safety Endpoints
# ==========================================

@app.get("/api/v1/guardian/status")
def get_guardian_status(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    return {
        "policy_id": guardian.policy.policy_id,
        "policy_version": guardian.policy.policy_version,
        "effective_timestamp_utc": guardian.policy.effective_timestamp_utc,
        "authorization_source": guardian.policy.authorization_source,
        "conflict_flags": list(guardian.policy.conflict_flags),
        "kill_switch_active": guardian.kill_switch.is_active,
        "kill_switch_reason": guardian.kill_switch.trigger_reason,
        "recovery_requirements": readiness_gate.evaluate(ignore_pause=True).blocking_reasons,
        "kill_switch_incidents": ledger.list_kill_switch_incidents(limit=10) if hasattr(ledger, "list_kill_switch_incidents") else [],
        "durable_backend": getattr(ledger, "backend_type", "sqlite"),
        "cash_only_enforced": guardian.policy.cash_only_enforced,
        "daily_loss_limit_pct": guardian.policy.daily_loss_limit_pct,
        "max_drawdown_limit_pct": guardian.policy.max_drawdown_pct,
        "max_position_concentration_pct": guardian.policy.max_position_pct,
        "max_order_notional": guardian.policy.max_order_notional,
        "quote_freshness_seconds": guardian.policy.quote_freshness_seconds,
        "veto_count_today": guardian.veto_count_today,
        "live_risk_budget": guardian.policy.live_risk_budget
    }

@app.post("/api/v1/system/safe-mode")
def trigger_safe_mode(req: SafeModeRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    guardian.kill_switch.engage(reason=req.reason, triggered_by=req.triggered_by)
    try:
        state_mgr.engage_safe_mode(reason=req.reason, triggered_by=req.triggered_by)
        ledger.deactivate_deployments(reason=f"SAFE_MODE: {req.reason}", new_state="SUSPENDED")
        if hasattr(ledger, "record_kill_switch_incident"):
            ledger.record_kill_switch_incident("KILL_SWITCH_ENGAGED", req.reason, req.triggered_by, "ENTRIES_HALTED")
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"In-memory kill switch engaged, but durable safe-mode/deployment persistence failed: {exc}",
        )
    return {"status": "SAFE_MODE_INVOKED", "reason": req.reason}

@app.post("/api/v1/system/recover")
def recover_kill_switch(request: Request, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """
    Guarded, auditable kill-switch recovery: clears safe mode & kill switch ONLY after
    durable storage, ledger integrity, Alpaca Paper identity, and fresh reconciliation succeed.
    """
    auth_key = os.getenv("SUKOON_OPERATOR_API_KEY", "").strip() or (request.headers.get("X-Sukoon-Operator-Key") or "").strip()
    ok, msg, readiness_payload = execution_control.request_kill_switch_recovery(
        actor=_auth,
        authorization_key=auth_key,
        operator_verified=_auth in ("AUTHENTICATED_OPERATOR", "AUTHENTICATED_OPERATOR_SESSION"),
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": msg, "readiness": readiness_payload},
        )
    return {"status": "KILL_SWITCH_RECOVERED", "message": msg, "readiness": readiness_payload}

@app.post("/api/v1/system/reconcile-orphan")
def reconcile_orphan_order(
    payload: Dict[str, Any],
    _auth: str = Depends(require_operator_auth),
) -> Dict[str, Any]:
    broker_order_id = str(payload.get("broker_order_id") or "").strip()
    expected_account_id = str(payload.get("expected_account_id") or "").strip()
    if not broker_order_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="broker_order_id is required")
    if not expected_account_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="expected_account_id is required")
    try:
        idem_key = str(payload.get("idempotency_key") or "").strip() or None
        res = paper_portfolio.reconcile_broker_orphan(
            broker_order_id=broker_order_id,
            operator=_auth,
            expected_account_id=expected_account_id,
            idempotency_key=idem_key,
        )
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    if not res.get("resolved"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=res)
    return res

@app.post("/api/v1/system/pause")
def pause_system(req: SystemPauseRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    gen = execution_control.request_pause(actor=req.authorized_by, reason=req.reason)
    return {"status": "SYSTEM_PAUSED", "by": req.authorized_by, "generation": gen}

@app.post("/api/v1/system/resume")
def resume_system(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    ok, msg = execution_control.request_resume(actor=_auth)
    if not ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=msg)
    return {"status": "SYSTEM_RESUMED"}

# ==========================================
# 5. Paper Trading & Orders Endpoints
# ==========================================

@app.get("/api/v1/portfolio/{environment}")
def get_portfolio(environment: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    env_clean = environment.upper()
    if env_clean == "LIVE":
        return {
            "environment": "LIVE",
            "status": "GATED_DISABLED",
            "cash": 0.0,
            "equity": 0.0,
            "positions": {}
        }
    paper_portfolio.sync_with_alpaca()
    return {
        "environment": "PAPER",
        "cash": round(paper_portfolio.cash, 2),
        "equity": round(paper_portfolio.get_equity({}), 2),
        "positions": paper_portfolio.positions,
        "cost_basis": paper_portfolio.cost_basis
    }

@app.post("/api/v1/orders/paper-submit")
def submit_paper_order(req: PaperOrderRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    if state_mgr.is_paused or state_mgr.safe_mode:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="System is currently PAUSED or in SAFE_MODE. New entries blocked."
        )
    ok, reason = execution_control.can_submit_order()
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Execution blocked until startup recovery and readiness gates pass: {reason}"
        )

    # 1. Fetch & validate live market quotes for the target symbol and all open positions
    sym_upper = req.symbol.upper()
    open_syms = {s.upper() for s, qty_v in paper_portfolio.positions.items() if float(qty_v) > 0}
    quote_syms = sorted(open_syms | {sym_upper})
    live_quotes = autonomous_trader.fetch_market_quotes(quote_syms)
    q = live_quotes.get(sym_upper)

    if q and q.get("bid", 0.0) > 0 and q.get("ask", 0.0) > 0:
        market_bid = float(q["bid"])
        market_ask = float(q["ask"])
        q_epoch = float(q.get("timestamp_epoch", 0.0))
        quote_age = max(0.0, time.time() - q_epoch) if q_epoch > 0 else 9999.0
        mid_p = (market_bid + market_ask) / 2.0
        spread_pct = (market_ask - market_bid) / mid_p if mid_p > 0 else 1.0
        dq_status, dq_reasons = data_quality_engine.validate_quote(
            bid_price=market_bid,
            ask_price=market_ask,
            bid_size=int(q.get("bid_size", 100)),
            ask_size=int(q.get("ask_size", 100)),
        )
        if dq_status.value in ("QUARANTINED", "SUSPECT"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Market quote failed data quality check ({dq_status.value}): {dq_reasons}"
            )
    elif getattr(paper_portfolio, "alpaca_broker", None) is None:
        # Isolated offline unit-test harness only (no live broker connected)
        market_bid = req.limit_price
        market_ask = req.limit_price
        quote_age = 1.0
        spread_pct = 0.0
    else:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No verified live market quote available for {sym_upper}. Fail-closed."
        )

    # 2. Create order
    order = Order.create(
        strategy_id=req.strategy_id,
        strategy_version=req.strategy_version,
        symbol=sym_upper,
        action=req.action,
        quantity=req.quantity,
        limit_price=req.limit_price,
        order_type=req.order_type,
        environment="PAPER"
    )

    # 3-5. Atomically evaluate Guardian, verify token, persist intent, and dispatch under ExecutionControl lock
    def _atomic_guard_and_dispatch(_ctx):
        mark_p = (market_bid + market_ask) / 2.0
        feed_src = str((q or {}).get("feed") or "").strip().lower()
        t_marks: Optional[Dict[str, Dict[str, Any]]] = (
            paper_portfolio.build_trusted_marks_from_quotes(live_quotes) if live_quotes else None
        )
        require_marks = getattr(paper_portfolio, "execution_mode", "") == "BROKER_CONNECTED_PAPER"
        risk_metrics = paper_portfolio.get_risk_metrics(
            {sym_upper: mark_p},
            trusted_marks=t_marks,
            require_complete_marks=require_marks,
        )
        pending_exp = paper_portfolio.get_pending_exposure(sym_upper)
        decision = guardian.evaluate_order(
            order=order,
            current_cash=risk_metrics["cash"],
            portfolio_equity=risk_metrics["portfolio_equity"],
            current_position_qty=paper_portfolio.positions.get(order.symbol, 0),
            latest_quote_age_seconds=quote_age,
            is_reconciled=risk_metrics["is_reconciled"],
            intraday_loss_pct=risk_metrics["intraday_loss_pct"],
            trailing_drawdown_pct=risk_metrics["trailing_drawdown_pct"],
            active_feed=feed_src,
            quote_spread_pct=spread_pct,
            is_paused=state_mgr.is_paused,
            safe_mode=state_mgr.safe_mode,
            pending_buy_qty=pending_exp["pending_buy_qty"],
            pending_buy_notional=pending_exp["pending_buy_notional"],
            current_mark_price=mark_p,
        )
        if not decision.approved:
            return {"vetoed": True, "decision": decision, "fill": None}

        tok_ok, tok_msg = guardian.verify_decision_token(order, decision)
        if not tok_ok:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Guardian token verification failed: {tok_msg}")

        order.guardian_token = decision.pass_token
        order.transition_to(order.current_state.__class__.VALIDATED)
        order.transition_to(order.current_state.__class__.GUARDIAN_APPROVED)

        fill_res = paper_portfolio.submit_order(
            order=order,
            idempotency_key=req.idempotency_key,
            current_bid=market_bid,
            current_ask=market_ask
        )
        return {"vetoed": False, "decision": decision, "fill": fill_res}

    try:
        atomic_out = execution_control.execute_atomic_submission(_atomic_guard_and_dispatch)
    except HTTPException:
        raise
    except (PersistenceError, ConvexStorageError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    decision = atomic_out["decision"]
    if atomic_out["vetoed"]:
        if telegram_dispatcher.is_configured:
            try:
                telegram_dispatcher.dispatch_guardian_alert(
                    approved=False,
                    symbol=order.symbol,
                    reasons=decision.reasons,
                    cash=paper_portfolio.cash
                )
            except Exception:
                pass
        return {
            "status": "VETOED_BY_GUARDIAN",
            "decision_id": decision.decision_id,
            "reasons": decision.reasons
        }

    fill = atomic_out["fill"]

    # Dispatch live Telegram trade alert
    if telegram_dispatcher.is_configured:
        try:
            telegram_dispatcher.dispatch_trade_alert(
                action=req.action.value,
                symbol=order.symbol,
                quantity=req.quantity,
                price=fill.fill_price if fill else req.limit_price,
                strategy_id=req.strategy_id,
                order_id=order.order_id,
                status="FILLED" if fill else "ACCEPTED_QUEUED",
                alpaca_queued=bool(getattr(paper_portfolio, "alpaca_broker", None) and paper_portfolio.alpaca_broker.is_configured and fill is None)
            )
        except Exception:
            pass

    # 6. Log execution event in persistent ledger
    event = EventEnvelope.create(
        event_type=EventType.ORDER_FILLED if fill else EventType.ORDER_SUBMITTED,
        source="manual_paper_desk",
        environment="PAPER",
        payload={
            "order_id": order.order_id,
            "decision_id": decision.decision_id,
            "symbol": order.symbol,
            "action": order.action.value,
            "filled_qty": fill.filled_qty if fill else 0,
            "fill_price": fill.fill_price if fill else 0.0,
            "strategy_id": req.strategy_id
        }
    )
    ledger.append(event)

    return {
        "status": "EXECUTED" if fill else "QUEUED",
        "order_id": order.order_id,
        "decision_id": decision.decision_id,
        "fill": fill.__dict__ if fill else None,
        "remaining_cash": round(paper_portfolio.cash, 2)
    }

@app.get("/api/v1/orders/history")
def get_order_history(limit: int = Query(100, le=500), _auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    """Returns persistent order execution history."""
    return paper_portfolio.get_order_history(limit=limit)

@app.post("/api/v1/portfolio/reset")
def reset_portfolio(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Resets paper trading account to $100,000 cash and clears positions."""
    paper_portfolio.reset()
    return {
        "status": "PORTFOLIO_RESET",
        "cash": round(paper_portfolio.cash, 2),
        "positions": paper_portfolio.positions
    }

# ==========================================
# 6. Quantitative Strategies & Autonomous Agent
# ==========================================

# Request model for manual strategy actions
class StrategyActionRequest(BaseModel):
    action: str  # ACTIVATE, PAUSE, DROP, AUTO

@app.get("/api/v1/strategies")
def list_strategies(_auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    """Returns all dynamically evolved quantitative strategies with confidence & lifecycle."""
    return strategy_evolution_mgr.list_all_strategies()

@app.get("/api/v1/evolution/strategies")
def get_evolution_strategies(_auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    """Returns all dynamically evolved strategies with confidence scores and telemetry."""
    return strategy_evolution_mgr.list_all_strategies()

@app.get("/api/v1/orders/paper/reconcile")
@app.post("/api/v1/orders/paper/reconcile")
def reconcile_paper_portfolio(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Executes deterministic broker reconciliation and engages Safe Mode on mismatch."""
    report = paper_portfolio.reconcile_with_broker()
    if not report.is_synchronized:
        state_mgr.engage_safe_mode(
            reason=f"Broker reconciliation mismatch: cash_delta={report.cash_delta}, mismatches={report.position_mismatches}",
            triggered_by="RECONCILIATION_ENGINE"
        )
        guardian.kill_switch.engage("Broker reconciliation mismatch", triggered_by="RECONCILIATION_ENGINE")
    return asdict(report)

@app.post("/api/v1/evolution/generate")
async def generate_autonomous_hypothesis(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Forces system to autonomously synthesize and backtest a brand new strategy."""
    strat = await strategy_evolution_mgr.generate_autonomous_hypothesis("Operator manual trigger from dashboard")
    return asdict(strat)

@app.post("/api/v1/evolution/strategy/{strategy_id}/action")
def mutate_strategy_lifecycle(strategy_id: str, req: StrategyActionRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Operator manual lifecycle change: ACTIVATE, PAUSE, DROP, or restore AUTO."""
    try:
        strat = strategy_evolution_mgr.set_user_action(strategy_id, req.action, operator=_auth)
        return asdict(strat)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/v1/evolution/strategy/{strategy_id}/saig-audit")
@app.get("/api/v1/evolution/strategy/{strategy_id}/saig-audit")
def audit_strategy_saig(strategy_id: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Subject strategy to 15 concrete adversarial attacks by SAIG (Group 15)."""
    try:
        verdict = strategy_evolution_mgr.audit_strategy(strategy_id)
        return asdict(verdict)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

@app.post("/api/v1/evolution/simultaneous/toggle")
def toggle_simultaneous_execution(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Toggles concurrent multi-strategy execution mode."""
    strategy_evolution_mgr.simultaneous_enabled = not strategy_evolution_mgr.simultaneous_enabled
    strategy_evolution_mgr.save_to_disk()
    return {
        "status": "SUCCESS",
        "simultaneous_enabled": strategy_evolution_mgr.simultaneous_enabled
    }

@app.get("/api/v1/autonomous/status")
def get_autonomous_status(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Returns live autonomous scanning and trading loop status."""
    return autonomous_trader.get_status()

@app.post("/api/v1/autonomous/toggle")
async def toggle_autonomous(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Toggles and durably persists the autonomous monitor RUNNING/PAUSED state on FastAPI's event loop."""
    import asyncio
    autonomous_trader.bind_event_loop(asyncio.get_running_loop())
    target = "PAUSED" if autonomous_trader.is_running else "RUNNING"
    persisted = autonomous_trader.set_monitor_state(
        target_state=target,
        operator=_auth,
        reason=f"Operator toggled autonomous monitor to {target}",
    )
    if target == "RUNNING" and not persisted.get("actual_loop_health", {}).get("task_alive"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Failed to start autonomous monitor background task.",
                "start_failure_reason": persisted.get("actual_loop_health", {}).get("start_failure_reason"),
                "monitor": persisted,
            },
        )
    return {"status": "SUCCESS", **persisted}

@app.post("/api/v1/autonomous/pause")
async def pause_autonomous(
    payload: Optional[Dict[str, Any]] = None,
    _auth: str = Depends(require_operator_auth),
) -> Dict[str, Any]:
    """Durably pauses the autonomous monitor loop on FastAPI's event loop."""
    import asyncio
    autonomous_trader.bind_event_loop(asyncio.get_running_loop())
    reason = str((payload or {}).get("reason") or "Operator paused autonomous monitor")
    persisted = autonomous_trader.set_monitor_state(
        target_state="PAUSED",
        operator=_auth,
        reason=reason,
    )
    return {"status": "SUCCESS", **persisted}

@app.post("/api/v1/autonomous/resume")
async def resume_autonomous(
    payload: Optional[Dict[str, Any]] = None,
    _auth: str = Depends(require_operator_auth),
) -> Dict[str, Any]:
    """Durably resumes the autonomous monitor loop on FastAPI's event loop."""
    import asyncio
    autonomous_trader.bind_event_loop(asyncio.get_running_loop())
    reason = str((payload or {}).get("reason") or "Operator resumed autonomous monitor")
    persisted = autonomous_trader.set_monitor_state(
        target_state="RUNNING",
        operator=_auth,
        reason=reason,
    )
    if not persisted.get("actual_loop_health", {}).get("task_alive"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Failed to start autonomous monitor background task.",
                "start_failure_reason": persisted.get("actual_loop_health", {}).get("start_failure_reason"),
                "monitor": persisted,
            },
        )
    return {"status": "SUCCESS", **persisted}

@app.get("/api/v1/autonomous/diagnostics")
def get_autonomous_diagnostics(
    limit: int = Query(default=20, ge=1, le=50),
    _auth: str = Depends(require_operator_auth),
) -> Dict[str, Any]:
    """Returns persisted scan-cycle diagnostics and monitor transition events."""
    return autonomous_trader.get_diagnostics(limit=limit)

@app.post("/api/v1/autonomous/scan")
async def trigger_manual_scan(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Triggers an immediate autonomous scan & execution cycle."""
    await autonomous_trader.run_scan_cycle()
    return autonomous_trader.get_status()

@app.post("/api/v1/autonomous/weekend-replay/toggle")
def toggle_weekend_replay_demo(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Toggles weekend simulation replay mode (for demo/testing only)."""
    mode = autonomous_trader.toggle_weekend_replay()
    return {"status": "SUCCESS", "weekend_replay_mode": mode}

# ==========================================
# 7. Event Ledger & Audit Endpoints
# ==========================================

@app.get("/api/v1/events")
def get_events(limit: int = Query(50, le=200), _auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    events = ledger.get_events(limit=limit)
    return [e.to_dict() for e in events]

# ==========================================
# 8. Real-Time Market Intelligence & SEC Feed (Finnhub & EDGAR)
# ==========================================

@app.get("/api/v1/market/news")
def get_market_news(
    category: str = Query("general", description="News category: general, forex, crypto, merger"),
    symbol: Optional[str] = Query(None, description="Optional symbol filter e.g. AAPL, MSFT, NVDA"),
    force_refresh: bool = Query(False, description="Force fresh fetch bypassing cache")
) -> Dict[str, Any]:
    """Returns real-time financial market news with prompt-injection defense and sentiment scoring."""
    news = news_adapter.fetch_market_news(category=category, force_refresh=force_refresh)
    
    if symbol:
        sym_clean = symbol.upper().strip()
        news = [n for n in news if sym_clean in n.get("related_symbols", []) or sym_clean in n.get("headline", "").upper()]

    # Calculate aggregate sentiment metrics
    total = len(news)
    bullish_count = sum(1 for n in news if n.get("sentiment") == "BULLISH")
    bearish_count = sum(1 for n in news if n.get("sentiment") == "BEARISH")
    neutral_count = sum(1 for n in news if n.get("sentiment") == "NEUTRAL")

    return {
        "status": "SUCCESS",
        "provider": "Finnhub Financial Intelligence",
        "total_count": total,
        "sentiment_breakdown": {
            "bullish_pct": round((bullish_count / total * 100), 1) if total > 0 else 0.0,
            "bearish_pct": round((bearish_count / total * 100), 1) if total > 0 else 0.0,
            "neutral_pct": round((neutral_count / total * 100), 1) if total > 0 else 0.0,
            "bullish_count": bullish_count,
            "bearish_count": bearish_count,
            "neutral_count": neutral_count
        },
        "news": news
    }

@app.get("/api/v1/market/sec-filings")
def get_sec_filings(
    symbol: str = Query("AAPL", description="US Equity symbol: AAPL, MSFT, NVDA, SPY"),
    force_refresh: bool = Query(False)
) -> Dict[str, Any]:
    """Returns official corporate submissions (Form 8-K, 10-Q, 10-K, 4) from SEC EDGAR API."""
    filings = news_adapter.fetch_sec_filings(symbol=symbol, force_refresh=force_refresh)
    return {
        "status": "SUCCESS",
        "symbol": symbol.upper(),
        "provider": "U.S. Securities and Exchange Commission (EDGAR)",
        "total_count": len(filings),
        "filings": filings
    }

# ==========================================
# 9. Real-Time Telegram Operational Alerts
# ==========================================

class TelegramTestAlertRequest(BaseModel):
    message: Optional[str] = "Manual operational test ping from Sukoon Control Plane."

@app.get("/api/v1/telegram/status")
def get_telegram_status(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    return {
        "configured": telegram_dispatcher.is_configured,
        "chat_id": telegram_dispatcher.chat_id,
        "has_token": bool(telegram_dispatcher.bot_token),
        "dispatched_count": len(telegram_dispatcher._sent_alerts),
        "outbox": telegram_dispatcher.outbox_summary(),
    }

@app.get("/api/v1/telegram/alerts")
def get_telegram_alerts(limit: int = Query(50, le=200), _auth: str = Depends(require_operator_auth)) -> List[Dict[str, Any]]:
    return [a.to_dict() if hasattr(a, "to_dict") else a for a in telegram_dispatcher.get_dispatched_alerts(limit=limit)]

@app.get("/api/v1/system/telegram/dead-letters")
def get_telegram_dead_letters(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Returns permanently failed Telegram notifications in dead-letter state."""
    items = telegram_dispatcher.get_dead_letters() if hasattr(telegram_dispatcher, "get_dead_letters") else []
    return {"count": len(items), "dead_letters": items}

@app.post("/api/v1/evolution/strategy/{strategy_id}/review")
def review_strategy_independent(strategy_id: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Runs independent specialist vs critic review for a strategy and persists findings."""
    try:
        return strategy_evolution_mgr.run_independent_specialist_review(strategy_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))

@app.post("/api/v1/evolution/strategy/{strategy_id}/qualify")
def qualify_strategy_for_paper(strategy_id: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """
    Trusted server-side qualification pipeline: fetches completed bars for every universe symbol
    and an independent benchmark series, pins a durable dataset manifest, and executes qualification.
    Never accepts client-supplied bars or volatility.
    """
    import hashlib
    import json as _json
    import uuid as _uuid
    strat = strategy_evolution_mgr.strategies.get(strategy_id)
    if not strat:
        raise HTTPException(status_code=404, detail=f"Strategy {strategy_id} not found.")

    from sukoon.data.market_data import MarketDataSnapshot
    broker = getattr(paper_portfolio, "alpaca_broker", None)
    bars_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    snapshots_by_sym: Dict[str, MarketDataSnapshot] = {}
    retrieved_now = datetime.now(timezone.utc)
    for sym in strat.universe:
        try:
            bars = autonomous_trader.bar_pipeline.get_completed_bars(
                broker=broker,
                symbol=sym,
                timeframe=strat.timeframe,
                days=365,
                force_refresh=True,
                require_full_coverage=True,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Qualification blocked: {exc}",
            )
        if not bars:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Qualification blocked: missing or unavailable completed bars for universe symbol '{sym}' ({strat.timeframe}).",
            )
        try:
            snap = MarketDataSnapshot.from_raw_bars(
                symbol=sym,
                timeframe=strat.timeframe,
                raw_bars=bars,
                source_feed="iex",
                adjustment_basis="split",
                retrieved_at_utc=retrieved_now,
                now_utc=retrieved_now,
            )
        except ValueError as ve:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Qualification blocked: invalid market data snapshot for '{sym}': {ve}",
            )
        snapshots_by_sym[sym] = snap
        bars_by_sym[sym] = snap.to_bar_dicts()

    # Benchmark MUST be outside the strategy universe
    bench_sym = next((c for c in ("SPY", "QQQ", "DIA", "IWM") if c not in set(strat.universe)), None)
    if not bench_sym:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Qualification blocked: no independent benchmark symbol outside strategy universe.",
        )
    try:
        bench_bars = autonomous_trader.bar_pipeline.get_completed_bars(
            broker=broker,
            symbol=bench_sym,
            timeframe=strat.timeframe,
            days=365,
            force_refresh=True,
            require_full_coverage=True,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Qualification blocked: benchmark fetch failed: {exc}",
        )
    if not bench_bars:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Qualification blocked: independent benchmark series '{bench_sym}' unavailable.",
        )
    try:
        bench_snap = MarketDataSnapshot.from_raw_bars(
            symbol=bench_sym,
            timeframe=strat.timeframe,
            raw_bars=bench_bars,
            source_feed="iex",
            adjustment_basis="split",
            retrieved_at_utc=retrieved_now,
            now_utc=retrieved_now,
        )
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Qualification blocked: invalid benchmark snapshot '{bench_sym}': {ve}",
        )
    bench_bars_canonical = bench_snap.to_bar_dicts()

    data_hash = hashlib.sha256(_json.dumps({s: snapshots_by_sym[s].data_hash for s in sorted(snapshots_by_sym)}, sort_keys=True).encode("utf-8")).hexdigest()
    bench_hash = bench_snap.data_hash
    manifest_id = f"mfst-{_uuid.uuid4().hex[:12]}"
    now_str = retrieved_now.isoformat()
    manifest_payload = {
        "manifest_id": manifest_id,
        "strategy_id": strategy_id,
        "strategy_version": strat.version,
        "timeframe": strat.timeframe,
        "source_feed": "iex",
        "adjustment": "split",
        "row_counts": {s: len(b) for s, b in bars_by_sym.items()},
        "snapshot_hashes": {s: snapshots_by_sym[s].data_hash for s in sorted(snapshots_by_sym)},
        "benchmark_symbol": bench_sym,
        "benchmark_rows": len(bench_bars_canonical),
        "data_hash": data_hash,
        "benchmark_hash": bench_hash,
    }
    if getattr(ledger, "backend_type", "sqlite") == "convex" and ledger.convex is not None:
        ledger.convex.mutation(
            "governance:saveDatasetManifest",
            {
                "manifest_id": manifest_id,
                "strategy_id": strategy_id,
                "timeframe": strat.timeframe,
                "source_feed": "iex",
                "adjustment": "split",
                "data_hash": data_hash,
                "benchmark_hash": bench_hash,
                "payload_json": _json.dumps(manifest_payload, sort_keys=True),
                "created_at_utc": now_str,
            },
        )
    else:
        with ledger.begin_immediate() as conn:
            conn.execute(
                """
                INSERT INTO dataset_manifests (
                    manifest_id, strategy_id, timeframe, source_feed, adjustment,
                    data_hash, benchmark_hash, payload_json, created_at_utc
                ) VALUES (?, ?, ?, 'iex', 'split', ?, ?, ?, ?)
                """,
                (manifest_id, strategy_id, strat.timeframe, data_hash, bench_hash, _json.dumps(manifest_payload, sort_keys=True), now_str),
            )
    for sym, snap in snapshots_by_sym.items():
        ledger.save_dataset_snapshot(
            manifest_id=manifest_id,
            symbol=sym,
            timeframe=strat.timeframe,
            source_feed="iex",
            adjustment_basis="split",
            data_hash=snap.data_hash,
            bars=bars_by_sym[sym],
            retrieved_at_utc=now_str,
        )
    ledger.save_dataset_snapshot(
        manifest_id=manifest_id,
        symbol=bench_sym,
        timeframe=strat.timeframe,
        source_feed="iex",
        adjustment_basis="split",
        data_hash=bench_snap.data_hash,
        bars=bench_bars_canonical,
        retrieved_at_utc=now_str,
    )

    return strategy_evolution_mgr.evaluate_paper_qualification(
        strategy_id,
        bars_by_symbol=bars_by_sym,
        benchmark_bars=bench_bars_canonical,
        dataset_manifest_id=manifest_id,
    )

@app.post("/api/v1/evolution/strategy/{strategy_id}/deploy-paper")
def deploy_strategy_to_paper(strategy_id: str, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Explicitly deploys a qualified strategy version to paper execution after real readiness & durable storage checks."""
    deploy_env = get_deployment_classification()
    readiness = readiness_gate.evaluate()
    readiness_ok = bool(readiness.execution_allowed)
    durable_storage_ok = (readiness.checks.get("durable_storage") == "PASS")
    if deploy_env != "DEPLOYED_PAPER" or not readiness_ok or not durable_storage_ok:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Paper deployment blocked by deployment environment, readiness, or durable storage gate.",
                "deploy_env": deploy_env,
                "readiness_ok": readiness_ok,
                "durable_storage_ok": durable_storage_ok,
                "checks": readiness.checks,
                "blocking_reasons": readiness.blocking_reasons,
            },
        )
    try:
        return strategy_evolution_mgr.deploy_to_paper(
            strategy_id,
            operator=_auth,
            deploy_env=deploy_env,
            readiness_ok=readiness_ok,
            durable_storage_ok=durable_storage_ok,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (ValueError, RuntimeError) as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.get("/api/v1/evolution/experiments")
def get_experiment_registry_summary(_auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Returns durable experiment trial counts across strategy families."""
    reg = strategy_evolution_mgr.experiment_registry
    return {
        "total_trials": reg.get_trial_count(),
        "by_family": {
            "MOMENTUM": reg.get_trial_count("MOMENTUM"),
            "MEAN_REVERSION": reg.get_trial_count("MEAN_REVERSION"),
            "VOLATILITY_BREAKOUT": reg.get_trial_count("VOLATILITY_BREAKOUT"),
            "REGIME_ALPHA": reg.get_trial_count("REGIME_ALPHA"),
        },
    }

@app.post("/api/v1/telegram/test")
def send_telegram_test(req: TelegramTestAlertRequest, _auth: str = Depends(require_operator_auth)) -> Dict[str, Any]:
    """Sends a live test notification to the configured operator Telegram chat."""
    alert = telegram_dispatcher.dispatch(
        severity="INFO",
        title="Manual Test Ping",
        body=f"• *Triggered By:* Sukoon Mission Control Dashboard\n• *Status:* OPERATIONAL\n• *Message:* {req.message}"
    )
    return {
        "status": "SUCCESS" if alert.telegram_dispatched else "DISPATCH_FAILED",
        "alert": {
            "severity": alert.severity,
            "title": alert.title,
            "body": alert.body,
            "timestamp_utc": alert.timestamp_utc,
            "telegram_dispatched": alert.telegram_dispatched
        }
    }
