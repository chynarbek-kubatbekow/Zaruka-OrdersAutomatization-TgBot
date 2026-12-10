from django.contrib import admin
from .models import Audit, Booking, BotUser, Outbox, Payment, PaymentIssue
from .models import LeadCandidate, LeadSource


class ReadOnlyAdmin(admin.ModelAdmin):
    actions = None
    list_per_page = 25

    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BotUser)
class BotUserAdmin(ReadOnlyAdmin):
    list_display = ("id", "verified", "state", "created_at")
    list_filter = ("verified", "state")
    search_fields = ("=id",)


@admin.register(Booking)
class BookingAdmin(ReadOnlyAdmin):
    list_display = ("id", "user_id", "status", "amount", "currency", "created_at")
    list_filter = ("status", "currency")
    search_fields = ("id", "=user__id")
    list_select_related = ("user",)


@admin.register(Payment)
class PaymentAdmin(ReadOnlyAdmin):
    list_display = ("charge_id", "booking_id", "amount", "currency", "created_at")
    search_fields = ("charge_id", "booking__id")


@admin.register(PaymentIssue)
class PaymentIssueAdmin(ReadOnlyAdmin):
    list_display = ("charge_id", "actor_id", "amount", "currency", "created_at")
    search_fields = ("charge_id", "invoice_payload")


@admin.register(Audit)
class AuditAdmin(ReadOnlyAdmin):
    list_display = ("actor_id", "action", "object_id", "created_at")
    list_filter = ("action",)
    search_fields = ("object_id", "=actor_id")


@admin.register(Outbox)
class OutboxAdmin(ReadOnlyAdmin):
    list_display = ("id", "method", "status", "attempts", "available_at")
    list_filter = ("status", "method")
    exclude = ("payload",)

    def get_readonly_fields(self, request, obj=None):
        return tuple(name for name in super().get_readonly_fields(request, obj) if name != "payload")


@admin.register(LeadCandidate)
class LeadCandidateAdmin(ReadOnlyAdmin):
    list_display = ("title", "status", "source_id", "published_at", "expires_at")
    list_filter = ("status", "source_id")
    search_fields = ("title", "content", "url")


@admin.register(LeadSource)
class LeadSourceAdmin(ReadOnlyAdmin):
    list_display = ("domain", "status", "access_method", "observations", "last_seen_at")
    list_filter = ("status", "access_method")
    search_fields = ("domain", "url")
