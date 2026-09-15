"""Lark Mail integration — pure IMAP/SMTP, no REST API dependency."""

from app.integrations.mail.lark_mail import (
    LarkMailClient,
    MailEnvelope,
    SentReceipt,
    get_mail_client,
    mail_available,
    reset_mail_client,
)

__all__ = [
    "LarkMailClient",
    "MailEnvelope",
    "SentReceipt",
    "get_mail_client",
    "mail_available",
    "reset_mail_client",
]
