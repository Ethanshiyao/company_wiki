"""发邮件(注册验证码):标准库 smtplib。465 走 SSL,其他端口走 STARTTLS。"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage


SSL_PORTS = (465, 994)             # 一连上就是 SSL 的端口;其余先明文再 STARTTLS


def configured(cfg) -> bool:
    return bool(cfg.smtp_host and cfg.smtp_user and cfg.smtp_password)


def send(cfg, to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg.smtp_from or cfg.smtp_user, to, subject
    msg.set_content(body)
    ctx = ssl.create_default_context()

    def go(implicit_ssl: bool):
        if implicit_ssl:
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=ctx, timeout=15) as s:
                s.login(cfg.smtp_user, cfg.smtp_password); s.send_message(msg)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as s:
                s.starttls(context=ctx); s.login(cfg.smtp_user, cfg.smtp_password); s.send_message(msg)

    first = cfg.smtp_port in SSL_PORTS
    try:
        go(first)
    except (smtplib.SMTPServerDisconnected, ssl.SSLError, ConnectionResetError, smtplib.SMTPNotSupportedError):
        go(not first)               # 端口和加密方式没对上(SSL 端口当 STARTTLS 用,或反过来):换一种再试一次
