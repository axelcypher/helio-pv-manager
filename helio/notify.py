"""Notifications. Channels register in CHANNELS; adding WhatsApp or anything else later is
one more class with `send(subject, text)`. An HTML body (only mail shows it) and a subject
tag like "Bericht" come as keywords; channels that cannot use them ignore them."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import httpx

from .config import Config

log = logging.getLogger(__name__)


class Channel:
    name = ""
    label = ""

    def __init__(self, conf: dict[str, Any], config: Config):
        self.conf = conf
        self.config = config

    def configured(self) -> bool:
        return bool(self.conf.get("enabled"))

    async def send(self, subject: str, text: str, **extra: Any) -> None:
        raise NotImplementedError


class EmailChannel(Channel):
    name = "email"
    label = "E-Mail"

    def configured(self) -> bool:
        return bool(self.conf.get("enabled") and self.conf.get("to") and self.config.smtp_host)

    async def send(self, subject: str, text: str, html: str | None = None, tag: str = "", **_: Any) -> None:
        msg = EmailMessage()
        msg["Subject"] = f"[{tag}] Helio: {subject}" if tag else f"Helio: {subject}"
        msg["From"] = self.config.smtp_from
        msg["To"] = ", ".join(self.conf["to"])
        body = text
        if self.config.public_url:
            body += f"\n\n{self.config.public_url}"
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")

        def _send() -> None:
            with smtplib.SMTP(self.config.smtp_host, self.config.smtp_port, timeout=15) as smtp:
                if self.config.smtp_starttls:
                    smtp.starttls()
                if self.config.smtp_username:
                    smtp.login(self.config.smtp_username, self.config.smtp_password)
                smtp.send_message(msg)

        await asyncio.to_thread(_send)


class DiscordChannel(Channel):
    name = "discord"
    label = "Discord"

    def configured(self) -> bool:
        return bool(self.conf.get("enabled") and self.conf.get("webhook"))

    async def send(self, subject: str, text: str, **_: Any) -> None:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(self.conf["webhook"], json={"content": f"**{subject}**\n{text}"})
            r.raise_for_status()


class TelegramChannel(Channel):
    name = "telegram"
    label = "Telegram"

    def configured(self) -> bool:
        return bool(self.conf.get("enabled") and self.conf.get("token") and self.conf.get("chat_id"))

    async def send(self, subject: str, text: str, **_: Any) -> None:
        url = f"https://api.telegram.org/bot{self.conf['token']}/sendMessage"
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(url, json={"chat_id": self.conf["chat_id"], "text": f"{subject}\n{text}"})
            r.raise_for_status()


CHANNELS: dict[str, type[Channel]] = {c.name: c for c in (EmailChannel, DiscordChannel, TelegramChannel)}

RULE_LABELS = {
    "charge_start": "Laden gestartet",
    "charge_end": "Ladevorgang beendet",
    "battery_full": "Batterie voll",
    "device_offline": "Gerät nicht erreichbar / wieder da",
    "device_error": "Gerätefehler oder Warnung",
    "control_fallback": "Wallbox im Rückfallbetrieb",
    "weekly_report": "Wochenbericht (sonntags 21:30)",
}


# a message that did not get through is tried again after these pauses (seconds)
RETRY_AFTER_S = (60, 300, 900)


class Notifier:
    def __init__(self, config: Config, get_conf):
        self.config = config
        self.get_conf = get_conf

    def channels(self) -> list[Channel]:
        conf = self.get_conf()
        return [cls(conf.get(name, {}), self.config) for name, cls in CHANNELS.items()]

    async def notify(self, rule: str, subject: str, text: str, force: bool = False, only: set[str] | None = None, **extra: Any) -> dict[str, str]:
        """only: the names of the channels to use (default: every configured one)."""
        if not force and not self.config.notify:
            log.info("Benachrichtigung unterdrückt (HELIO_NOTIFY=false): %s", subject)
            return {}
        conf = self.get_conf()
        if not force and not conf.get("rules", {}).get(rule):
            return {}
        results: dict[str, str] = {}
        for channel in self.channels():
            if not channel.configured() or (only is not None and channel.name not in only):
                continue
            try:
                await channel.send(subject, text, **extra)
                results[channel.name] = "ok"
            except Exception as exc:
                err = _safe_error(exc)
                log.warning("Benachrichtigung über %s fehlgeschlagen: %s", channel.name, err)
                results[channel.name] = f"Fehler: {err}"
        return results

    async def retry(self, results: dict[str, str], rule: str, subject: str, text: str, **extra: Any) -> None:
        """Sends a message again over the channels that failed in `results`; takes up to 21
        minutes, so only in the background."""
        for pause in RETRY_AFTER_S:
            failed = {name for name, result in results.items() if result != "ok"}
            if not failed:
                return
            await asyncio.sleep(pause)
            results = await self.notify(rule, subject, text, only=failed, **extra)


def _safe_error(exc: Exception) -> str:
    """Error text without URLs: a Telegram token or Discord webhook is part of the URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    import re

    return re.sub(r"https?://\S+", "<URL>", str(exc))[:300]
