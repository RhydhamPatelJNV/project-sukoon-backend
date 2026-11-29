"""
Project Sukoon — Live Telegram Alert Dispatcher (SUK-OPS-0002)
Dispatches real-time alerts to the operator's Telegram channel for orders,
Guardian risk evaluations, strategy evolutions, and high-impact breaking news.
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

import httpx

try:
    from dotenv import load_dotenv
    backend_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env_file = os.path.join(backend_root, ".env")
    if os.path.exists(env_file):
        load_dotenv(env_file)
    else:
        load_dotenv()
except ImportError:
    pass


@dataclass
class AlertMessage:
    severity: str  # P0_CRITICAL, P1_ERROR, P2_WARNING, INFO, TRADE_EXECUTION
    title: str
    body: str
    timestamp_utc: str
    telegram_dispatched: bool = False

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def get(self, item: str, default: Any = None) -> Any:
        return getattr(self, item, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "severity": self.severity,
            "title": self.title,
            "body": self.body,
            "timestamp_utc": self.timestamp_utc,
            "telegram_dispatched": self.telegram_dispatched
        }


class TelegramAlertDispatcher:
    """Dispatches live operational and trading alerts directly to Telegram Bot API."""

    def __init__(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        mock_mode: bool = False,
        outbox_path: Optional[str] = "data/telegram_outbox.json",
        ledger: Any = None,
    ) -> None:
        self.mock_mode = mock_mode
        self.bot_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        self.outbox_path = None if (mock_mode or os.getenv("SUKOON_TESTING") == "1") else outbox_path
        self.ledger = ledger
        self._sent_alerts: List[AlertMessage] = []
        self._offline_queue: Deque[AlertMessage] = collections.deque(maxlen=100)
        self._outbox: List[Dict[str, Any]] = []
        self._last_alert_by_key: Dict[str, float] = {}
        self.delivered_count: int = 0
        self.failed_count: int = 0
        self.suppressed_count: int = 0
        self._retry_task: Optional[asyncio.Task] = None
        self._retry_running: bool = False
        self.last_persistence_error: Optional[str] = None
        self._load_outbox()

    def _load_outbox(self) -> None:
        if self.ledger is not None:
            if getattr(self.ledger, "backend_type", "sqlite") == "convex":
                return
            try:
                conn = self.ledger._get_connection()
                rows = conn.execute(
                    """
                    SELECT notification_id, dedup_key, severity, title, formatted_text,
                           delivery_state, attempt_count, next_attempt_epoch, last_error,
                           created_at, last_attempt_at, delivered_at
                    FROM telegram_outbox
                    ORDER BY created_at DESC LIMIT 200
                    """
                ).fetchall()
                if self.ledger._shared_conn is None:
                    conn.close()
                self._outbox = [
                    {
                        "outbox_id": r[0],
                        "notification_id": r[0],
                        "alert_key": r[1],
                        "severity": r[2],
                        "title": r[3],
                        "formatted_text": r[4],
                        "delivery_state": "RETRY_WAIT" if r[5] == "SENDING" else r[5],
                        "attempt_count": r[6],
                        "next_attempt_epoch": r[7],
                        "last_error": r[8],
                        "created_at_utc": r[9],
                        "last_attempt_at": r[10],
                        "delivered_at": r[11],
                    }
                    for r in reversed(rows)
                ]
                return
            except Exception as exc:
                self.last_persistence_error = str(exc)
        if not self.outbox_path or not os.path.exists(self.outbox_path):
            return
        try:
            with open(self.outbox_path, "r", encoding="utf-8") as f:
                self._outbox = json.load(f)
        except Exception:
            self._outbox = []

    def _save_outbox(self) -> None:
        if self.ledger is not None:
            if getattr(self.ledger, "backend_type", "sqlite") == "convex":
                return
            try:
                with self.ledger.begin_immediate() as conn:
                    now_str = datetime.now(timezone.utc).isoformat()
                    for item in self._outbox[-200:]:
                        oid = item.get("notification_id") or item.get("outbox_id") or f"tg-{uuid.uuid4().hex[:12]}"
                        item["outbox_id"] = oid
                        item["notification_id"] = oid
                        conn.execute(
                            """
                            INSERT INTO telegram_outbox (
                                notification_id, event_id, dedup_key, severity, title, formatted_text,
                                delivery_state, attempt_count, next_attempt_epoch, last_attempt_at,
                                last_error, created_at, delivered_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(notification_id) DO UPDATE SET
                                delivery_state = excluded.delivery_state,
                                attempt_count = excluded.attempt_count,
                                next_attempt_epoch = excluded.next_attempt_epoch,
                                last_attempt_at = excluded.last_attempt_at,
                                last_error = excluded.last_error,
                                delivered_at = excluded.delivered_at
                            """,
                            (
                                oid,
                                item.get("event_id"),
                                item.get("alert_key"),
                                item.get("severity", "INFO"),
                                item.get("title", ""),
                                item.get("formatted_text", ""),
                                item.get("delivery_state", "RETRY_WAIT"),
                                int(item.get("attempt_count", 0)),
                                float(item.get("next_attempt_epoch", 0.0)),
                                item.get("last_attempt_at"),
                                item.get("last_error"),
                                item.get("created_at") or item.get("created_at_utc") or now_str,
                                item.get("delivered_at"),
                            ),
                        )
                self.last_persistence_error = None
            except Exception as exc:
                self.last_persistence_error = str(exc)
        if not self.outbox_path:
            return
        try:
            os.makedirs(os.path.dirname(self.outbox_path), exist_ok=True)
            tmp = self.outbox_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._outbox[-200:], f, indent=2)
            os.replace(tmp, self.outbox_path)
        except Exception:
            pass

    def start_retry_worker(self, interval_seconds: float = 15.0) -> None:
        """Starts bounded async background retry loop for RETRY_WAIT Telegram alerts."""
        if self._retry_running:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._retry_running = True

        async def _loop() -> None:
            while self._retry_running:
                try:
                    self.retry_pending()
                except Exception:
                    pass
                await asyncio.sleep(max(1.0, interval_seconds))

        self._retry_task = loop.create_task(_loop())

    def stop_retry_worker(self) -> None:
        self._retry_running = False
        if self._retry_task and not self._retry_task.done():
            self._retry_task.cancel()

    def _send_http(self, formatted_text: str) -> tuple[bool, Optional[str]]:
        if self.mock_mode:
            return True, None
        if not self.is_configured:
            return False, "Telegram credentials not configured"
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": formatted_text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.post(url, json=payload)
                if resp.status_code == 200:
                    return True, None
                return False, f"HTTP {resp.status_code}: {resp.text[:150]}"
        except Exception as e:
            return False, str(e)

    def retry_pending(self, max_attempts: int = 5) -> Dict[str, int]:
        """Retries RETRY_WAIT outbox entries with bounded attempts and dead-lettering (Section 14.4)."""
        delivered = 0
        dead_lettered = 0
        now_epoch = time.time()
        for item in self._outbox:
            if item.get("delivery_state") != "RETRY_WAIT":
                continue
            if now_epoch < float(item.get("next_attempt_epoch", 0.0)):
                continue
            ok, err = self._send_http(item["formatted_text"])
            item["attempt_count"] = int(item.get("attempt_count", 0)) + 1
            item["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
            if ok:
                item["delivery_state"] = "DELIVERED"
                item["delivered_at"] = item["last_attempt_at"]
                item["last_error"] = None
                self.delivered_count += 1
                delivered += 1
            else:
                item["last_error"] = err
                if item["attempt_count"] >= max_attempts:
                    item["delivery_state"] = "DEAD_LETTER"
                    dead_lettered += 1
                else:
                    backoff = min(300.0, 2.0 ** item["attempt_count"])
                    item["next_attempt_epoch"] = now_epoch + backoff
        self._save_outbox()
        return {"delivered": delivered, "dead_lettered": dead_lettered}

    def outbox_summary(self) -> Dict[str, int]:
        return {
            "pending_retry": sum(1 for x in self._outbox if x.get("delivery_state") == "RETRY_WAIT"),
            "dead_letter": sum(1 for x in self._outbox if x.get("delivery_state") == "DEAD_LETTER"),
            "delivered_outbox": sum(1 for x in self._outbox if x.get("delivery_state") == "DELIVERED"),
        }

    def get_dead_letters(self) -> List[Dict[str, Any]]:
        return [dict(x) for x in self._outbox if x.get("delivery_state") == "DEAD_LETTER"]

    def enqueue_tx(
        self,
        conn: Any,
        severity: str,
        title: str,
        body: str,
        event_id: Optional[str] = None,
        dedup_key: Optional[str] = None,
    ) -> str:
        """Inserts a notification into telegram_outbox inside the caller's durable transaction."""
        now_str = datetime.now(timezone.utc).isoformat()
        oid = f"tg-{uuid.uuid4().hex[:12]}"
        formatted_text = f"*[Project Sukoon — {title}]*\n\n{body}\n\n_Timestamp: {now_str}_"
        conn.execute(
            """
            INSERT INTO telegram_outbox (
                notification_id, event_id, dedup_key, severity, title, formatted_text,
                delivery_state, attempt_count, next_attempt_epoch, last_attempt_at,
                last_error, created_at, delivered_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'RETRY_WAIT', 0, ?, NULL, NULL, ?, NULL)
            """,
            (oid, event_id, dedup_key, severity.upper(), title, formatted_text, time.time(), now_str),
        )
        self._outbox.append({
            "outbox_id": oid,
            "notification_id": oid,
            "event_id": event_id,
            "alert_key": dedup_key,
            "severity": severity.upper(),
            "title": title,
            "formatted_text": formatted_text,
            "delivery_state": "RETRY_WAIT",
            "attempt_count": 0,
            "next_attempt_epoch": time.time(),
            "created_at": now_str,
        })
        return oid

    def validate_startup_config(self) -> Dict[str, Any]:
        """Validates mandatory Telegram notification readiness (Section 20)."""
        return {
            "configured": self.is_configured,
            "has_token": bool(self.bot_token and not self.bot_token.startswith("change-me")),
            "has_chat_id": bool(self.chat_id and not self.chat_id.startswith("change-me")),
            "delivered_count": self.delivered_count,
            "failed_count": self.failed_count,
            "suppressed_count": self.suppressed_count,
        }

    @property
    def is_configured(self) -> bool:
        if self.mock_mode:
            return True
        return bool(self.bot_token and self.chat_id and not self.bot_token.startswith("change-me"))

    def dispatch(
        self,
        severity: str,
        title: str,
        body: str,
        alert_key: Optional[str] = None,
        cooldown_seconds: float = 60.0,
    ) -> AlertMessage:
        """Dispatches real alert message via Telegram Bot API with duplicate storm suppression."""
        now_str = datetime.now(timezone.utc).isoformat()
        now_epoch = time.time()
        severity_clean = severity.upper()

        if alert_key:
            last_t = self._last_alert_by_key.get(alert_key, 0.0)
            if (now_epoch - last_t) < cooldown_seconds:
                self.suppressed_count += 1
                return AlertMessage(
                    severity=severity_clean,
                    title=title,
                    body=body,
                    timestamp_utc=now_str,
                    telegram_dispatched=False,
                )
            self._last_alert_by_key[alert_key] = now_epoch

        dispatched = False
        emoji = "ℹ️"
        if "CRITICAL" in severity_clean or "P0" in severity_clean:
            emoji = "🚨"
        elif "ERROR" in severity_clean or "P1" in severity_clean:
            emoji = "⚠️"
        elif "TRADE" in severity_clean or "ORDER" in severity_clean:
            emoji = "⚡"
        elif "GUARDIAN" in severity_clean:
            emoji = "🛡️"
        elif "NEWS" in severity_clean:
            emoji = "📰"

        formatted_text = f"{emoji} *[Project Sukoon — {title}]*\n\n{body}\n\n_Timestamp: {now_str}_"

        dispatched, err_msg = self._send_http(formatted_text)

        if dispatched:
            self.delivered_count += 1
        else:
            self.failed_count += 1
            self._outbox.append({
                "notification_id": f"tg-{uuid.uuid4().hex[:12]}",
                "severity": severity_clean,
                "title": title,
                "formatted_text": formatted_text,
                "created_at": now_str,
                "attempt_count": 1,
                "next_attempt_epoch": now_epoch + 5.0,
                "last_attempt_at": now_str,
                "last_error": err_msg,
                "delivery_state": "RETRY_WAIT",
                "delivered_at": None,
            })
            self._save_outbox()

        msg = AlertMessage(
            severity=severity_clean,
            title=title,
            body=body,
            timestamp_utc=now_str,
            telegram_dispatched=dispatched
        )
        self._sent_alerts.append(msg)
        if len(self._sent_alerts) > 200:
            self._sent_alerts.pop(0)

        return msg

    def dispatch_trade_alert(
        self,
        action: str,
        symbol: str,
        quantity: int,
        price: float,
        strategy_id: str,
        order_id: str,
        status: str,
        alpaca_queued: bool = True
    ) -> AlertMessage:
        """Helper to format and dispatch instant execution & queued order notifications."""
        title = f"Order {status.upper()}: {action} {quantity} {symbol}"
        body = (
            f"• *Symbol:* `{symbol}`\n"
            f"• *Action:* `{action}` ({quantity} shares @ ${price:.2f})\n"
            f"• *Total Notional:* `${(quantity * price):.2f}`\n"
            f"• *Strategy:* `{strategy_id}`\n"
            f"• *Alpaca Order ID:* `{order_id}`\n"
            f"• *Alpaca Gateway Status:* `{status.upper()}`\n"
            f"• *Exchange State:* {'Queued for Monday 09:30 ET Open' if alpaca_queued else 'Filled'}"
        )
        return self.dispatch(severity="TRADE_EXECUTION", title=title, body=body)

    def dispatch_guardian_alert(self, approved: bool, symbol: str, reasons: List[str], cash: float) -> AlertMessage:
        """Helper for Sukoon Guardian pre-trade risk decisions."""
        status_text = "APPROVED" if approved else "VETOED"
        title = f"Sukoon Guardian Decision: {status_text} ({symbol})"
        body = (
            f"• *Pre-Trade Verdict:* `{status_text}`\n"
            f"• *Target Symbol:* `{symbol}`\n"
            f"• *Cash Balance:* `${cash:,.2f}` (LRS Zero-Leverage)\n"
            f"• *Reasons:* {', '.join(reasons) if reasons else 'All pre-trade risk checks passed'}"
        )
        return self.dispatch(severity="GUARDIAN_DECISION", title=title, body=body)

    def get_dispatched_alerts(self, limit: int = 50) -> List[AlertMessage]:
        return list(reversed(self._sent_alerts))[:limit]
