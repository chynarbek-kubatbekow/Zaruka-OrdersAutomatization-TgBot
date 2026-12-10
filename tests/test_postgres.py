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

    def test_concurrent_undated_pages_keep_one_card_with_null_publication_date(self):
        from leads.config import LeadConfig
        from leads.contracts import UndatedListing
        from leads.models import SearchRun, Candidate, Job
        from leads.pipeline import add_undated, runtime_lock
        from tests.test_leads import PROFILE, SOURCE
        config=LeadConfig(enabled=True,models=[PROFILE],sources=[SOURCE])
        with Session(self.engine) as db, db.begin():
            db.add(SearchRun(id='undated',slot=1,criteria='Ищем заказы на пошив',config=config.model_dump(),chat_id=-10012345))
        def collect(_):
            with Session(self.engine) as db, db.begin():
                runtime_lock(db)
                add_undated(db,db.get(SearchRun,'undated'),config,'orders',[
                    UndatedListing(url='https://example.com/unknown',title='Заказ',content='Ищем производство партии платьев')])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(collect,range(8)))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)),1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Job)),1)
            self.assertIsNone(db.scalar(select(Candidate)).published_at)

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

    def test_concurrent_lead_scheduling_ingestion_and_global_worker_limit(self):
        from unittest.mock import patch
        from leads.config import LeadConfig, ModelProfile, SourceProfile
        from leads.contracts import Listing
        from leads.models import Candidate, Job, SearchRun
        from leads.pipeline import claim, ingest
        from orders_sender.models import now
        config = LeadConfig(enabled=True, concurrency=2, generate_queries=False,
            models=[ModelProfile(id="ai", endpoint="https://api.openai.com/v1/chat/completions", model="test", key_env="TEST_AI")],
            sources=[SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=[f"query {n}" for n in range(10)])])
        item = Listing(url="https://example.com/42", title="Order", content="Need 500 shirts sewn. Contact @customer", published_at=now())
        with patch.dict(os.environ, {"LEADS_TELEGRAM_CHAT_ID": "-10012345"}):
            with ThreadPoolExecutor(max_workers=8) as pool:
                result = list(pool.map(lambda _: ingest(self.engine, config, "Requirements for sewing factory", "web", [item]), range(16)))
        self.assertEqual(sum(result), 1)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SearchRun)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Job)), 11)
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: claim(self.engine, 2), range(16)))
        self.assertEqual(len([item for item in claims if item is not None]), 2)

    def test_parallel_telegram_senders_preserve_multipart_dependency(self):
        from threading import Event
        from orders_sender.models import Outbox
        from orders_sender.outbox import drain
        entered, release = Event(), Event()
        class BlockingTelegram:
            def call(self, method, payload):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("test timeout")
        with Session(self.engine) as db, db.begin():
            db.add(Outbox(id="a" * 32, event_key="part:0", method="sendMessage", payload={"text": "first"}))
            db.add(Outbox(id="b" * 32, event_key="part:1", method="sendMessage", payload={"text": "second"}, depends_on="a" * 32))
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(drain, self.engine, BlockingTelegram(), 1)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(drain(self.engine, BlockingTelegram(), limit=1), 0)
            finally:
                release.set()
            self.assertEqual(first.result(), 1)
        from tests.test_bot import FakeTelegram
        client = FakeTelegram()
        self.assertEqual(drain(self.engine, client), 1)
        self.assertEqual(client.calls[0][1]["text"], "second")

    def test_search_migration_preserves_existing_booking_and_outgoing_message(self):
        from alembic import command
        from alembic.config import Config
        cfg = Config("alembic.ini")
        with self.engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.downgrade(cfg, "0001")
            connection.execute(text("INSERT INTO users (id, verified, state, created_at) VALUES (7, true, 'idle', CURRENT_TIMESTAMP)"))
            connection.execute(text("INSERT INTO bookings (id, user_id, details, status, amount, currency, title, created_at) VALUES ('legacy', 7, 'Test order', 'paid', 100, 'XTR', 'Test', CURRENT_TIMESTAMP)"))
            connection.execute(text("INSERT INTO outbox (id, event_key, method, payload, status, attempts, available_at, created_at) VALUES ('legacy', 'legacy', 'sendMessage', '{}', 'pending', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
            command.upgrade(cfg, "head")
            self.assertEqual(connection.scalar(text("SELECT status FROM bookings WHERE id = 'legacy'")), "paid")
            self.assertEqual(connection.scalar(text("SELECT status FROM outbox WHERE id = 'legacy'")), "pending")
            self.assertIsNone(connection.scalar(text("SELECT expires_at FROM outbox WHERE id = 'legacy'")))

    def test_concurrent_crossposts_queue_one_reviewed_card(self):
        from unittest.mock import patch
        from leads.config import LeadConfig
        from leads.contracts import Listing, Review
        from leads.models import Candidate, LeadRecord
        from leads.pipeline import ingest, work
        from orders_sender.models import Outbox, now
        from tests.test_leads import PROFILE, SOURCE, assessment
        config = LeadConfig(enabled=True, require_review=True, concurrency=3, models=[PROFILE], sources=[SOURCE])
        def collect(index):
            return ingest(self.engine, config, "Нужны коммерческие заказы на пошив", "source", [Listing(
                url=f"https://example.com/source-{index}/order-42", title="Order", published_at=now(),
                content="Бренд ищет производство для 500 футболок, лекала и материалы готовы, связь @customer")])
        with patch.dict(os.environ, {"LEADS_TELEGRAM_CHAT_ID": "-10012345"}):
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(sum(pool.map(collect, range(16))), 1)
        with patch("leads.ai.review", return_value=Review(approved=True, reason="Заказ соответствует исходнику")):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: work(self.engine, config, budget=30, search=lambda *_: ([], 0), assess=lambda *_: assessment()), range(4)))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(LeadRecord)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
