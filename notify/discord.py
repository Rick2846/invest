"""Discord webhook notifier — failures are swallowed so the trading system is never blocked."""

import requests

_COLORS = {
    "info": 3447003,
    "success": 3066993,
    "warning": 16776960,
    "error": 15158332,
}
_MAX_MESSAGE_LEN = 3900


def notify(
    webhook_url: str,
    title: str,
    message: str,
    level: str = "info",
) -> None:
    """Send a Discord embed via webhook. No-ops when webhook_url is empty."""
    if not webhook_url:
        return

    if len(message) > _MAX_MESSAGE_LEN:
        message = message[:_MAX_MESSAGE_LEN] + "\n…（省略）"

    color = _COLORS.get(level, _COLORS["info"])
    payload = {
        "embeds": [
            {
                "title": title,
                "description": message,
                "color": color,
            }
        ]
    }

    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
    except Exception as exc:
        print(f"[discord.notify] 通知送信に失敗しました: {exc}")
