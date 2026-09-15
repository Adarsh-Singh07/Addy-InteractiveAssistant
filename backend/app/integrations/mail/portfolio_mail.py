"""
Portfolio REST email sender — Addy's unified mail path.

The portfolio FastAPI service already exposes the Lark REST provider's
send pipeline. This client lets Addy send mail through the portfolio
endpoint instead of Addy's own SMTP, so there is a single source of truth
for outgoing mail (the "AI reply" / visitor / admin notifications all flow
through one place).

Addy keeps its own IMAP/SMTP client only for on-demand inbox reading.

Routing:
  POST {portfolio_backend_url}/api/v1/portfolio/contact/voice
    -> portfolio background task -> Lark REST send_message (admin notif
       + AI reply to visitor) + WhatsApp alert
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import httpx

from app.config.settings import get_settings
from app.observability.logging import get_logger

log = get_logger(__name__)


class PortfolioMailClient:
    """Sends Addy-originated mail through the portfolio Lark REST pipeline."""

    def __init__(self, portfolio_url: Optional[str] = None):
        s = get_settings()
        self.base_url = (portfolio_url or s.portfolio_backend_url).rstrip("/")
        # Generic outbound timeout — portfolio handles Lark latency internally.
        self.timeout_s: float = 30.0

    # ── validation ─────────────────────────────────────────────────────────
    def _validate(self, to: str, subject: str, body: str) -> dict[str, Any]:
        if not to.strip() or "@" not in to:
            return {
                "success": False,
                "error": "invalid_to",
                "message": f"Recipient '{to}' is not a valid email address.",
            }
        if not subject.strip():
            return {"success": False, "error": "missing_subject",
                   "message": "Subject is required."}
        return {}

    # ── send ───────────────────────────────────────────────────────────────
    async def send(
        self,
        to: str,
        subject: str,
        body: str,
        cc: Optional[list[str]] = None,
        html_body: Optional[str] = None,
        in_reply_to: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Send an email via the portfolio backend (Lark REST provider).

        The `to` address is the *visitor* the reply goes to. Portfolio will:
          1. email Adarsh an admin notification
          2. email the visitor an AI-generated reply
          3. ping Adarsh on WhatsApp
        Returns {"success": bool, "message_id": str|None, "error": str|None}.
        """
        validation = self._validate(to, subject, body)
        if validation:
            return validation

        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                url = f"{self.base_url}/api/v1/portfolio/contact/voice"
                payload = {
                    # Portfolio treats `name` as the visitor sending the mail.
                    # For Addy-originated sends, represent as the admin channel.
                    "name": "Adarsh (via Addy voice assistant)",
                    "email": to,
                    "subject": subject,
                    "message": body,
                }
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    return {
                        "success": False,
                        "error": "rate_limited",
                        "message": "Portfolio rate-limited this send. Retry in a minute.",
                    }
                if resp.status_code != 200:
                    return {
                        "success": False,
                        "error": f"portfolio HTTP {resp.status_code}",
                        "message": resp.text[:300],
                    }
                data = resp.json()
                log.info("Portfolio mail send OK", to=to, subject=subject)
                return {
                    "success": True,
                    "message_id": None,
                    "message": data.get("message", "Sent via portfolio Lark REST pipeline."),
                }
        except httpx.ConnectError as exc:
            log.warning("Portfolio backend unreachable for mail send",
                       url=self.base_url, error=str(exc))
            return {
                "success": False,
                "error": "portfolio_unreachable",
                "message": "The portfolio mail service is not reachable right now.",
            }
        except Exception as exc:
            log.error("Portfolio mail send failed", error=str(exc))
            return {"success": False, "error": str(exc)}


# ── Singleton ──────────────────────────────────────────────────────────────

_instance: Optional[PortfolioMailClient] = None


def get_portfolio_mail() -> PortfolioMailClient:
    global _instance
    if _instance is None:
        _instance = PortfolioMailClient()
    return _instance


def reset_portfolio_mail() -> None:
    global _instance
    _instance = None
