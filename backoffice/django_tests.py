"""Run explicitly with manage.py test backoffice.django_tests."""
import sqlite3
from uuid import uuid4
from alembic import command
from alembic.config import Config
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import RequestFactory, TransactionTestCase
from rest_framework.test import APIClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from orders_sender.models import Base, Booking as BotBooking, Outbox as BotOutbox, User as TelegramUser
from .models import Booking, Outbox


class BackofficeTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Apply the actual Alembic schema to the same disposable SQLite DB as
        # Django auth migrations. This checks both ORMs against one schema.
        connection.ensure_connection()
        cls.engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(
            connection.settings_dict["NAME"], uri=True, check_same_thread=False))
        config = Config("alembic.ini")
        with cls.engine.begin() as sql_connection:
            config.attributes["connection"] = sql_connection
            command.upgrade(config, "head")

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        super().tearDownClass()

    def setUp(self):
        self.client = APIClient()
        self.staff = get_user_model().objects.create_user("operator", password="test-password", is_staff=True)
        self.regular = get_user_model().objects.create_user("regular", password="test-password")
        self.root = get_user_model().objects.create_superuser("root", password="test-password")
        self.booking_id = uuid4().hex
        with Session(self.engine) as db, db.begin():
            db.add(TelegramUser(id=123, verified=True))
            db.flush()
            db.add(BotBooking(id=self.booking_id, user_id=123, details="Private request",
                              status="pending_review", amount=100, title="Consultation"))
            db.add(BotOutbox(id=uuid4().hex, event_key=uuid4().hex, method="sendMessage", payload={"text": "private"}))

    def tearDown(self):
        with self.engine.begin() as sql_connection:
            for table in reversed(Base.metadata.sorted_tables):
                sql_connection.execute(table.delete())
        super().tearDown()

    def test_anonymous_and_non_staff_cannot_read_data(self):
        for user in (None, self.regular):
            self.client.force_authenticate(user=user)
            for route in ("bookings", "users", "payments", "payment-issues", "audit", "outbox", "leads", "lead-sources"):
                self.assertEqual(self.client.get(f"/api/v1/{route}/").status_code, 403)

    def test_staff_needs_explicit_model_permission(self):
        self.client.force_authenticate(user=self.staff)
        self.assertEqual(self.client.get("/api/v1/bookings/").status_code, 403)
        self.staff.user_permissions.add(Permission.objects.get(codename="view_booking", content_type__app_label="backoffice"))
        self.staff = get_user_model().objects.get(pk=self.staff.pk)
        self.client.force_authenticate(user=self.staff)
        response = self.client.get("/api/v1/bookings/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["id"], self.booking_id)
        self.assertEqual(self.client.get("/api/v1/payments/").status_code, 403)

    def test_django_reads_booking_created_by_bot_orm(self):
        self.client.force_authenticate(user=self.root)
        response = self.client.get(f"/api/v1/bookings/{self.booking_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user_id"], 123)
        self.assertEqual(response.json()["amount"], 100)
        self.assertEqual(response["Cache-Control"], "no-store, private")

    def test_projection_columns_match_actual_alembic_tables(self):
        from django.apps import apps
        with connection.cursor() as cursor:
            for model in apps.get_app_config("backoffice").get_models():
                actual = {field.name for field in connection.introspection.get_table_description(cursor, model._meta.db_table)}
                expected = {field.column for field in model._meta.local_fields}
                self.assertEqual(actual, expected, model.__name__)

    def test_writes_cannot_bypass_payment_rules(self):
        self.client.force_authenticate(user=self.root)
        url = f"/api/v1/bookings/{self.booking_id}/"
        self.assertEqual(self.client.patch(url, {"status": "paid"}, format="json").status_code, 405)
        self.assertEqual(self.client.delete(url).status_code, 405)
        self.assertEqual(self.client.post("/api/v1/bookings/", {}, format="json").status_code, 405)
        self.assertEqual(Booking.objects.get(pk=self.booking_id).status, "pending_review")

    def test_pagination_status_filter_and_invalid_filter(self):
        self.client.force_authenticate(user=self.root)
        self.assertEqual(self.client.get("/api/v1/bookings/?status=paid").json()["count"], 0)
        self.assertEqual(self.client.get("/api/v1/bookings/?status=pending_review").json()["count"], 1)
        self.assertEqual(self.client.get("/api/v1/bookings/?status=unknown").status_code, 400)
        self.assertEqual(self.client.get("/api/v1/bookings/?page=999").status_code, 404)

    def test_outgoing_private_bodies_are_not_exposed(self):
        self.client.force_authenticate(user=self.root)
        payload = self.client.get("/api/v1/outbox/").json()["results"][0]
        self.assertNotIn("payload", payload)
        self.assertNotIn("event_key", payload)
        request = RequestFactory().get("/admin/")
        request.user = self.root
        model_admin = admin.site._registry[Outbox]
        self.assertNotIn("payload", model_admin.get_fields(request))

    def test_domain_admin_disallows_status_editing(self):
        request = RequestFactory().get("/admin/")
        request.user = self.root
        model_admin = admin.site._registry[Booking]
        self.assertTrue(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))

    def test_session_login_and_csrf_protection(self):
        client = APIClient(enforce_csrf_checks=True)
        self.assertTrue(client.login(username="root", password="test-password"))
        self.assertEqual(client.get("/api/v1/bookings/").status_code, 200)
        # No CSRF token: even privileged session cannot submit mutation requests.
        self.assertEqual(client.patch(f"/api/v1/bookings/{self.booking_id}/", {"status": "paid"}, format="json").status_code, 403)

    def test_admin_login_page_and_readonly_detail(self):
        self.assertEqual(self.client.get("/admin/login/").status_code, 200)
        self.client.force_login(self.root)
        self.assertEqual(self.client.get(f"/admin/backoffice/booking/{self.booking_id}/change/").status_code, 200)

    def test_combined_asgi_routes(self):
        from fastapi.testclient import TestClient
        from app import app
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/health").json(), {"status": "alive"})
            self.assertEqual(client.get("/admin/login/").status_code, 200)
            self.assertEqual(client.get("/static/admin/css/base.css").status_code, 200)
            self.assertEqual(client.get("/api/v1/bookings/").status_code, 403)

    def test_manual_leads_and_source_registry_are_private_readonly(self):
        from leads.models import Candidate, LeadRecord, SearchRun, SourceRecord
        from orders_sender.models import now
        record_id = "r" * 64
        candidate_id = "c" * 64
        with Session(self.engine) as db, db.begin():
            run = SearchRun(id=uuid4().hex, slot=1, criteria="private requirements", config={}, chat_id=-10012345)
            db.add(run)
            db.flush()
            db.add(LeadRecord(id=record_id, chat_id=-10012345, original_url="https://example.com/42",
                normalized_text="Need garments", contacts=["@customer"], first_published_at=now()))
            db.add(Candidate(id=candidate_id, fingerprint="f" * 64, run_id=run.id, record_id=record_id,
                source_id="test", url="https://example.com/42", title="Manual review", content="Need garments",
                published_at=now(), expires_at=now(), status="manual", result={"lead_class": "C"}))
            db.add(SourceRecord(id="s" * 64, url="https://example.com", domain="example.com"))
        self.client.force_authenticate(user=self.staff)
        self.assertEqual(self.client.get("/api/v1/leads/").status_code, 403)
        self.staff.user_permissions.add(Permission.objects.get(codename="view_leadcandidate", content_type__app_label="backoffice"))
        self.staff = get_user_model().objects.get(pk=self.staff.pk)
        self.client.force_authenticate(user=self.staff)
        response = self.client.get("/api/v1/leads/?status=manual")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["result"]["lead_class"], "C")
        self.assertEqual(response["Cache-Control"], "no-store, private")
        self.assertEqual(self.client.get("/api/v1/lead-sources/").status_code, 403)
        self.client.force_authenticate(user=self.root)
        self.assertEqual(self.client.get("/api/v1/lead-sources/").json()["count"], 1)
        self.assertEqual(self.client.get("/api/v1/leads/?status=invalid").status_code, 400)
        self.assertEqual(self.client.patch(f"/api/v1/leads/{candidate_id}/", {"status": "queued"}, format="json").status_code, 405)
        request = RequestFactory().get("/admin/")
        request.user = self.root
        from .models import LeadCandidate
        self.assertFalse(admin.site._registry[LeadCandidate].has_change_permission(request))
