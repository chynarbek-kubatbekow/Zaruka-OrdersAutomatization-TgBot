"""Read projections of Alembic-owned tables. Never migrate these with Django."""
from django.db import models


class BotUser(models.Model):
    id = models.BigIntegerField(primary_key=True)
    verified = models.BooleanField()
    state = models.CharField(max_length=30)
    last_action_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "users"
        verbose_name = "Telegram-пользователь"
        verbose_name_plural = "Telegram-пользователи"

    def __str__(self):
        return str(self.pk)


class Booking(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    user = models.ForeignKey(BotUser, on_delete=models.DO_NOTHING, db_column="user_id")
    details = models.TextField()
    status = models.CharField(max_length=30)
    amount = models.IntegerField()
    currency = models.CharField(max_length=3)
    title = models.CharField(max_length=32)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "bookings"
        verbose_name = "Заявка"
        verbose_name_plural = "Заявки"

    def __str__(self):
        return self.pk


class Payment(models.Model):
    charge_id = models.CharField(primary_key=True, max_length=256)
    booking = models.OneToOneField(Booking, on_delete=models.DO_NOTHING, db_column="booking_id")
    amount = models.IntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "payments"
        verbose_name = "Платёж"
        verbose_name_plural = "Платежи"


class PaymentIssue(models.Model):
    charge_id = models.CharField(primary_key=True, max_length=256)
    actor_id = models.BigIntegerField()
    invoice_payload = models.CharField(max_length=128)
    amount = models.IntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "payment_issues"
        verbose_name = "Оплата для сверки"
        verbose_name_plural = "Оплаты для сверки"


class Audit(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    actor_id = models.BigIntegerField()
    action = models.CharField(max_length=50)
    object_id = models.CharField(max_length=32)
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "audit"
        verbose_name = "Событие"
        verbose_name_plural = "Аудит"


class Outbox(models.Model):
    id = models.CharField(primary_key=True, max_length=32)
    event_key = models.CharField(max_length=160, unique=True)
    method = models.CharField(max_length=50)
    payload = models.JSONField()
    status = models.CharField(max_length=20)
    attempts = models.IntegerField()
    available_at = models.DateTimeField()
    created_at = models.DateTimeField()

    class Meta:
        managed = False
        db_table = "outbox"
        verbose_name = "Доставка"
        verbose_name_plural = "Доставка сообщений"
