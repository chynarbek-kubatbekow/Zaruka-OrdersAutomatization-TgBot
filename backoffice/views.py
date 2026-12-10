from rest_framework.exceptions import ValidationError
from rest_framework.viewsets import ReadOnlyModelViewSet
from .models import Audit, Booking, BotUser, Outbox, Payment, PaymentIssue, LeadCandidate, LeadSource
from .serializers import (AuditSerializer, BookingSerializer, BotUserSerializer,
                          OutboxSerializer, PaymentIssueSerializer, PaymentSerializer, LeadCandidateSerializer, LeadSourceSerializer)


class OperatorReadOnlyViewSet(ReadOnlyModelViewSet):
    http_method_names = ["get", "head", "options"]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store, private"
        return response


class BotUserViewSet(OperatorReadOnlyViewSet):
    queryset = BotUser.objects.order_by("-created_at", "-id")
    serializer_class = BotUserSerializer


class BookingViewSet(OperatorReadOnlyViewSet):
    queryset = Booking.objects.order_by("-created_at", "-id")
    serializer_class = BookingSerializer

    def get_queryset(self):
        result = super().get_queryset()
        status = self.request.query_params.get("status")
        if status:
            if status not in {"pending_review", "awaiting_payment", "paid", "confirmed", "rejected", "cancelled"}:
                raise ValidationError({"status": "Unknown booking status"})
            result = result.filter(status=status)
        return result


class PaymentViewSet(OperatorReadOnlyViewSet):
    queryset = Payment.objects.order_by("-created_at", "-charge_id")
    serializer_class = PaymentSerializer


class PaymentIssueViewSet(OperatorReadOnlyViewSet):
    queryset = PaymentIssue.objects.order_by("-created_at", "-charge_id")
    serializer_class = PaymentIssueSerializer


class AuditViewSet(OperatorReadOnlyViewSet):
    queryset = Audit.objects.order_by("-created_at", "-id")
    serializer_class = AuditSerializer


class OutboxViewSet(OperatorReadOnlyViewSet):
    queryset = Outbox.objects.defer("payload").order_by("-created_at", "-id")
    serializer_class = OutboxSerializer


class LeadCandidateViewSet(OperatorReadOnlyViewSet):
    queryset = LeadCandidate.objects.order_by("-created_at", "-id")
    serializer_class = LeadCandidateSerializer

    def get_queryset(self):
        result = super().get_queryset()
        status = self.request.query_params.get("status")
        if status:
            if status not in {"pending", "awaiting_review", "queued", "manual", "possible_duplicate", "update",
                              "prospect", "tender", "rejected", "expired", "duplicate", "failed", "undated"}:
                raise ValidationError({"status": "Unknown lead status"})
            result = result.filter(status=status)
        return result


class LeadSourceViewSet(OperatorReadOnlyViewSet):
    queryset = LeadSource.objects.order_by("-last_seen_at", "-id")
    serializer_class = LeadSourceSerializer
