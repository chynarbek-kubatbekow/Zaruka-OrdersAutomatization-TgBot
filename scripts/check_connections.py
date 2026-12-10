"""Read-only credential check; --probe makes one tiny model request per role."""
import argparse
import json
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict

from leads.ai import generate
from leads.config import load
from leads.network import ExternalError, request_json
from orders_sender.telegram import TelegramClient, TelegramError


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: Literal[True]


def check(probe=False, role=None):
    config, _ = load()
    results = []
    for profile in config.models:
        if role and profile.role != role:
            continue
        item = {"profile": profile.id, "role": profile.role, "ok": False}
        key = os.getenv(profile.key_env, "")
        if not key:
            item["error"] = "key_missing"
        else:
            try:
                if profile.protocol != "gemini":
                    raise ExternalError("probe_protocol_not_supported", False)
                model = os.getenv(profile.model_env, "") if profile.model_env else ""
                model = model or profile.model
                # A model listing proves key validity, not generation quota.
                response = request_json("https://generativelanguage.googleapis.com/v1beta/models/" + model,
                                        headers={"x-goog-api-key": key}, max_bytes=100000)
                item["model_available"] = "generateContent" in response.get("supportedGenerationMethods", [])
                if probe:
                    result = generate(profile.model_copy(update={"max_output_tokens": 2048}),
                        'This is a connection test. Return exactly the requested JSON schema.',
                        'Return JSON {"ok":true}. No other content.', Probe)
                    item["generation_ok"] = result.ok
                item["ok"] = item["model_available"]
            except ExternalError as error:
                item["error"] = error.code
        results.append(item)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    bot = {"ok": False}
    if token:
        client = TelegramClient(token)
        try:
            identity = client.call("getMe", {})
            webhook = client.call("getWebhookInfo", {})
            bot = {"ok": True, "username": identity.get("username"), "can_join_groups": identity.get("can_join_groups"),
                   "webhook_registered": bool(webhook.get("url")), "pending_updates": webhook.get("pending_update_count", 0)}
        except TelegramError:
            bot["error"] = "telegram_check_failed"
    else:
        bot["error"] = "token_missing"
    return {"models": results, "telegram": bot, "probe_requested": probe}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--role", choices=["plan", "assess", "review"])
    args = parser.parse_args()
    try:
        result = check(args.probe, args.role)
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0 if all(item["ok"] for item in result["models"]) and result["telegram"]["ok"] else 1)
    except SystemExit:
        raise
    except Exception as error:
        raise SystemExit("Connection check failed: " + type(error).__name__ + "; details omitted") from None


if __name__ == "__main__":
    main()
