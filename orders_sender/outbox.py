from datetime import timedelta
from time import monotonic
from sqlalchemy import select
from sqlalchemy.orm import Session
from orders_sender.models import Outbox, now
from orders_sender.telegram import TelegramError


def drain(engine, client, limit=8, budget=6):
    """Durable at-least-once transport. A crash after delivery may duplicate a message."""
    started, delivered = monotonic(), 0
    for _ in range(limit):
        if monotonic() - started >= budget:
            break
        with Session(engine) as db, db.begin():
            item = db.scalar(select(Outbox).where(Outbox.status.in_(["pending", "sending"]),
                              Outbox.available_at <= now()).order_by(Outbox.created_at, Outbox.event_key).with_for_update(skip_locked=True).limit(1))
            if not item:
                break
            item.status = "sending"
            item.attempts += 1
            item.available_at = now() + timedelta(seconds=90)
            item_id, method, payload = item.id, item.method, item.payload
        try:
            client.call(method, payload)
        except TelegramError as error:
            with Session(engine) as db, db.begin():
                item = db.get(Outbox, item_id)
                item.status = "pending" if error.retryable and item.attempts < 5 else "failed"
                item.available_at = now() + timedelta(seconds=error.retry_after)
        else:
            with Session(engine) as db, db.begin():
                item = db.get(Outbox, item_id)
                item.status = "sent"
                # Remove personal message bodies after delivery.
                item.payload = {}
            delivered += 1
    return delivered
