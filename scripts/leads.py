"""Operator CLI. No credentials or source content in output."""
import argparse
import json
import os

from leads.config import destination, load


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["check", "schedule", "work", "status"])
    args = parser.parse_args()
    try:
        config, criteria = load()
        if args.command == "check":
            profiles = {p.key_env for p in config.models} | {p.key_env for p in config.sources if p.key_env}
            chat_ready = False
            try:
                destination(config)
                chat_ready = True
            except ValueError:
                pass
            print(json.dumps({"enabled": config.enabled, "models": len(config.models), "sources": len(config.sources),
                "telegram_sources": len(config.telegram_source_chat_ids), "requirements_characters": len(criteria),
                "roles": sorted({profile.role for profile in config.models}), "review_required": config.require_review,
                "group_configured": chat_ready, "key_presence": {name: bool(os.getenv(name)) for name in sorted(profiles)}}, ensure_ascii=False))
            return
        from orders_sender.db import engine
        from leads.pipeline import schedule, status, work
        if args.command == "schedule":
            result = schedule(engine(), config, criteria)
        elif args.command == "work":
            result = work(engine(), config)
        else:
            result = status(engine())
        print(json.dumps(result, ensure_ascii=False))
    except Exception as error:
        # Exception strings can contain credentials or user data.
        raise SystemExit("Search command failed: " + type(error).__name__ + "; details omitted.") from None


if __name__ == "__main__":
    main()
