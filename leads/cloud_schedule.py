"""Durable hourly queue messages on :00 (Bishkek UTC+06)."""
import math
from datetime import datetime, timezone
from sqlalchemy import select, exists, or_
from sqlalchemy.orm import Session, aliased
from leads.models import SchedulerState, Job
from orders_sender.models import Outbox, now


def next_boundaries(current):
    first = (int(current.timestamp()) // 3600 + 1) * 3600
    return [datetime.fromtimestamp(first + delta, timezone.utc) for delta in (0, 3600)]


async def send_once(topic, payload, key, delay):
    from vercel.queue import DuplicateIdempotencyKeyError, QueueClient
    try:
        await QueueClient(region="iad1").send(topic, payload, idempotency_key=key, delay=delay, retention=10800)
    except DuplicateIdempotencyKeyError:
        pass


async def ensure_timers(engine):
    current = now()
    boundaries = next_boundaries(current)
    for target in boundaries:
        stamp = int(target.timestamp())
        await send_once("zaruka-ticks", {"at": stamp}, f"tick-{stamp}", max(0, math.ceil((target - current).total_seconds())))
    with Session(engine) as db, db.begin():
        from leads.pipeline import runtime_lock
        runtime_lock(db)
        state = db.get(SchedulerState, 1)
        if state is None:
            state = SchedulerState(id=1, next_due=boundaries[0], queued_until=boundaries[-1])
            db.add(state)
        state.next_due, state.queued_until, state.last_tick = *boundaries, current
    return {"next_due": boundaries[0].isoformat(), "queued_until": boundaries[-1].isoformat(), "backend": "vercel-queues"}


async def enqueue_worker(delay=0):
    stamp = math.ceil((now().timestamp() + delay) / 30) * 30
    await send_once("zaruka-workers", {"at": stamp}, f"work-{stamp}", delay)


def pending(engine):
    with Session(engine) as db:
        if db.scalar(select(Job.id).where(Job.status.in_(["pending", "running"])).limit(1)):
            return True
        predecessor = aliased(Outbox)
        ready = or_(Outbox.depends_on.is_(None), exists(select(predecessor.id).where(
            predecessor.id == Outbox.depends_on, predecessor.status == "sent")))
        return bool(db.scalar(select(Outbox.id).where(Outbox.status.in_(["pending", "sending"]),
            ready, Outbox.expires_at > now()).limit(1)))
