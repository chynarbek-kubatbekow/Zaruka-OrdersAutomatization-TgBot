import hmac
import json
import logging
from uuid import uuid4
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session
from orders_sender.config import settings
from orders_sender.db import engine
from orders_sender.outbox import drain
from orders_sender.schemas import Update
from orders_sender.services import BotService
from orders_sender.telegram import TelegramClient

logger = logging.getLogger("orders_sender")
# Telegram's Bot API puts the credential in the URL. Never let HTTP client
# informational request logging expose it when a hosting SDK changes log level.
for transport_logger in ("httpx", "httpcore", "httpx2", "httpcore2"):
    logging.getLogger(transport_logger).setLevel(logging.WARNING)


def create_app(config=None, database=None, telegram=None):
    app = FastAPI(title="OrdersSender Bot Backend", docs_url=None, redoc_url=None, openapi_url=None)

    def dependencies():
        cfg = config or settings()
        return cfg, database if database is not None else engine(), telegram or TelegramClient(cfg.bot_token)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        correlation_id = uuid4().hex
        logger.error("request_failed id=%s type=%s", correlation_id, type(exc).__name__)
        return JSONResponse({"error": "temporarily_unavailable", "request_id": correlation_id}, status_code=503)

    @app.get("/api/health")
    def health():
        return {"status": "alive"}

    @app.get("/api/ready")
    def ready():
        _, db_engine, _ = dependencies()
        with db_engine.connect() as connection:
            connection.execute(text("SELECT update_id FROM inbox LIMIT 1"))
            connection.execute(text("SELECT expires_at, depends_on FROM outbox LIMIT 1"))
            connection.execute(text("SELECT id FROM lead_jobs LIMIT 1"))
            connection.execute(text("SELECT record_id, reply_available FROM lead_candidates LIMIT 1"))
            connection.execute(text("SELECT id FROM lead_records LIMIT 1"))
        return {"status": "ready"}

    @app.post("/api/telegram/webhook")
    async def webhook(request: Request):
        cfg, db_engine, client = dependencies()
        supplied = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(supplied.encode(), cfg.webhook_secret.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 65536:
                return JSONResponse({"error": "payload_too_large"}, status_code=413)
        try:
            decoded = json.loads(raw)
            update = Update.model_validate(decoded)
        except (ValueError, ValidationError, RecursionError):
            return JSONResponse({"error": "invalid_update"}, status_code=400)
        # Synchronous SQL/HTTP work runs off the ASGI event loop.
        from starlette.concurrency import run_in_threadpool

        def process():
            from leads.telegram import receive
            if receive(db_engine, decoded):
                return {"ok": True}
            with Session(db_engine) as db, db.begin():
                result = BotService(db, cfg, update.update_id).handle(update)
            if isinstance(result, dict):
                return result
            # State + outgoing commands committed before acknowledging Telegram.
            # Delivery failure cannot roll back a payment or booking.
            try:
                drain(db_engine, client)
            except Exception as exc:
                logger.error("outbox_deferred type=%s", type(exc).__name__)
            return {"ok": True}
        return await run_in_threadpool(process)

    @app.get("/api/jobs/outbox")
    def outbox(request: Request):
        cfg, db_engine, client = dependencies()
        supplied = request.headers.get("authorization", "")
        # Vercel cron sends CRON_SECRET. Set it equal to JOBS_SECRET.
        if not hmac.compare_digest(supplied.encode(), f"Bearer {cfg.jobs_secret}".encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return {"delivered": drain(db_engine, client, limit=30, budget=45)}

    from leads.routes import router
    app.include_router(router(dependencies))
    return app
