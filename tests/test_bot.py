import unittest
from datetime import timedelta
from sqlalchemy import create_engine, select, func, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from orders_sender.api import create_app
from orders_sender.config import Settings
from orders_sender.models import Base, Booking, Inbox, Outbox, Payment, PaymentIssue, User, Audit, now
from orders_sender.outbox import drain
from orders_sender.schemas import Update
from orders_sender.services import BotService
from orders_sender.telegram import TelegramError


CONFIG = Settings("unused", "test-token", "s" * 32, "j" * 32, frozenset({99}))


class FakeTelegram:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def call(self, method, payload):
        if self.fail:
            raise TelegramError(retryable=True, retry_after=1)
        self.calls.append((method, payload))
        return True


class BotTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        event.listen(self.engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        Base.metadata.create_all(self.engine)
        self.sequence = 0
        self.telegram = FakeTelegram()
        self.client = TestClient(create_app(CONFIG, self.engine, self.telegram), raise_server_exceptions=False)

    def tearDown(self):
        self.client.close()
        self.engine.dispose()

    def message(self, text=None, actor=1, **kwargs):
        self.sequence += 1
        return {"update_id": self.sequence, "message": {"from": {"id": actor}, "chat": {"id": actor, "type": "private"}, **({"text": text} if text else {}), **kwargs}}

    def process(self, update):
        with Session(self.engine) as db, db.begin():
            # Separate human actions in tests without sleeps.
            for user in db.scalars(select(User)):
                user.last_action_at = now() - timedelta(seconds=2)
            return BotService(db, CONFIG, update["update_id"]).handle(Update.model_validate(update))

    def booking(self, status="awaiting_payment"):
        with Session(self.engine) as db, db.begin():
            db.add(User(id=1, verified=True))
            db.flush()
            db.add(Booking(id="b" * 32, user_id=1, details="Example request", status=status, amount=100, title="Test"))
        return "b" * 32

    def status(self):
        with Session(self.engine) as db:
            return db.get(Booking, "b" * 32).status

    def payment(self, amount=100, actor=1, charge="charge-1", currency="XTR"):
        return self.message(actor=actor, successful_payment={"currency": currency, "total_amount": amount,
                            "invoice_payload": "b" * 32, "telegram_payment_charge_id": charge})

    def checkout(self, actor=1, amount=100, currency="XTR"):
        self.sequence += 1
        return {"update_id": self.sequence, "pre_checkout_query": {"id": "q1", "from": {"id": actor},
                "currency": currency, "total_amount": amount, "invoice_payload": "b" * 32}}

    def test_health_needs_no_secrets(self):
        with TestClient(create_app()) as client:
            self.assertEqual(client.get("/api/health").json(), {"status": "alive"})

    def test_webhook_rejects_missing_secret(self):
        self.assertEqual(self.client.post("/api/telegram/webhook", json=self.message("/start")).status_code, 401)

    def test_body_limit_and_validation(self):
        headers = {"x-telegram-bot-api-secret-token": CONFIG.webhook_secret}
        self.assertEqual(self.client.post("/api/telegram/webhook", content="x" * 65537, headers=headers).status_code, 413)
        self.assertEqual(self.client.post("/api/telegram/webhook", content='{"update_id":"1"}', headers=headers).status_code, 400)

    def test_webhook_persists_before_delivery(self):
        self.telegram.fail = True
        response = self.client.post("/api/telegram/webhook", json=self.message("/start"), headers={"x-telegram-bot-api-secret-token": CONFIG.webhook_secret})
        self.assertEqual(response.status_code, 200)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Inbox)), 1)
            self.assertEqual(db.scalar(select(Outbox)).status, "pending")

    def test_update_deduplication(self):
        update = self.message("/start")
        self.process(update)
        self.assertFalse(self.process(update))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)

    def test_transaction_failure_can_be_retried(self):
        update = self.message("/start")
        with self.assertRaises(RuntimeError):
            with Session(self.engine) as db, db.begin():
                BotService(db, CONFIG, update["update_id"]).handle(Update.model_validate(update))
                raise RuntimeError("simulated failure before commit")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Inbox)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)
        self.assertTrue(self.process(update))

    def test_contact_of_other_person_is_not_verification(self):
        self.process(self.message("/verify"))
        self.process(self.message(contact={"user_id": 2}))
        with Session(self.engine) as db:
            self.assertFalse(db.get(User, 1).verified)

    def test_verification_booking_and_admin_flow(self):
        self.process(self.message("/verify"))
        self.process(self.message(contact={"user_id": 1}))
        self.process(self.message("/book"))
        self.process(self.message("Хочу записаться на консультацию"))
        with Session(self.engine) as db:
            booking = db.scalar(select(Booking))
            booking_id = booking.id
            self.assertEqual(booking.status, "pending_review")
        self.process(self.message(f"/approve {booking_id}", actor=99))
        self.process(self.message(f"/pay {booking_id}"))
        with Session(self.engine) as db:
            self.assertEqual(db.get(Booking, booking_id).status, "awaiting_payment")
            self.assertEqual(db.scalar(select(Outbox).where(Outbox.method == "sendInvoice")).payload["prices"][0]["amount"], 100)

    def test_unverified_user_cannot_book(self):
        self.process(self.message("/book"))
        self.process(self.message("Some details"))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Booking)), 0)

    def test_non_admin_cannot_approve(self):
        key = self.booking("pending_review")
        self.process(self.message(f"/approve {key}", actor=2))
        self.assertEqual(self.status(), "pending_review")

    def test_cannot_confirm_before_payment(self):
        key = self.booking()
        self.process(self.message(f"/confirm {key}", actor=99))
        self.assertEqual(self.status(), "awaiting_payment")

    def test_cannot_pay_another_users_booking(self):
        key = self.booking()
        self.process(self.message(f"/pay {key}", actor=2))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendInvoice")), 0)

    def test_checkout_checks_owner_amount_and_currency(self):
        self.booking()
        for kwargs in ({"actor": 2}, {"amount": 101}, {"currency": "USD"}):
            self.assertFalse(self.process(self.checkout(**kwargs))["ok"])
        update = self.checkout()
        self.assertTrue(self.process(update)["ok"])
        self.assertTrue(self.process(update)["ok"])
        self.assertEqual(self.status(), "awaiting_payment")

    def test_checkout_http_direct_response(self):
        self.booking()
        response = self.client.post("/api/telegram/webhook", json=self.checkout(), headers={"x-telegram-bot-api-secret-token": CONFIG.webhook_secret})
        self.assertEqual(response.json()["method"], "answerPreCheckoutQuery")
        self.assertEqual(self.telegram.calls, [])

    def test_payment_duplicate_and_confirmation(self):
        key = self.booking()
        self.process(self.payment())
        self.process(self.payment())
        self.assertEqual(self.status(), "paid")
        self.process(self.message(f"/confirm {key}", actor=99))
        self.assertEqual(self.status(), "confirmed")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Payment)), 1)

    def test_payment_mismatch_requires_reconciliation(self):
        self.booking()
        for kwargs in ({"amount": 99}, {"actor": 2}, {"currency": "USD"}):
            self.process(self.payment(**kwargs))
        self.assertEqual(self.status(), "awaiting_payment")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Payment)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(Audit)), 3)

    def test_second_charge_never_overwrites_payment(self):
        self.booking()
        self.process(self.payment())
        self.process(self.payment(charge="another-charge"))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Payment)), 1)
            self.assertTrue(db.scalar(select(Audit).where(Audit.action == "payment_reconciliation_required")))
            self.assertEqual(db.scalar(select(PaymentIssue)).charge_id, "another-charge")

    def test_outbox_retry_and_redaction(self):
        self.process(self.message("/start"))
        drain(self.engine, FakeTelegram(fail=True))
        with Session(self.engine) as db, db.begin():
            item = db.scalar(select(Outbox))
            self.assertEqual(item.attempts, 1)
            self.assertEqual(item.status, "pending")
            item.available_at = now() - timedelta(seconds=2)
        self.assertEqual(drain(self.engine, self.telegram), 1)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Outbox)).payload, {})

    def test_jobs_requires_secret(self):
        self.assertEqual(self.client.get("/api/jobs/outbox").status_code, 401)


if __name__ == "__main__":
    unittest.main()
