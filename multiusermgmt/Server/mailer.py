"""Outgoing email. Without SMTP settings the code is written to the server log (development only)."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

from starlette.concurrency import run_in_threadpool

from config import Settings

logger = logging.getLogger(__name__)


class Mailer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send_verification_code(self, email: str, code: str) -> None:
        s = self._settings
        if not s.smtp_host:
            logger.warning("SMTP_HOST is not set; verification code for %s is %s (development mode)", email, code)
            return
        message = EmailMessage()
        message["Subject"] = "Tang Gou（唐狗）智能体平台注册验证码"
        message["From"] = s.smtp_from or s.smtp_user
        message["To"] = email
        message.set_content(
            f"您的注册验证码是：{code}\n\n"
            f"验证码 {s.verification_code_ttl_minutes} 分钟内有效。如果这不是您本人的操作，请忽略此邮件。\n"
        )
        try:
            await run_in_threadpool(self._send, message)
        except (OSError, smtplib.SMTPException):
            logger.exception("sending the verification email to %s failed", email)

    def _send(self, message: EmailMessage) -> None:
        s = self._settings
        context = ssl.create_default_context()
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=context, timeout=20) as smtp:
                self._deliver(smtp, message)
            return
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            if s.smtp_starttls:
                smtp.starttls(context=context)
            self._deliver(smtp, message)

    def _deliver(self, smtp: smtplib.SMTP, message: EmailMessage) -> None:
        if self._settings.smtp_user:
            smtp.login(self._settings.smtp_user, self._settings.smtp_password)
        smtp.send_message(message)
