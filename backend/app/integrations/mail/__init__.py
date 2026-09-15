"""Lark Mail integration — Addy's unified mail path.

Two layers:
  1. Read   — pure IMAP (no REST), Addy's own client
  2. Send   — via portfolio REST (single pipeline), Addy's own SMTP as fallback
"""

from app.integrations.mail.lark_mail import (
    LarkMailClient,
    MailEnvelope,
    SentReceipt,
    get_mail_client,
    mail_available,
    reset_mail_client,
)
from app.integrations.mail.reply_policy import (
    ReplyDecision,
    ReplyPolicy,
    get_reply_policy,
    reset_policy,
)
from app.integrations.mail.portfolio_mail import (
    PortfolioMailClient,
    get_portfolio_mail,
    reset_portfolio_mail,
)

__all__ = [
    "LarkMailClient",
    "MailEnvelope",
    "SentReceipt",
    "get_mail_client",
    "mail_available",
    "reset_mail_client",
    "ReplyDecision",
    "ReplyPolicy",
    "get_reply_policy",
    "reset_policy",
    "PortfolioMailClient",
    "get_portfolio_mail",
    "reset_portfolio_mail",
]
