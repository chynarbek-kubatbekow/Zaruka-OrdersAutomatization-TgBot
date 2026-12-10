"""Read-only application readiness check against the configured database."""
import json
import os


def main():
    try:
        from fastapi.testclient import TestClient
        from app import app
        from orders_sender.db import engine
        from sqlalchemy import text
        with engine().connect() as connection:
            limits = {"statement_timeout": connection.scalar(text("SHOW statement_timeout")),
                      "lock_timeout": connection.scalar(text("SHOW lock_timeout"))}
        with TestClient(app, base_url=os.environ["PUBLIC_BASE_URL"]) as client:
            checks = {path: client.get(path).status_code for path in (
                "/api/health", "/api/ready", "/admin/login/", "/static/admin/css/base.css", "/api/v1/leads/")}
            protected_job = client.get("/api/jobs/leads").status_code
        ok = checks == {"/api/health": 200, "/api/ready": 200, "/admin/login/": 200,
                        "/static/admin/css/base.css": 200, "/api/v1/leads/": 403} and protected_job == 401
        print(json.dumps({"ok": ok, "routes": checks, "unauthorized_job": protected_job, "transaction_limits": limits}))
        raise SystemExit(0 if ok else 1)
    except SystemExit:
        raise
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
