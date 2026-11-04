"""Real concurrent transactions in a disposable schema of TEST_DATABASE_URL."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from orders_sender.models import Booking, Inbox, Payment
from orders_sender.schemas import Update
from orders_sender.services import BotService
from tests.test_bot import CONFIG


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "TEST_DATABASE_URL not set: PostgreSQL concurrency not verified")
class PostgresTests(unittest.TestCase):
    def setUp(self):
        from alembic import command
        from alembic.config import Config
        self.schema = "test_" + uuid4().hex
        self.root = create_engine(os.environ["TEST_DATABASE_URL"])
        with self.root.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        self.engine = create_engine(os.environ["TEST_DATABASE_URL"], connect_args={"options": f"-c search_path={self.schema} -c statement_timeout=10000"})
        cfg = Config("alembic.ini")
        with self.engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "head")

    def tearDown(self):
        self.engine.dispose()
        with self.root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
        self.root.dispose()

    def process(self, raw):
        with Session(self.engine) as db, db.begin():
            BotService(db, CONFIG, raw["update_id"]).handle(Update.model_validate(raw))

    def test_concurrent_duplicate_updates(self):
        raw = {"update_id": 1, "message": {"from": {"id": 1}, "chat": {"id": 1, "type": "private"}, "text": "/start"}}
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.process, [raw] * 8))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Inbox)), 1)

    def test_concurrent_payment_replays(self):
        self.process({"update_id": 0, "message": {"from": {"id": 1}, "chat": {"id": 1, "type": "private"}, "text": "/start"}})
        with Session(self.engine) as db, db.begin():
            db.add(Booking(id="b" * 32, user_id=1, details="test", status="awaiting_payment", amount=100, title="test"))
        updates = [{"update_id": i, "message": {"from": {"id": 1}, "chat": {"id": 1, "type": "private"}, "successful_payment": {
            "currency": "XTR", "total_amount": 100, "invoice_payload": "b" * 32,
            "telegram_payment_charge_id": "same-charge"}}} for i in range(1, 9)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.process, updates))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Payment)), 1)
            self.assertEqual(db.get(Booking, "b" * 32).status, "paid")
