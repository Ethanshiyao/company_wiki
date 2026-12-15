"""发邮件(注册验证码):标准库 smtplib。465 走 SSL,其他端口走 STARTTLS。"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage


def configured(cfg) -> bool:
    return bool(cfg.smtp_host and cfg.smtp_user and cfg.smtp_password)


def send(cfg, to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg.smtp_from or cfg.smtp_user, to, subject
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if cfg.smtp_port == 465:
        with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=ctx, timeout=15) as s:
            s.login(cfg.smtp_user, cfg.smtp_password); s.send_message(msg)
    else:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as s:
            s.starttls(context=ctx); s.login(cfg.smtp_user, cfg.smtp_password); s.send_message(msg)
