import hmac

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from leads.config import load
from leads.pipeline import schedule, status, work
from orders_sender.outbox import drain


def router(dependencies):
    routes = APIRouter()

    def authorize(request):
        cfg, engine, client = dependencies()
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied.encode(), f"Bearer {cfg.jobs_secret}".encode()):
            return None
        return engine, client

    @routes.get("/api/jobs/leads")
    def discover(request: Request):
        deps = authorize(request)
        if deps is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        config, criteria = load()
        return schedule(deps[0], config, criteria)

    @routes.get("/api/jobs/leads/work")
    @routes.post("/api/jobs/leads/work")
    async def process(request: Request):
        deps = authorize(request)
        if deps is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        config, _ = load()
        from starlette.concurrency import run_in_threadpool
        def execute():
            result = work(deps[0], config, budget=30)
            if config.enabled:
                result["delivered"] = drain(deps[0], deps[1], limit=8, budget=6)
            return result
        result = await run_in_threadpool(execute)
        if config.enabled:
            from leads.cloud_schedule import enqueue_worker, pending
            from leads.models import SchedulerState
            from orders_sender.models import now
            from sqlalchemy.orm import Session
            with Session(deps[0]) as db, db.begin():
                state = db.get(SchedulerState, 1)
                if state:
                    state.last_worker = now()
            if await run_in_threadpool(pending, deps[0]):
                await enqueue_worker(delay=30)
        return result

    @routes.get("/api/jobs/leads/tick")
    @routes.post("/api/jobs/leads/tick")
    async def tick(request: Request, at: int | None = None):
        deps = authorize(request)
        if deps is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        config, criteria = load()
        if not config.enabled:
            return {"enabled": False}
        from leads.cloud_schedule import ensure_timers, enqueue_worker
        from starlette.concurrency import run_in_threadpool
        timer = await ensure_timers(deps[0])
        from datetime import datetime, timezone
        from orders_sender.models import now
        current=now()
        if at is not None and (at%3600 or at>current.timestamp()+5 or current.timestamp()-at>=3600):
            return {'enabled':True,'scheduled':0,'skipped':'obsolete_tick','schedule':timer}
        # Old consumers may omit `at`. They must not create :30 runs.
        if at is None and current.minute!=0:
            await enqueue_worker()
            return {'enabled':True,'scheduled':0,'skipped':'waiting_for_hour','schedule':timer}
        target=datetime.fromtimestamp(at,timezone.utc) if at is not None else current.replace(minute=0,second=0,microsecond=0)
        result = await run_in_threadpool(schedule, deps[0], config, criteria, target)
        await enqueue_worker()
        return {**result, "schedule": timer}

    @routes.get("/api/jobs/leads/status")
    def metrics(request: Request):
        deps = authorize(request)
        if deps is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return status(deps[0])

    @routes.post("/api/jobs/leads/rescan")
    async def rescan(request: Request):
        deps = authorize(request)
        if deps is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        config, criteria = load()
        if not config.enabled:
            return {"enabled": False}
        from starlette.concurrency import run_in_threadpool
        from leads.cloud_schedule import ensure_timers, enqueue_worker
        timer = await ensure_timers(deps[0])
        result = await run_in_threadpool(schedule, deps[0], config, criteria, manual=True)
        await enqueue_worker()
        return {**result, "schedule": timer}

    return routes
