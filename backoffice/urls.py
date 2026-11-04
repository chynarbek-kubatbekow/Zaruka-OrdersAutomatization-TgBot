from rest_framework.routers import SimpleRouter
from .views import (AuditViewSet, BookingViewSet, BotUserViewSet, OutboxViewSet,
                    PaymentIssueViewSet, PaymentViewSet)

router = SimpleRouter()
router.register("users", BotUserViewSet)
router.register("bookings", BookingViewSet)
router.register("payments", PaymentViewSet)
router.register("payment-issues", PaymentIssueViewSet)
router.register("audit", AuditViewSet)
router.register("outbox", OutboxViewSet)
urlpatterns = router.urls
