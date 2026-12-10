"""Probe grounded discovery and available DB scheduler extensions; no messages."""
import json
from leads.config import SourceProfile
from leads.sources import grounded_links
from orders_sender.models import now
from orders_sender.db import engine
from sqlalchemy import text


def main():
    with engine().connect() as connection:
        extensions = connection.execute(text("SELECT name FROM pg_available_extensions WHERE name IN ('pg_cron','pg_net','http')")).scalars().all()
    print(json.dumps({"scheduler_extensions": extensions}), flush=True)
    try:
        links = grounded_links(SourceProfile(id="probe", kind="gemini_search", key_env="GEMINI_PLANNER_API_KEY",
            queries=["ищем швейное производство заказ платья пошив партии"]),
            "ищем швейное производство заказ платья пошив партии", now())
        print(json.dumps({"google_search_ok": True, "grounded_links": len(links)}))
    except Exception as error:
        print(json.dumps({"google_search_ok": False, "error": getattr(error, "code", type(error).__name__)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
