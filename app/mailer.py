"""Outgoing email behind one interface, like providers.AuthProviderAdapter.

Clerk sends the auth emails itself (FR-AUTH-014); this is for the
application's own: a join request reaching the organizers (FR-PE-002), the
decision reaching the requester, a waitlist promotion (FR-PE-010).

Plain SMTP through the standard library, so any provider works without a
dependency: Gmail with an app password, or the SMTP endpoint of Resend,
SendGrid, Mailgun or Postmark. Configured from the environment:

  MAIL_SERVER    host; unset means log the email instead of sending it
  MAIL_PORT      default 587
  MAIL_USERNAME  MAIL_PASSWORD
  MAIL_FROM      the From address; defaults to MAIL_USERNAME
  MAIL_USE_TLS   STARTTLS, default on ("0" to turn off)

With MAIL_SERVER unset -- local development and the test suite -- each email
is written to the log, so a missing configuration is visible rather than
silent.
"""

import smtplib
from email.message import EmailMessage

from flask import current_app

TIMEOUT_SECONDS = 10


class Mailer:

    @staticmethod
    def send(to, subject, body):
        """Send one plain-text email. Returns True if it was handed to the
        server (or logged, when none is configured). Raises on failure, so
        callers decide whether a lost email matters."""
        config = current_app.config
        if not config.get("MAIL_SERVER"):
            current_app.logger.info("Email (MAIL_SERVER unset, not sent) to %s: %s\n%s",
                                    to, subject, body)
            return True

        message = EmailMessage()
        message["From"] = config.get("MAIL_FROM") or config.get("MAIL_USERNAME")
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)

        with smtplib.SMTP(config["MAIL_SERVER"], config.get("MAIL_PORT") or 587,
                          timeout=TIMEOUT_SECONDS) as server:
            if config.get("MAIL_USE_TLS", True):
                server.starttls()
            if config.get("MAIL_USERNAME"):
                server.login(config["MAIL_USERNAME"], config.get("MAIL_PASSWORD") or "")
            server.send_message(message)
        return True
