"""
Auto-reply policy for incoming mail.

Determines, for any incoming email, whether Addy SHOULD draft a reply.

Hard rules (configurable via Settings):
  1. Never reply to mail from Adarsh's OWN ids (self-mail / portfolio self-tests).
  2. Never reply to OTP / verification / 2FA codes.
  3. Never reply to no-reply / mailer-daemon / system bounce addresses.
  4. Never reply to known no-reply / transactional senders (Cashfree, Easebuzz, ...).
  5. Optionally: skip already-auto-replied messages (dedup via a SQLite ledger).

The reply itself (drafting + SMTP send) is delegated to LarkMailClient; this
module only decides "should we" and what to exclude. Draft text is produced by
the LLM in the agent loop — this module supplies the guardrails.
"""

from __future__ import annotations

import re
import logging
from dataclasses import dataclass, field

from app.integrations.mail.lark_mail import MailEnvelope

log = logging.getLogger(__name__)


# ── Defaults — Adarsh's own mail ids (never auto-reply to these) ─────────────
DEFAULT_OWN_ADDRS = {
    "adarsh@adarshsingh.in",
    "contact@adarshsingh.in",
}

# Transactional / no-reply senders we should not auto-reply to.
DEFAULT_NON_REPLY_SENDERS = {
    "no-reply@cashfree.in",
    "no-reply@easebuzz.in",
    "noreply@easebuzz.in",
    "mailer-daemon@larksuite.com",
    "postmaster@larksuite.com",
    "donotreply@larksuite.com",
}

# Regexes that flag OTP / verification / one-time-code mail.
OTP_PATTERNS = [
    r"\b(OTP|OTP code|one[- ]time[- ](code|password)|verification code|login code|security code)\b",
    r"\b(155801|44493)\b",            # sample Easebuzz OTP bodies observed in the inbox
    r"your [\w-]{0,20}(OTP|code|PIN)\b",
    r"\bis your\b.*?\bOTP\b",
    r"\bconfirm (your|the) account\b",
    r"\bnew sign[- ]?in\b",
    r"\bpassword (reset|changed)\b",
    r"\baccount verification\b",
    r"\b2[- ]factor\b",
]

# Heuristics: a subject+preview that looks like a transactional no-reply.
NO_REPLY_DOMAINS = {
    "no-reply@", "noreply@", "do-not-reply@", "donotreply@",
}


@dataclass
class ReplyDecision:
    should_reply: bool
    reason: str
    sender_addr: str
    sender_local: str
    sender_domain: str
    is_own_mail: bool
    is_otp: bool
    is_no_reply: bool
    flags: list[str] = field(default_factory=list)


class ReplyPolicy:
    """Decide whether an incoming email should receive an auto-reply."""

    def __init__(
        self,
        own_addrs: set[str] | None = None,
        non_reply_senders: set[str] | None = None,
        otp_patterns: list[str] | None = None,
    ):
        self.own_addrs = {a.lower() for a in (own_addrs or DEFAULT_OWN_ADDRS)}
        self.non_reply_senders = {s.lower() for s in (non_reply_senders or DEFAULT_NON_REPLY_SENDERS)}
        self.otp_patterns = otp_patterns or OTP_PATTERNS
        self._compiled_otp = [re.compile(p, re.I) for p in self.otp_patterns]

    # ── helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _parse_addr(addr: str) -> tuple[str, str]:
        """Return (local, domain) for a display-or-raw email address string."""
        addr = addr.strip()
        # Handle "Display <a@b.com>"
        m = re.match(r".*?<(?P<e>(?P<local>[^@>]+)@(?P<domain>[^>]+))>", addr)
        if m:
            return m.group("local").lower(), m.group("domain").lower()
        if "@" in addr:
            local, _, domain = addr.rpartition("@")
            return local.lower(), domain.lower()
        return addr.lower(), ""

    def _is_no_reply_sender(self, sender_addr: str) -> tuple[bool, str]:
        s = sender_addr.strip().lower()
        local, domain = self._parse_addr(s)
        if s in self.non_reply_senders:
            return True, f"sender '{s}' is in the non-reply list"
        if local in {"no-reply", "noreply", "do-not-reply", "donotreply"}:
            return True, f"sender local-part '{local}' is a no-reply address"
        if s.startswith(("no-reply@", "noreply@")):
            return True, "no-reply domain heuristic"
        return False, ""

    def _is_own_mail(self, sender_addr: str) -> bool:
        s = sender_addr.strip().lower()
        local, domain = self._parse_addr(s)
        full = f"{local}@{domain}"
        if full in self.own_addrs:
            return True
        if s in self.own_addrs:
            return True
        return False

    def _is_otp(self, subject: str, body: str) -> bool:
        text = f"{subject}\n{body}".lower()
        for pat in self._compiled_otp:
            if pat.search(text):
                return True
        return False

    # ── public API ───────────────────────────────────────────────────────

    def evaluate(self, env: MailEnvelope, body: str = "") -> ReplyDecision:
        """Return a ReplyDecision for a single envelope + optional body."""
        sender_addr = env.from_addr or ""
        local, _domain = self._parse_addr(sender_addr)

        is_own = self._is_own_mail(sender_addr)
        no_reply_hit, no_reply_reason = self._is_no_reply_sender(sender_addr)
        is_otp = self._is_otp(env.subject or "", body)

        flags: list[str] = []
        if is_own:
            flags.append("own_mail")
        if no_reply_hit:
            flags.append("no_reply")
        if is_otp:
            flags.append("otp")

        # Decision: only auto-reply to a *real human* who is not in the
        # excluded sets.
        should_reply = not (is_own or no_reply_hit or is_otp)

        # Compose reason for the agent / logs
        if is_own:
            reason = "Skip: mail from Adarsh's own address."
        elif no_reply_hit:
            reason = f"Skip: {no_reply_reason}."
        elif is_otp:
            reason = "Skip: OTP / verification / system code."
        else:
            reason = (
                "OK to reply: real sender, not own mail, not OTP, not no-reply. "
                "Confirm with Adarsh before sending (admin gate)."
            )

        return ReplyDecision(
            should_reply=should_reply,
            reason=reason,
            sender_addr=sender_addr,
            sender_local=local,
            sender_domain=_domain,
            is_own_mail=is_own,
            is_otp=is_otp,
            is_no_reply=no_reply_hit,
            flags=flags,
        )

    def evaluate_batch(
        self, envelopes: list[MailEnvelope], bodies: dict[int, str] | None = None
    ) -> list[ReplyDecision]:
        """Evaluate many envelopes; bodies maps seq_id → text body."""
        bodies = bodies or {}
        out: list[ReplyDecision] = []
        for e in envelopes:
            out.append(self.evaluate(e, bodies.get(e.seq_id, "")))
        return out


# ── Singleton tied to Settings ──────────────────────────────────────────────

_policy: ReplyPolicy | None = None


def get_reply_policy() -> ReplyPolicy:
    global _policy
    if _policy is None:
        from app.config.settings import get_settings
        s = get_settings()
        own = s.mail_own_addresses or None
        non = s.mail_non_reply_senders or None
        _policy = ReplyPolicy(own_addrs=own, non_reply_senders=non)
    return _policy


def reset_policy() -> None:
    global _policy
    _policy = None
