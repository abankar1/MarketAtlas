"""
Deep research limits for the hosted app.

A live research run costs real money (up to `research_budget_usd`, usually
$0.30-1.10), so three limits apply before one starts:

    per visitor   `research_visitor_limit` live runs a day (default 3)
    per server    `research_daily_limit` live runs a day (default 10)
    at once       `research_max_concurrent` runs on this server (default 2)

A visitor is the IP address that the reverse proxy in front of the app puts
in the header named by `client_ip_header` (Caddy sets "X-Real-IP"). Only set
that when visitors can reach the app through that proxy alone: otherwise
anyone could send the header and pick their own address. An IPv6 address
counts by its /64 network, the block one home or phone usually gets. With no
header, or no address in it, the browser session is the visitor; a reload
starts a new session, so there the server-wide cap is what bounds spend.

Counts live in memory and reset at midnight (app time) or when the app
restarts. Addresses are never stored or logged. Replays of recorded runs are
free and skip all three limits.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import threading

DEFAULT_VISITOR_LIMIT = 3
DEFAULT_MAX_CONCURRENT = 2


def visitor_key(ip: str | None, session_id: str | None) -> str:
    """'ip:<address>' (IPv6 by its /64) when `ip` parses, else 'session:<id>'."""
    try:
        addr = ipaddress.ip_address((ip or "").split(",")[0].strip())
    except ValueError:
        return f"session:{session_id or ''}"
    if addr.version == 6:
        if addr.ipv4_mapped is not None:          # ::ffff:203.0.113.7
            return f"ip:{addr.ipv4_mapped}"
        return f"ip:{ipaddress.ip_network(f'{addr}/64', strict=False)}"
    return f"ip:{addr}"


class ResearchLimits:
    """Counters for live research runs, shared by every session on the server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day = ""
        self._server = 0
        self._visitors: dict[str, int] = {}
        self.running = 0

    def start(
        self,
        visitor: str,
        *,
        daily_limit: int,
        visitor_limit: int,
        max_concurrent: int,
        today: str | None = None,
    ) -> str | None:
        """
        Count one live run for `visitor` and take a running slot, or return a
        message saying which limit stops it. A refused run counts toward
        nothing. Call finish() when an allowed run ends, however it ends.
        """
        today = today or dt.date.today().isoformat()
        with self._lock:
            if today != self._day:
                self._day, self._server, self._visitors = today, 0, {}
            if self._server >= daily_limit:
                return (
                    f"Deep research has reached today's limit of {daily_limit} questions. "
                    "Please try again tomorrow, or turn off **Deep research** for a "
                    "quick answer from the price data."
                )
            used = self._visitors.get(visitor, 0)
            if used >= visitor_limit:
                plural = "s" if visitor_limit != 1 else ""
                return (
                    f"You've used today's {visitor_limit} Deep research question{plural}. "
                    "Please come back tomorrow, or turn off **Deep research** for a "
                    "quick answer from the price data."
                )
            if self.running >= max_concurrent:
                return (
                    "The research team is busy with other questions right now. "
                    "Please try again in a minute or two."
                )
            self._server += 1
            self._visitors[visitor] = used + 1
            self.running += 1
        return None

    def finish(self) -> None:
        """Give back the running slot an allowed run took."""
        with self._lock:
            self.running = max(0, self.running - 1)


__all__ = [
    "DEFAULT_MAX_CONCURRENT", "DEFAULT_VISITOR_LIMIT", "ResearchLimits", "visitor_key",
]
