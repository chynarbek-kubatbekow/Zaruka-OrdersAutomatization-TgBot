from rest_framework import serializers
from .models import Audit, Booking, BotUser, Outbox, Payment, PaymentIssue
from .models import LeadCandidate, LeadSource


class BotUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = BotUser
        fields = ("id", "verified", "state", "created_at")
        read_only_fields = fields


class BookingSerializer(serializers.ModelSerializer):
    class Meta:
        model = Booking
        fields = ("id", "user_id", "details", "status", "amount", "currency", "title", "created_at")
        read_only_fields = fields


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ("charge_id", "booking_id", "amount", "currency", "created_at")
        read_only_fields = fields


class PaymentIssueSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentIssue
        fields = ("charge_id", "actor_id", "invoice_payload", "amount", "currency", "created_at")
        read_only_fields = fields


class AuditSerializer(serializers.ModelSerializer):
    class Meta:
        model = Audit
        fields = ("id", "actor_id", "action", "object_id", "created_at")
        read_only_fields = fields


class OutboxSerializer(serializers.ModelSerializer):
    class Meta:
        model = Outbox
        # Raw outgoing message bodies may contain private data.
        fields = ("id", "method", "status", "attempts", "available_at", "created_at")
        read_only_fields = fields


class LeadCandidateSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadCandidate
        fields = ("id", "source_id", "url", "title", "content", "published_at", "expires_at", "status",
                  "result", "model_id", "reply_available", "created_at")
        read_only_fields = fields


class LeadSourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadSource
        fields = ("id", "url", "domain", "status", "access_method", "last_seen_at", "observations", "error_code", "checked_at", "retry_at")
        read_only_fields = fields
