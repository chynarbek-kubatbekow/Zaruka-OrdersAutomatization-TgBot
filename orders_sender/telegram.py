import httpx
import logging

# HTTP debug logs can expose Telegram's token-bearing request URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class TelegramError(Exception):
    def __init__(self, retryable=False, retry_after=60):
        self.retryable, self.retry_after = retryable, retry_after


class TelegramClient:
    def __init__(self, token):
        self.token = token

    def call(self, method, payload):
        # Never log exception URLs: they contain the bot token.
        try:
            with httpx.Client(timeout=httpx.Timeout(4, connect=2), follow_redirects=False) as client:
                response = client.post(f"https://api.telegram.org/bot{self.token}/{method}", json=payload)
                data = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError(retryable=True) from None
        if not response.is_success or not data.get("ok"):
            code = data.get("error_code", response.status_code)
            raise TelegramError(retryable=code == 429 or code >= 500,
                                retry_after=min(3600, max(1, int(data.get("parameters", {}).get("retry_after", 60)))))
        return data.get("result")
