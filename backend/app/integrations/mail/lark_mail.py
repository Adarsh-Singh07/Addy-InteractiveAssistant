"""
Lark Mail integration — pure IMAP/SMTP, zero REST API dependency.

Uses Python's stdlib imaplib + smtplib. Credentials come from Settings
(MAIL_* env vars). No REST tokens, no app API keys, no OAuth flows needed.

The "authorization code" shown in the Lark Mail settings page (a one-time
password for third-party clients) is used directly as the IMAP/SMTP password.
"""

from __future__ import annotations

import email
import email.header
import email.mime.multipart
import email.mime.text
import email.policy
import email.utils
import imaplib
import re
import smtplib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import logging

from app.config.settings import get_settings

log = logging.getLogger(__name__)


# ── Dataclasses ──────────────────────────────────────────────────────────────


@dataclass
class MailEnvelope:
    """Summary of a single received email."""
    seq_id: int                       # IMAP message sequence number (1-based)
    date: datetime
    subject: str
    from_addr: str
    to_addrs: list[str]
    has_attachment: bool
    is_unread: bool
    preview: str = ""                 # first ~300 chars of plain body


@dataclass
class SentReceipt:
    """Confirmation after an SMTP send."""
    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None


# ── Header parsing helpers ──────────────────────────────────────────────────


def _decode_header(raw: str) -> str:
    """Decode an RFC 2047 encoded email header into a readable string."""
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(raw)
        out = []
        for value, enc in parts:
            if isinstance(value, bytes):
                out.append(value.decode("utf-8", errors="replace"))
            else:
                out.append(str(value))
        return "".join(out)
    except Exception:
        return raw


def _parse_date(raw: str) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return datetime.now(timezone.utc)


# ── Core Client ──────────────────────────────────────────────────────────────


class LarkMailClient:
    """
    IMAP + SMTP client for Lark Mail.

    - IMAP: imap.larksuite.com:993 (SSL) — for reading / searching / listing
    - SMTP: smtp.larksuite.com:465 (SSL) — for sending / replying

    No REST API dependency. The Lark "authorization code" is the password.
    """

    def __init__(
        self,
        email_addr: str,
        password: str,
        imap_host: str = "imap.larksuite.com",
        imap_port: int = 993,
        smtp_host: str = "smtp.larksuite.com",
        smtp_port: int = 465,
        display_name: str = "Adarsh Singh",
    ):
        self.email_addr = email_addr
        self.password = password
        self.imap_host = imap_host
        self.imap_port = imap_port
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.display_name = display_name

    # ── IMAP: connect / disconnect ─────────────────────────────────────────

    def _imap(self, readonly: bool = True, mailbox: str = "INBOX") -> imaplib.IMAP4_SSL:
        M = imaplib.IMAP4_SSL(self.imap_host, self.imap_port)
        M.login(self.email_addr, self.password)
        M.select(mailbox, readonly=readonly)
        return M

    # ── IMAP: reading ──────────────────────────────────────────────────────

    def list_mailboxes(self) -> list[dict[str, str]]:
        """Return every mailbox (name + flags) on the account."""
        M = self._imap(readonly=True, mailbox="INBOX")
        try:
            status, data = M.list()
            results = []
            for raw in data or []:
                if not raw:
                    continue
                decoded = raw.decode("utf-8", errors="replace")
                m = re.match(r"\((.*?)\) [\"/]+ (\S+)", decoded)
                if m:
                    results.append({"flags": m.group(1), "name": m.group(2)})
            return results
        finally:
            M.logout()

    def fetch_inbox(
        self,
        limit: int = 20,
        unread_only: bool = False,
        mailbox: str = "INBOX",
    ) -> list[MailEnvelope]:
        """Fetch the most recent `limit` messages from `mailbox`, newest first."""
        M = self._imap(readonly=True, mailbox=mailbox)
        envelopes: list[MailEnvelope] = []
        try:
            criteria = "UNSEEN" if unread_only else "ALL"
            status, data = M.search(None, criteria)
            if status != "OK":
                raise RuntimeError(f"IMAP SEARCH failed: {data}")
            msg_ids: list[bytes] = (data[0] or b"").split()
            if not msg_ids:
                return []
            recent = msg_ids[-limit:]
            ids_str = ",".join(x.decode("ascii") for x in recent)

            # Fetch headers + first 500 bytes of raw body per message, without
            # marking \Seen. RFC822 is the full message; we parse it locally
            # and slice the body ourselves.
            fetch_cmd = "(BODY.PEEK[HEADER] BODY.PEEK[0]<0,500>)"
            status, fetched = M.fetch(ids_str, fetch_cmd)
            if status != "OK":
                raise RuntimeError(f"IMAP FETCH failed: {fetched}")

            # Map sequence-id → (raw_headers, body_snippet)
            by_seq: dict[str, tuple[bytes, bytes]] = {}
            for item in fetched or []:
                if not isinstance(item, tuple):
                    continue
                # item[0] is the envelope tag e.g. b'1 [HEADER (Subject ...) {354}\r\n'
                # Extract sequence number: the integer before the first space
                first = item[0].decode("utf-8", errors="replace").split(None, 1)
                seq_str = first[0].strip("()")
                # Collect bytes: item[1] is header bytes, item[2] is body snippet
                hdr_bytes = b""
                body_bytes = b""
                for part in item[1:]:
                    if not isinstance(part, bytes):
                        continue
                    if b"\r\n" in part[:100] and part[:1] == b"1":
                        # This is a body part (starts with multipart boundary marker etc.)
                        body_bytes = part
                    else:
                        hdr_bytes = part or b""
                by_seq[seq_str] = (hdr_bytes, body_bytes)

            for seq in recent:
                seq_str = seq.decode("ascii")
                hdr, body = by_seq.get(seq_str, (b"", b""))
                msg = email.message_from_bytes(hdr, policy=email.policy.default)
                subject = _decode_header(msg.get("Subject", "")) or "(no subject)"
                from_addr = _decode_header(msg.get("From", ""))
                to_addrs = [str(x) for x in (msg.get_all("To") or [])]
                date_dt = _parse_date(msg.get("Date", ""))

                # Extract preview from body snippet (raw text, not HTML)
                preview = ""
                if body:
                    preview = " ".join(
                        body.decode("utf-8", errors="replace")[:300].split()
                    )

                # Detect attachment: look for Content-Disposition: attachment
                # or a filename= field in headers
                has_attachment = bool(
                    re.search(rb'disposition\s*[:=]\s*["\']?attachment', hdr, re.I)
                    or re.search(rb'filename\s*[:=]\s*["\'][^"\']+', hdr, re.I)
                )

                envelopes.append(MailEnvelope(
                    seq_id=int(seq_str),
                    date=date_dt,
                    subject=subject,
                    from_addr=from_addr,
                    to_addrs=to_addrs,
                    has_attachment=has_attachment,
                    is_unread=unread_only,  # if we only fetched unread, all are unread
                    preview=preview,
                ))
        finally:
            M.logout()

        envelopes.sort(key=lambda e: e.date, reverse=True)
        return envelopes

    def read_message(self, seq_id: int, mailbox: str = "INBOX") -> dict[str, Any]:
        """Read full content of one message by its 1-based sequence number."""
        M = self._imap(readonly=True, mailbox=mailbox)
        try:
            status, data = M.fetch(str(seq_id), "(BODY.PEEK[HEADER] BODY.PEEK[1])")
            if status != "OK" or not data:
                return {"success": False, "error": "Could not fetch message"}

            raw = b""
            for item in data or []:
                if isinstance(item, tuple):
                    for part in item[1:]:
                        if isinstance(part, bytes):
                            raw += part
            msg = email.message_from_bytes(raw, policy=email.policy.default)

            text_parts: list[str] = []
            html_parts: list[str] = []
            attachments: list[dict[str, Any]] = []

            if msg.is_multipart():
                for part in msg.walk():
                    ct = part.get_content_type()
                    disp = (part.get("Content-Disposition") or "").lower()
                    filename = part.get_filename()
                    if ct == "text/plain" and not filename:
                        text_parts.append(part.get_content())
                    elif ct == "text/html" and not filename:
                        html_parts.append(part.get_content())
                    elif filename or ("attachment" in disp):
                        attachments.append({"name": filename or "attachment", "type": ct})
            else:
                if msg.get_content_type().startswith("text/"):
                    text_parts.append(msg.get_content())

            return {
                "success": True,
                "seq_id": seq_id,
                "subject": _decode_header(msg.get("Subject", "")) or "(no subject)",
                "from": _decode_header(msg.get("From", "")),
                "to": [str(x) for x in (msg.get_all("To") or [])],
                "cc": [str(x) for x in (msg.get_all("Cc") or [])],
                "date": msg.get("Date", ""),
                "message_id": msg.get("Message-ID", ""),
                "in_reply_to": msg.get("In-Reply-To", ""),
                "body": "\n".join(text_parts),
                "html_body": "\n".join(html_parts),
                "attachments": attachments,
            }
        finally:
            M.logout()

    def search_messages(self, query: str, limit: int = 10, mailbox: str = "INBOX") -> list[MailEnvelope]:
        """Keyword search across subject / sender / preview (recent window)."""
        envelopes = self.fetch_inbox(limit=max(limit * 3, 30), unread_only=False, mailbox=mailbox)
        q = query.lower()
        matched = [
            e for e in envelopes
            if q in e.subject.lower()
            or q in e.preview.lower()
            or q in e.from_addr.lower()
        ]
        return matched[:limit]

    # ── SMTP: sending ──────────────────────────────────────────────────────

    def send_email(
        self,
        to: str,
        subject: str,
        body: str,
        cc: Optional[list[str]] = None,
        html_body: Optional[str] = None,
        in_reply_to: Optional[str] = None,
        references: Optional[str] = None,
        from_display: Optional[str] = None,
    ) -> SentReceipt:
        """Send an email over SMTP. Pure stdlib — no REST API calls."""
        display = from_display or self.display_name
        from_addr = f'"{display}" <{self.email_addr}>'

        if html_body:
            msg = email.mime.multipart.MIMEMultipart("alternative")
            msg.attach(email.mime.text.MIMEText(body, "plain"))
            msg.attach(email.mime.text.MIMEText(html_body, "html"))
        else:
            msg = email.mime.text.MIMEText(body, "plain")

        msg["From"] = from_addr
        msg["To"] = to
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid()
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references

        try:
            with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=30) as s:
                s.login(self.email_addr, self.password)
                recipients = [to] + (cc or [])
                s.sendmail(self.email_addr, recipients, msg.as_string())
            # Positional-only log message — safe to call from background threads
            # where structlog's contextvar-based trace-id processor is not
            # reliably set up (would otherwise raise TypeError).
            log.info("Email sent to %s (%s)", to, subject)
            return SentReceipt(success=True, message_id=msg["Message-ID"])
        except Exception as exc:
            log.error("SMTP send failed to %s: %s", to, str(exc))
            return SentReceipt(success=False, error=str(exc))

    # ── Health ─────────────────────────────────────────────────────────────

    def health_check(self) -> dict[str, Any]:
        """Verify IMAP + SMTP connectivity. No side effects."""
        result: dict[str, Any] = {"imap": False, "smtp": False}
        try:
            M = self._imap(readonly=True, mailbox="INBOX")
            M.logout()
            result["imap"] = True
        except Exception as exc:
            result["imap_error"] = str(exc)
        try:
            with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=15) as s:
                s.login(self.email_addr, self.password)
            result["smtp"] = True
        except Exception as exc:
            result["smtp_error"] = str(exc)
        return result


# ── Module-level singleton (lazy init) ──────────────────────────────────────

_client: Optional[LarkMailClient] = None


def get_mail_client() -> LarkMailClient:
    """Return a singleton LarkMailClient built from Settings (MAIL_* vars)."""
    global _client
    if _client is None:
        s = get_settings()
        if not s.mail_enabled:
            log.warning("Mail client requested but MAIL_ENABLED is false")
        _client = LarkMailClient(
            email_addr=s.mail_imap_username,
            password=(s.mail_app_password.get_secret_value() if s.mail_app_password else ""),
            imap_host=s.mail_imap_host,
            imap_port=s.mail_imap_port,
            smtp_host=s.mail_smtp_host,
            smtp_port=s.mail_smtp_port,
            display_name=s.mail_display_name,
        )
    return _client


def mail_available() -> bool:
    """True if mail is enabled and credentials are present."""
    s = get_settings()
    return s.mail_enabled and bool(s.mail_app_password)


def reset_mail_client() -> None:
    global _client
    _client = None
