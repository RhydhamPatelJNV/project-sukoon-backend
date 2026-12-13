"""
Project Sukoon — Real Alpaca Paper Trading Broker Client
Dispatches real orders to Alpaca Paper Trading API (https://paper-api.alpaca.markets/v2)
and synchronizes account cash, equity, positions, and live order queues with Alpaca.
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import httpx
from sukoon.orders.models import OrderAction, OrderType


@dataclass(frozen=True)
class BrokerQueryResult:
    """Structured fail-closed broker read envelope (Section 3.2)."""
    success: bool
    data: Any
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    retrieved_at: Optional[datetime] = None
    source: str = "alpaca_paper_rest"
    request_id: Optional[str] = None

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


class AlpacaPaperBroker:
    """Live broker client for Alpaca Paper Trading REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        base_url: Optional[str] = None
    ) -> None:
        self.api_key = api_key or os.getenv("ALPACA_PAPER_API_KEY", "")
        self.secret_key = secret_key or os.getenv("ALPACA_PAPER_SECRET_KEY", "")
        self.base_url = (base_url or os.getenv("ALPACA_PAPER_BASE_URL", "https://paper-api.alpaca.markets")).rstrip("/")

    @property
    def headers(self) -> Dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.secret_key,
            "Content-Type": "application/json"
        }

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key and not self.api_key.startswith("MOCK"))

    @property
    def is_paper_endpoint(self) -> bool:
        """Verifies configured endpoint is Alpaca paper API, never live (Section 21.1)."""
        return "paper-api.alpaca.markets" in self.base_url.lower()

    def _checked_get(self, path: str, expect_type: type = dict) -> BrokerQueryResult:
        req_id = f"req-{uuid.uuid4().hex[:10]}"
        if not self.is_configured:
            return BrokerQueryResult(
                success=False,
                data=None,
                error_code="NOT_CONFIGURED",
                error_message="Alpaca Paper API credentials not configured.",
                retrieved_at=datetime.now(timezone.utc),
                request_id=req_id,
            )
        if not self.is_paper_endpoint:
            return BrokerQueryResult(
                success=False,
                data=None,
                error_code="WRONG_ENDPOINT_ENVIRONMENT",
                error_message=f"Refusing non-paper endpoint in paper adapter: {self.base_url}",
                retrieved_at=datetime.now(timezone.utc),
                request_id=req_id,
            )
        url = f"{self.base_url}{path}"
        try:
            resp = httpx.get(url, headers=self.headers, timeout=10.0)
            now_dt = datetime.now(timezone.utc)
            if resp.status_code == 200:
                parsed = resp.json()
                if not isinstance(parsed, expect_type):
                    return BrokerQueryResult(
                        success=False,
                        data=None,
                        error_code="MALFORMED_RESPONSE",
                        error_message=f"Expected {expect_type.__name__}, got {type(parsed).__name__}",
                        retrieved_at=now_dt,
                        request_id=req_id,
                    )
                return BrokerQueryResult(success=True, data=parsed, retrieved_at=now_dt, request_id=req_id)
            code_map = {401: "AUTH_ERROR", 403: "PERMISSION_ERROR", 429: "RATE_LIMIT"}
            err_code = code_map.get(resp.status_code, f"HTTP_{resp.status_code}")
            return BrokerQueryResult(
                success=False,
                data=None,
                error_code=err_code,
                error_message=f"Alpaca returned {resp.status_code}: {resp.text[:200]}",
                retrieved_at=now_dt,
                request_id=req_id,
            )
        except httpx.TimeoutException as e:
            return BrokerQueryResult(
                success=False,
                data=None,
                error_code="TIMEOUT",
                error_message=str(e),
                retrieved_at=datetime.now(timezone.utc),
                request_id=req_id,
            )
        except Exception as e:
            return BrokerQueryResult(
                success=False,
                data=None,
                error_code="NETWORK_OR_PARSE_ERROR",
                error_message=str(e),
                retrieved_at=datetime.now(timezone.utc),
                request_id=req_id,
            )

    def fetch_account_checked(self) -> BrokerQueryResult:
        return self._checked_get("/v2/account", expect_type=dict)

    def fetch_positions_checked(self) -> BrokerQueryResult:
        return self._checked_get("/v2/positions", expect_type=list)

    def fetch_calendar_checked(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> BrokerQueryResult:
        """Queries Alpaca authoritative exchange trading calendar (/v2/calendar)."""
        qs = "/v2/calendar"
        params = []
        if start_date:
            params.append(f"start={start_date}")
        if end_date:
            params.append(f"end={end_date}")
        if params:
            qs = f"{qs}?{'&'.join(params)}"
        return self._checked_get(qs, expect_type=list)

    def fetch_orders_checked(self, status: str = "all", limit: int = 500, max_pages: int = 20) -> BrokerQueryResult:
        """
        Paginates through Alpaca orders using stable order-ID cursor (before_order_id)
        with direction=desc until exhausted. Rejects repeated/non-advancing cursors and
        fails closed if max_pages is reached before exhaustion.
        """
        all_orders: List[Dict[str, Any]] = []
        seen_ids = set()
        seen_cursors = set()
        before_order_id: Optional[str] = None
        page_limit = max(1, min(limit, 500))

        for _ in range(max_pages):
            qs = f"/v2/orders?status={status}&limit={page_limit}&direction=desc"
            if before_order_id:
                qs += f"&before_order_id={before_order_id}"
            res = self._checked_get(qs, expect_type=list)
            if not res.success:
                return res
            page = res.data or []
            added = 0
            for o in page:
                if not isinstance(o, dict):
                    return BrokerQueryResult(
                        success=False,
                        data=all_orders,
                        error_code="INVALID_ORDER_PAYLOAD",
                        error_message="Non-dict order entry returned by Alpaca",
                        retrieved_at=res.retrieved_at,
                        request_id=res.request_id,
                    )
                oid = str(o.get("id") or "").strip()
                if not oid:
                    return BrokerQueryResult(
                        success=False,
                        data=all_orders,
                        error_code="MISSING_ORDER_ID",
                        error_message="Order entry missing id during pagination",
                        retrieved_at=res.retrieved_at,
                        request_id=res.request_id,
                    )
                if oid not in seen_ids:
                    seen_ids.add(oid)
                    all_orders.append(o)
                    added += 1

            if len(page) < page_limit:
                return BrokerQueryResult(
                    success=True,
                    data=all_orders,
                    retrieved_at=res.retrieved_at,
                    request_id=res.request_id,
                )

            next_cursor = str(page[-1].get("id") or "").strip()
            if not next_cursor or next_cursor == before_order_id or next_cursor in seen_cursors or added == 0:
                return BrokerQueryResult(
                    success=False,
                    data=all_orders,
                    error_code="PAGINATION_CURSOR_STALLED",
                    error_message=f"Repeated or non-advancing before_order_id cursor: {next_cursor!r}",
                    retrieved_at=res.retrieved_at,
                    request_id=res.request_id,
                )
            seen_cursors.add(next_cursor)
            before_order_id = next_cursor

        return BrokerQueryResult(
            success=False,
            data=all_orders,
            error_code="PAGINATION_INCOMPLETE",
            error_message=f"Exceeded max_pages ({max_pages}) while fetching broker orders",
            retrieved_at=datetime.now(timezone.utc),
        )

    def fetch_order_by_client_id_checked(self, client_order_id: str) -> BrokerQueryResult:
        if not client_order_id:
            return BrokerQueryResult(success=False, data=None, error_code="INVALID_ARG", error_message="Missing client_order_id")
        return self._checked_get(f"/v2/orders:by_client_order_id?client_order_id={client_order_id}", expect_type=dict)

    def fetch_order_by_id_checked(self, broker_order_id: str) -> BrokerQueryResult:
        if not broker_order_id:
            return BrokerQueryResult(success=False, data=None, error_code="INVALID_ARG", error_message="Missing broker_order_id")
        return self._checked_get(f"/v2/orders/{broker_order_id}", expect_type=dict)

    def get_account(self) -> Optional[Dict[str, Any]]:
        """Fetches live paper trading account balance directly from Alpaca."""
        res = self.fetch_account_checked()
        return res.data if res.success else None

    def get_positions(self) -> List[Dict[str, Any]]:
        """Fetches open equity positions directly from Alpaca."""
        res = self.fetch_positions_checked()
        return res.data if res.success else []

    def get_orders(self, status: str = "all", limit: int = 50) -> List[Dict[str, Any]]:
        """Fetches live and queued orders directly from Alpaca."""
        res = self.fetch_orders_checked(status=status, limit=limit)
        return res.data if res.success else []

    def submit_order(
        self,
        symbol: str,
        qty: int,
        action: OrderAction,
        order_type: OrderType = OrderType.LIMIT,
        limit_price: Optional[float] = None,
        client_order_id: Optional[str] = None,
        time_in_force: str = "day"
    ) -> Dict[str, Any]:
        """Submits real order to Alpaca Paper Trading API.
        
        On weekends and outside RTH, Alpaca accepts and queues the order with status 'accepted'.
        During market hours, Alpaca routes to the exchange for execution.
        """
        if not self.is_configured:
            raise RuntimeError("Alpaca Paper Trading API keys are not configured.")

        url = f"{self.base_url}/v2/orders"
        side = "buy" if action == OrderAction.BUY else "sell"
        order_type_str = "limit" if order_type == OrderType.LIMIT else "market"

        payload: Dict[str, Any] = {
            "symbol": symbol.upper(),
            "qty": str(qty),
            "side": side,
            "type": order_type_str,
            "time_in_force": time_in_force
        }

        if order_type == OrderType.LIMIT and limit_price is not None:
            payload["limit_price"] = f"{limit_price:.2f}"

        if client_order_id:
            payload["client_order_id"] = client_order_id

        try:
            resp = httpx.post(url, headers=self.headers, json=payload, timeout=12.0)
            if resp.status_code in (200, 201):
                data = resp.json()
                print(f"[AlpacaBroker] SUCCESS: Dispatched order to Alpaca: {data.get('id')} ({data.get('status')})")
                return data
            else:
                err_msg = resp.text
                print(f"[AlpacaBroker] Order submission rejected by Alpaca ({resp.status_code}): {err_msg}")
                raise RuntimeError(f"Alpaca API rejected order ({resp.status_code}): {err_msg}")
        except httpx.TimeoutException as e:
            # Section 10: Query broker using client_order_id before assuming order was not received
            if client_order_id:
                existing = self.get_order_by_client_id(client_order_id)
                if existing:
                    return existing
            raise RuntimeError(f"Alpaca submission timeout (order state unknown, reconciliation required): {str(e)}")
        except httpx.HTTPError as e:
            print(f"[AlpacaBroker] HTTP error communicating with Alpaca: {e}")
            raise RuntimeError(f"Alpaca connection error: {str(e)}")

    def get_order_by_client_id(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        """Queries Alpaca for an existing order by its deterministic client_order_id."""
        if not self.is_configured or not client_order_id:
            return None
        url = f"{self.base_url}/v2/orders:by_client_order_id?client_order_id={client_order_id}"
        try:
            resp = httpx.get(url, headers=self.headers, timeout=8.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as e:
            print(f"[AlpacaBroker] get_order_by_client_id error: {e}")
        return None

    def cancel_order(self, order_id: str) -> bool:
        """Cancels an open or queued order on Alpaca."""
        if not self.is_configured:
            return False
        url = f"{self.base_url}/v2/orders/{order_id}"
        try:
            resp = httpx.delete(url, headers=self.headers, timeout=8.0)
            return resp.status_code in (200, 204)
        except Exception as e:
            print(f"[AlpacaBroker] cancel_order error: {e}")
            return False

    def cancel_all_orders(self) -> bool:
        """Cancels all open and queued orders on Alpaca."""
        if not self.is_configured:
            return False
        url = f"{self.base_url}/v2/orders"
        try:
            resp = httpx.delete(url, headers=self.headers, timeout=10.0)
            return resp.status_code in (200, 204, 207)
        except Exception as e:
            print(f"[AlpacaBroker] cancel_all_orders error: {e}")
            return False

    def get_latest_quote(self, symbol: str) -> Optional[Dict[str, Any]]:
        """
        Fetches genuine live market quote from Alpaca Data API (Section 4.3 & 4.4).
        Never synthesizes missing bid/ask prices.
        """
        if not self.is_configured:
            return None
        url = f"https://data.alpaca.markets/v2/stocks/{symbol.upper()}/quotes/latest?feed=iex"
        try:
            resp = httpx.get(url, headers=self.headers, timeout=6.0)
            if resp.status_code == 200:
                raw = resp.json().get("quote", {})
                bp = float(raw.get("bp", 0.0))
                ap = float(raw.get("ap", 0.0))
                bs = int(raw.get("bs", 0))
                as_size = int(raw.get("as", 0))
                mid = round((bp + ap) / 2.0, 2) if (bp > 0 and ap > 0) else 0.0

                ts_str = raw.get("t", "")
                epoch = 0.0
                if ts_str:
                    try:
                        from datetime import datetime
                        clean_ts = ts_str.split(".")[0] + "Z" if "." in ts_str else ts_str
                        dt = datetime.fromisoformat(clean_ts.replace("Z", "+00:00"))
                        epoch = dt.timestamp()
                    except Exception:
                        epoch = 0.0

                return {
                    "symbol": symbol.upper(),
                    "bid": bp,
                    "ask": ap,
                    "bid_size": bs,
                    "ask_size": as_size,
                    "mid": mid,
                    "timestamp_utc": ts_str,
                    "timestamp_epoch": epoch,
                    "feed": "iex",
                    "provider": "alpaca",
                    "source_adapter": "alpaca_market_data",
                }
        except Exception as e:
            print(f"[AlpacaBroker] get_latest_quote error for {symbol}: {e}")
        return None

    def fetch_bars_checked(
        self,
        symbol: str,
        days: int = 30,
        timeframe: str = "1Day",
        limit: int = 1000,
        max_pages: int = 50,
    ) -> BrokerQueryResult:
        """
        Paginated historical bar retrieval with explicit completeness reporting (Section 17).
        Sets complete=False on page failure, repeated page token, or max_pages exhaustion.
        """
        req_id = f"bars-{uuid.uuid4().hex[:8]}"
        if not self.is_configured:
            return BrokerQueryResult(
                success=False,
                data={"bars": [], "complete": False, "page_count": 0},
                error_code="NOT_CONFIGURED",
                error_message="Alpaca credentials not configured",
                retrieved_at=datetime.now(timezone.utc),
                request_id=req_id,
            )

        import datetime as dt_mod
        now = dt_mod.datetime.now(dt_mod.timezone.utc)
        start_dt = now - dt_mod.timedelta(days=max(days, 7))
        start_str = start_dt.strftime("%Y-%m-%dT00:00:00Z")
        base_url = (
            f"https://data.alpaca.markets/v2/stocks/{symbol.upper()}/bars"
            f"?timeframe={timeframe}&start={start_str}&limit={min(limit, 1000)}&adjustment=split&feed=iex"
        )
        bars: List[Dict[str, Any]] = []
        seen_ts: set[str] = set()
        seen_tokens: set[str] = set()
        page_token: Optional[str] = None
        pages = 0
        complete = False
        err_code: Optional[str] = None
        err_msg: Optional[str] = None

        try:
            while pages < max_pages:
                url = f"{base_url}&page_token={page_token}" if page_token else base_url
                resp = httpx.get(url, headers=self.headers, timeout=10.0)
                if resp.status_code != 200:
                    err_code = f"HTTP_{resp.status_code}"
                    err_msg = f"Bars page {pages + 1} failed with {resp.status_code}"
                    complete = False
                    break
                body = resp.json()
                raw_bars = body.get("bars") or []
                for b in raw_bars:
                    ts = b.get("t", "")
                    if ts and ts in seen_ts:
                        continue
                    if ts:
                        seen_ts.add(ts)
                    bars.append({
                        "open": float(b.get("o", 0.0)),
                        "high": float(b.get("h", 0.0)),
                        "low": float(b.get("l", 0.0)),
                        "close": float(b.get("c", 0.0)),
                        "volume": int(b.get("v", 0)),
                        "vwap": float(b.get("vw", 0.0)),
                        "timestamp_utc": ts,
                        "timeframe": timeframe,
                        "provider": "alpaca",
                        "feed": "iex",
                        "adjustment": "split",
                    })
                pages += 1
                next_tok = body.get("next_page_token")
                if not next_tok:
                    complete = True
                    page_token = None
                    break
                if next_tok in seen_tokens:
                    err_code = "REPEATED_PAGE_TOKEN"
                    err_msg = f"Pagination loop detected on token {next_tok}"
                    complete = False
                    break
                seen_tokens.add(next_tok)
                page_token = next_tok
            else:
                # Reached max_pages while next_page_token still exists
                err_code = "MAX_PAGES_EXHAUSTED"
                err_msg = f"Pagination reached max_pages={max_pages} with remaining pages"
                complete = False
        except Exception as e:
            err_code = "NETWORK_ERROR"
            err_msg = str(e)
            complete = False

        return BrokerQueryResult(
            success=(err_code is None),
            data={
                "bars": bars,
                "complete": complete,
                "page_count": pages,
                "next_page_token": page_token,
                "requested_start": start_str,
                "timeframe": timeframe,
            },
            error_code=err_code,
            error_message=err_msg,
            retrieved_at=datetime.now(timezone.utc),
            request_id=req_id,
        )

    def get_latest_bars(
        self,
        symbol: str,
        days: int = 30,
        timeframe: str = "1Day",
        limit: int = 1000,
        max_pages: int = 50,
    ) -> List[Dict[str, Any]]:
        """Backward-compatible wrapper returning bars list from fetch_bars_checked."""
        res = self.fetch_bars_checked(symbol=symbol, days=days, timeframe=timeframe, limit=limit, max_pages=max_pages)
        return (res.data or {}).get("bars", []) if res.data else []
