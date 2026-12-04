"""Notification service.

Sends notifications via email, Slack, Discord, Gotify, ntfy, or generic webhook
when backup events occur.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import smtplib
import socket
from datetime import datetime, timezone
from email.mime.text import MIMEText
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

# Addresses refused as notification targets: IPv4/IPv6 link-local, which
# includes cloud instance metadata (169.254.169.254). Private LAN ranges are
# intentionally allowed — self-hosted webhooks commonly point at the LAN.
# Link-local and cloud metadata are always blocked. Private, loopback and
# reserved ranges are blocked too unless the operator opts in: the app sits on
# the Docker host's network, so a webhook pointed at 127.0.0.1 or 192.168.x.x
# reaches internal services, and the synchronous "test channel" endpoint makes
# that a usable probe. Self-hosted Gotify/ntfy on a LAN is the legitimate case
# for ALLOW_PRIVATE_NOTIFICATION_URLS=true.
_BLOCKED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)

# Private/LAN destinations are permitted by default: this is a homelab tool and
# a self-hosted Gotify/ntfy on 192.168.x.x is the common case. Set
# BLOCK_PRIVATE_NOTIFICATION_URLS=true to refuse them, which is worth doing if
# the app is reachable by anyone you would not trust to probe your network.
_BLOCK_PRIVATE = os.getenv("BLOCK_PRIVATE_NOTIFICATION_URLS", "false").lower() == "true"


def _validate_outbound_url(url: str) -> None:
    """Reject non-HTTP(S) schemes and link-local / metadata destinations.

    Raises ValueError if the URL must not be fetched. Note this is a best-effort
    guard (a hostile DNS name could still rebind between this check and the
    request); it is aimed at accidental/basic SSRF, not a fully hardened proxy.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Blocked URL scheme: {parsed.scheme or '(none)'}")
    host = parsed.hostname
    if not host:
        raise ValueError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve host '{host}': {exc}")
    for info in infos:
        raw_addr = info[4][0].split("%")[0]  # strip any IPv6 zone id
        try:
            ip = ipaddress.ip_address(raw_addr)
        except ValueError:
            continue
        if any(ip in net for net in _BLOCKED_NETWORKS):
            raise ValueError(f"Blocked destination address {ip} (link-local/metadata)")
        # Loopback is always refused: it can only mean the app's own container,
        # which is never a legitimate notification target and makes the
        # "test channel" endpoint a probe of services bound inside it.
        if ip.is_loopback or ip.is_unspecified:
            raise ValueError(f"Blocked destination address {ip} (loopback)")
        if _BLOCK_PRIVATE and (ip.is_private or ip.is_reserved or ip.is_multicast):
            raise ValueError(
                f"Refusing to send to private address {ip} for host '{host}' "
                "(BLOCK_PRIVATE_NOTIFICATION_URLS is set)."
            )


SMTP_TIMEOUT_SECONDS = 30

# Email channel config keys. The first name in each tuple is the canonical key
# (what the UI saves); the rest are older names still read so channels saved
# before the keys were unified keep working without a data migration:
#   from_email / to_emails        -- saved by earlier versions of the web UI
#   from_addr / to_addr / smtp_user -- documented in earlier API.md revisions
_EMAIL_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "from_address": ("from_address", "from_email", "from_addr"),
    "to_addresses": ("to_addresses", "to_emails", "to_addr"),
    "smtp_username": ("smtp_username", "smtp_user"),
}


def _first_set(config: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first value among *keys* that is present and non-empty."""
    for key in keys:
        value = config.get(key)
        if value not in (None, "", []):
            return value
    return None


def parse_address_list(value: Any) -> list[str]:
    """Normalise recipients given as a list or a comma/semicolon separated string."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        for part in item.replace(";", ",").split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def email_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Resolve an email channel config to canonical settings.

    Reads the canonical keys first and falls back to the legacy names in
    _EMAIL_KEY_ALIASES, so configs saved in any earlier shape still send.
    """
    host = (config.get("smtp_host") or "").strip()
    port = config.get("smtp_port") or 587
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid SMTP port: {port!r}")
    use_tls = config.get("use_tls", True)
    if isinstance(use_tls, str):
        use_tls = use_tls.strip().lower() not in ("false", "0", "no", "off", "")
    return {
        "smtp_host": host,
        "smtp_port": port,
        "smtp_username": _first_set(config, _EMAIL_KEY_ALIASES["smtp_username"]) or "",
        "smtp_password": config.get("smtp_password") or "",
        "from_address": _first_set(config, _EMAIL_KEY_ALIASES["from_address"]) or f"dvbm@{host or 'localhost'}",
        "to_addresses": parse_address_list(_first_set(config, _EMAIL_KEY_ALIASES["to_addresses"])),
        "use_tls": bool(use_tls),
    }


# HTTP methods a generic webhook channel may use.
WEBHOOK_METHODS: tuple[str, ...] = ("POST", "PUT", "PATCH", "GET")


def webhook_method(config: dict[str, Any]) -> str:
    """Return the configured webhook method (default POST), validated against WEBHOOK_METHODS."""
    raw = config.get("method") or "POST"
    method = raw.strip().upper() if isinstance(raw, str) else ""
    if method not in WEBHOOK_METHODS:
        raise ValueError(
            f"Unsupported webhook method {raw!r}; use one of {', '.join(WEBHOOK_METHODS)}"
        )
    return method


def webhook_headers(config: dict[str, Any]) -> dict[str, str]:
    """Return the webhook's extra headers as a dict (stored as an object or a JSON string)."""
    headers = config.get("headers")
    if headers in (None, ""):
        return {}
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Webhook headers are not valid JSON: {exc}")
    if not isinstance(headers, dict):
        raise ValueError("Webhook headers must be a JSON object")
    return {str(k): str(v) for k, v in headers.items()}


def validate_channel_config(channel_type: str, config: dict[str, Any]) -> None:
    """Reject channel settings that could never send. Raises ValueError."""
    if channel_type == "webhook":
        webhook_method(config)
        webhook_headers(config)
    elif channel_type == "email":
        email_settings(config)


class NotificationService:
    """Dispatches notifications to configured channels."""

    def notify_event(self, event: str, job_name: str, message: str) -> None:
        """Send notifications to all channels subscribed to this event type.

        event: "success" | "failure" | "warning"
        """
        from app.database import SessionLocal
        from app.models import NotificationChannel

        db = SessionLocal()
        try:
            channels = (
                db.query(NotificationChannel)
                .filter(NotificationChannel.enabled == True)
                .all()
            )
            for ch in channels:
                events = json.loads(ch.events_json or "[]")
                if event not in events:
                    continue

                config = json.loads(ch.config_json or "{}")
                try:
                    self._send(ch.type, config, job_name, event, message)
                    ch.last_triggered_at = datetime.now(timezone.utc)
                except Exception as exc:
                    logger.error("Failed to send %s notification '%s': %s", ch.type, ch.name, exc)

            db.commit()
        except Exception as exc:
            logger.exception("Notification dispatch failed: %s", exc)
        finally:
            db.close()

    def send_test(self, channel_type: str, config: dict[str, Any]) -> tuple[bool, str]:
        """Send a test notification. Returns (success, message)."""
        from app.config import settings
        try:
            self._send(channel_type, config, "Test Job", "info", f"This is a test notification from {settings.APP_NAME}")
            return True, "Test notification sent successfully"
        except Exception as exc:
            return False, str(exc)

    # ------------------------------------------------------------------
    # Dispatchers
    # ------------------------------------------------------------------

    def _send(
        self, channel_type: str, config: dict[str, Any],
        job_name: str, event: str, message: str,
    ) -> None:
        if channel_type == "email":
            self._send_email(config, job_name, event, message)
        elif channel_type == "slack":
            self._send_slack(config, job_name, event, message)
        elif channel_type == "discord":
            self._send_discord(config, job_name, event, message)
        elif channel_type == "gotify":
            self._send_gotify(config, job_name, event, message)
        elif channel_type == "ntfy":
            self._send_ntfy(config, job_name, event, message)
        elif channel_type == "webhook":
            self._send_webhook(config, job_name, event, message)
        else:
            logger.warning("Unknown notification type: %s", channel_type)

    # ------------------------------------------------------------------
    # Email
    # ------------------------------------------------------------------

    @staticmethod
    def _send_email(config: dict, job_name: str, event: str, message: str) -> None:
        from app.config import settings
        settings_ = email_settings(config)
        host = settings_["smtp_host"]
        port = settings_["smtp_port"]
        username = settings_["smtp_username"]
        password = settings_["smtp_password"]
        from_addr = settings_["from_address"]
        to_addrs = settings_["to_addresses"]
        use_tls = settings_["use_tls"]

        if not host:
            raise ValueError("SMTP host not configured")
        if not to_addrs:
            raise ValueError("No recipient addresses configured")

        subject = f"[{settings.APP_NAME}] {event.upper()}: {job_name}"
        body = f"Job: {job_name}\nEvent: {event}\n\n{message}"

        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = from_addr
        msg["To"] = ", ".join(to_addrs)

        with smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS) as server:
            if use_tls:
                server.starttls()
            if username:
                server.login(username, password)
            server.send_message(msg)

        logger.info("Email sent to %s", ", ".join(to_addrs))

    # ------------------------------------------------------------------
    # Slack
    # ------------------------------------------------------------------

    @staticmethod
    def _send_slack(config: dict, job_name: str, event: str, message: str) -> None:
        from app.config import settings
        webhook_url = config.get("webhook_url", "")
        if not webhook_url:
            raise ValueError("Slack webhook URL not configured")
        _validate_outbound_url(webhook_url)

        emoji = {"success": ":white_check_mark:", "failure": ":x:", "warning": ":warning:"}.get(event, ":information_source:")

        payload = {
            "text": f"{emoji} *{settings.APP_NAME} \u2013 {event.upper()}*\n*Job:* {job_name}\n{message}",
        }

        channel = config.get("channel")
        if channel:
            payload["channel"] = channel

        resp = httpx.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
        logger.info("Slack notification sent")

    # ------------------------------------------------------------------
    # Discord
    # ------------------------------------------------------------------

    @staticmethod
    def _send_discord(config: dict, job_name: str, event: str, message: str) -> None:
        from app.config import settings
        webhook_url = config.get("webhook_url", "").strip()
        if not webhook_url:
            raise ValueError("Discord webhook URL not configured")
        _validate_outbound_url(webhook_url)

        color_map = {"success": 0x22C55E, "failure": 0xEF4444, "warning": 0xF59E0B}
        color = color_map.get(event, 0x3B82F6)

        # Discord timestamps must be ISO 8601 with explicit UTC offset.
        # Truncate microseconds — Discord rejects timestamps with sub-second precision.
        ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        # Truncate fields to Discord's documented limits to avoid 400 errors:
        #   embed title: 256 chars, description: 4096 chars, field value: 1024 chars
        #   username: 80 chars
        payload = {
            "embeds": [
                {
                    "title": f"{settings.APP_NAME} \u2013 {event.upper()}"[:256],
                    "description": message[:4096],
                    "color": color,
                    "fields": [
                        {"name": "Job", "value": job_name[:1024], "inline": True},
                        {"name": "Event", "value": event[:1024], "inline": True},
                    ],
                    "timestamp": ts,
                }
            ],
            "username": config.get("username", settings.APP_NAME)[:80],
        }

        avatar_url = config.get("avatar_url", "").strip()
        if avatar_url:
            payload["avatar_url"] = avatar_url

        resp = httpx.post(webhook_url, json=payload, timeout=10)

        # Discord returns 204 No Content on success; any non-2xx is a failure.
        if not resp.is_success:
            # Surface the response body so the real reason is visible in logs.
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            raise ValueError(f"Discord webhook returned {resp.status_code}: {detail}")

        logger.info("Discord notification sent")

    # ------------------------------------------------------------------
    # Webhook
    # ------------------------------------------------------------------

    @staticmethod
    def _send_webhook(config: dict, job_name: str, event: str, message: str) -> None:
        url = config.get("url", "")
        if not url:
            raise ValueError("Webhook URL not configured")
        method = webhook_method(config)
        headers = webhook_headers(config)
        _validate_outbound_url(url)

        payload = {
            "source": "dvbm",
            "event": event,
            "job_name": job_name,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if method == "GET":
            # A GET carries no body; send the same fields as query parameters.
            resp = httpx.request(method, url, params=payload, headers=headers, timeout=10)
        else:
            resp = httpx.request(method, url, json=payload, headers=headers, timeout=10)
        if resp.status_code >= 400:
            # Not raise_for_status(): its message includes the full URL.
            raise ValueError(f"Webhook returned HTTP {resp.status_code}")
        # The URL may embed a token, so log only its host.
        logger.info("Webhook notification sent (%s %s)", method, urlparse(url).hostname)

    # ------------------------------------------------------------------
    # Gotify
    # ------------------------------------------------------------------

    @staticmethod
    def _send_gotify(config: dict, job_name: str, event: str, message: str) -> None:
        from app.config import settings
        server_url = config.get("server_url", "").rstrip("/")
        app_token = config.get("app_token", "")
        if not server_url or not app_token:
            raise ValueError("Gotify server URL and application token are required")
        _validate_outbound_url(server_url)

        priority_map = {"failure": 8, "warning": 5, "success": 2, "info": 1}
        priority = config.get("priority", priority_map.get(event, 4))

        payload = {
            "title": f"{settings.APP_NAME} \u2013 {event.upper()}: {job_name}",
            "message": message,
            "priority": int(priority),
            "extras": {
                "client::display": {"contentType": "text/plain"},
            },
        }

        resp = httpx.post(
            f"{server_url}/message",
            params={"token": app_token},
            json=payload,
            timeout=10,
        )
        resp.raise_for_status()
        logger.info("Gotify notification sent to %s", server_url)

    # ------------------------------------------------------------------
    # ntfy
    # ------------------------------------------------------------------

    @staticmethod
    def _send_ntfy(config: dict, job_name: str, event: str, message: str) -> None:
        from app.config import settings
        server_url = config.get("server_url", "https://ntfy.sh").rstrip("/")
        topic = config.get("topic", "")
        if not topic:
            raise ValueError("ntfy topic is required")
        _validate_outbound_url(server_url)

        # Map events to ntfy priority names (1-5) and tags
        priority_map = {"failure": "5", "warning": "4", "success": "3", "info": "3"}
        tag_map = {"failure": "rotating_light,x", "warning": "warning", "success": "white_check_mark", "info": "information_source"}

        headers: dict[str, str] = {
            "Title": f"{settings.APP_NAME} \u2013 {event.upper()}: {job_name}",
            "Priority": config.get("priority", priority_map.get(event, "3")),
            "Tags": tag_map.get(event, "information_source"),
        }

        # Optional authentication
        access_token = config.get("access_token", "")
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

        resp = httpx.post(
            f"{server_url}/{topic}",
            content=message.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
        resp.raise_for_status()
        logger.info("ntfy notification sent to %s/%s", server_url, topic)


notification_service = NotificationService()
