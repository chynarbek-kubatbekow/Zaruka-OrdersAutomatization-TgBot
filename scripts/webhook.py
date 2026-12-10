"""Explicit operator command. No token/URL diagnostics are printed."""
import argparse
import os
from urllib.parse import urlparse
from orders_sender.config import settings
from orders_sender.telegram import TelegramClient, TelegramError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["set", "status"])
    args = parser.parse_args()
    cfg = settings()
    client = TelegramClient(cfg.bot_token)
    try:
        if args.command == "set":
            base = os.environ["PUBLIC_BASE_URL"].rstrip("/")
            parsed = urlparse(base)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
                raise ValueError("PUBLIC_BASE_URL must be a bare HTTPS origin")
            client.call("setWebhook", {"url": f"{base}/api/telegram/webhook", "secret_token": cfg.webhook_secret,
                                      "allowed_updates": ["message", "channel_post", "pre_checkout_query"], "max_connections": 10,
                                      "drop_pending_updates": False})
            print("Webhook registered; pending updates preserved.")
        else:
            result = client.call("getWebhookInfo", {})
            print({"registered": bool(result.get("url")), "pending_updates": result.get("pending_update_count", 0),
                   "delivery_error_present": bool(result.get("last_error_date"))})
    except TelegramError:
        raise SystemExit("Telegram request failed; credentials and URLs omitted.") from None


if __name__ == "__main__":
    main()
