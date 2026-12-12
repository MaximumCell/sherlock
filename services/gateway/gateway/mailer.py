"""Magic-link email. Without SMTP_HOST the link is only written to the server log (local testing)."""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

from sherlock_core import config

log = logging.getLogger("sherlock.gateway.mailer")

SUBJECT = "Your Sherlock sign-in link"


def build_message(to: str, link: str, minutes: int) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = SUBJECT
    msg["From"] = config.SMTP_FROM or config.SMTP_USER or "sherlock@localhost"
    msg["To"] = to
    msg.set_content(
        f"Use this link to sign in to Sherlock:\n\n{link}\n\n"
        f"It works once and expires in {minutes} minutes. If you did not ask for it, ignore this email."
    )
    return msg


def _send(msg: EmailMessage) -> None:
    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as smtp:
        if config.SMTP_STARTTLS:
            smtp.starttls(context=ssl.create_default_context())
        if config.SMTP_USER:
            smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
        smtp.send_message(msg)


async def send_magic_link(email: str, link: str) -> bool:
    """Send the sign-in link. Returns True when an email went out (False: logged only or failed).
    Never raises, so a mail outage cannot reveal whether an address is known."""
    if not config.SMTP_HOST:
        log.warning("magic link for %s: %s", email, link)
        return False
    try:
        await asyncio.to_thread(_send, build_message(email, link, config.LOGIN_TOKEN_MINUTES))
        log.info("magic link sent", extra={"to_domain": email.rpartition("@")[2]})
        return True
    except Exception:
        log.exception("could not send the magic link email")
        return False
