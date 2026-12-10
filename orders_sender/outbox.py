from datetime import timedelta
from time import monotonic
from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session, aliased
from orders_sender.models import Outbox, now
from orders_sender.telegram import TelegramError


def drain(engine, client, limit=8, budget=6):
    """Durable at-least-once transport. A crash after delivery may duplicate a message."""
    started, delivered = monotonic(), 0
    for _ in range(limit):
        if monotonic() - started >= budget:
            break
        with Session(engine) as db, db.begin():
            # Never deliver a fresh lead after its publication window has closed.
            db.execute(update(Outbox).where(Outbox.status.in_(["pending", "sending"]),
                       Outbox.expires_at <= now()).values(status="expired", payload={}))
            # A crashed lead sender might have sent the message already. Keep
            # uncertain deliveries for an operator instead of duplicating cards.
            db.execute(update(Outbox).where(Outbox.status == "sending", Outbox.expires_at.is_not(None),
                Outbox.available_at <= now()).values(status="uncertain"))
            predecessor = aliased(Outbox)
            dependency_ready = or_(Outbox.depends_on.is_(None), exists(select(predecessor.id).where(
                predecessor.id == Outbox.depends_on, predecessor.status == "sent")))
            item = db.scalar(select(Outbox).where(Outbox.status.in_(["pending", "sending"]), dependency_ready,
                              Outbox.available_at <= now()).order_by(Outbox.created_at, Outbox.event_key).with_for_update(skip_locked=True).limit(1))
            if not item:
                break
            item.status = "sending"
            item.attempts += 1
            item.available_at = now() + timedelta(seconds=90)
            item_id, method, payload = item.id, item.method, item.payload
            is_lead = item.expires_at is not None
        try:
            client.call(method, payload)
        except TelegramError as error:
            with Session(engine) as db, db.begin():
                item = db.get(Outbox, item_id)
                item.status = "uncertain" if is_lead and error.ambiguous else ("pending" if error.retryable and item.attempts < 5 else "failed")
                item.available_at = now() + timedelta(seconds=error.retry_after)
        else:
            with Session(engine) as db, db.begin():
                item = db.get(Outbox, item_id)
                item.status = "sent"
                # Remove personal message bodies after delivery.
                item.payload = {}
            delivered += 1
    return delivered
