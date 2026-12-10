"""Business rules. Telegram transport and HTTP are deliberately outside this module."""
from datetime import timezone
from uuid import uuid4
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from orders_sender.config import Settings
from orders_sender.models import Audit, Booking, Inbox, Outbox, Payment, PaymentIssue, User, now
from orders_sender.schemas import Update


def insert_once(db, model, values, key):
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    statement = insert(model).values(**values).on_conflict_do_nothing(index_elements=[key])
    # psycopg rowcount is not reliable for every INSERT execution mode.
    return db.execute(statement.returning(model.__table__.c[key])).scalar_one_or_none() is not None


class BotService:
    def __init__(self, db: Session, config: Settings, update_id: int):
        self.db, self.config, self.update_id = db, config, update_id
        self.sequence = 0

    def emit(self, method, payload):
        self.sequence += 1
        self.db.add(Outbox(id=uuid4().hex, event_key=f"update:{self.update_id}:{self.sequence}",
                           method=method, payload=payload))

    def say(self, user_id, text, **kwargs):
        self.emit("sendMessage", {"chat_id": user_id, "text": text, **kwargs})

    def audit(self, actor, action, object_id):
        self.db.add(Audit(id=uuid4().hex, actor_id=actor, action=action, object_id=object_id))

    def notify_admins(self, text):
        for admin in sorted(self.config.admin_ids):
            self.say(admin, text)

    def booking(self, booking_id):
        return self.db.scalar(select(Booking).where(Booking.id == booking_id).with_for_update())

    def payable(self, booking, actor, currency, amount):
        return bool(booking and booking.user_id == actor and booking.status == "awaiting_payment"
                    and booking.currency == currency and booking.amount == amount)

    def handle(self, update: Update):
        if update.pre_checkout_query:
            # Answer directly in the webhook HTTP response, before Telegram's 10s deadline.
            # No queue or outbound network call delays checkout. Replays are safe reads.
            q = update.pre_checkout_query
            ok = not q.from_.is_bot and self.payable(self.booking(q.invoice_payload), q.from_.id, q.currency, q.total_amount)
            return {"method": "answerPreCheckoutQuery", "pre_checkout_query_id": q.id, "ok": ok,
                    **({} if ok else {"error_message": "Счёт недействителен. Обратитесь в /support."})}
        if not insert_once(self.db, Inbox, {"update_id": update.update_id}, "update_id"):
            return False
        actor = update.pre_checkout_query.from_ if update.pre_checkout_query else (update.message.from_ if update.message else None)
        if not actor or actor.is_bot:
            return True
        insert_once(self.db, User, {"id": actor.id, "verified": False, "state": "idle"}, "id")
        user = self.db.scalar(select(User).where(User.id == actor.id).with_for_update())
        message = update.message
        if message.chat.type != "private" or message.chat.id != actor.id:
            if message.chat.type in {'group','supergroup'}:
                from leads.commands import group_command, handle as handle_leads
                from leads.config import load, destination
                requested = group_command(message.text)
                if requested and message.chat.id == destination(load()[0]):
                    current = now()
                    if user.last_action_at and (current-user.last_action_at.replace(tzinfo=timezone.utc)).total_seconds() < 1:
                        return True
                    user.last_action_at = current
                    handle_leads(self, actor.id, *requested, reply_chat=message.chat.id)
            return True
        if message.successful_payment:
            self.payment(actor.id, message.successful_payment)
            return True
        # Atomic per-user limit; payment/checkout events are never throttled.
        current = now()
        if user.last_action_at and (current - user.last_action_at.replace(tzinfo=timezone.utc)).total_seconds() < 1:
            return True
        user.last_action_at = current
        if message.contact:
            if user.state == "verify" and message.contact.user_id == actor.id:
                user.verified, user.state = True, "idle"
                self.audit(actor.id, "contact_verified", str(actor.id))
                self.say(actor.id, "Контакт подтверждён. Можно создать заявку: /book", reply_markup={"remove_keyboard": True})
            else:
                self.say(actor.id, "Нужен ваш собственный контакт. Начните с /verify.")
            return True
        text = (message.text or "").strip()
        command, _, arg = text.partition(" ")
        command = command.split("@")[0].lower()
        arg = arg.strip()
        from leads.commands import handle as handle_leads
        if command == '/start' and arg:
            from leads.links import decode
            try:
                requested = decode(arg)
            except ValueError:
                self.say(actor.id, 'Ссылка устарела или повреждена. Откройте /manual.')
                return True
            handle_leads(self, actor.id, *requested)
            return True
        if handle_leads(self, actor.id, command, arg):
            return True
        if command in {"/start", "/help"}:
            self.say(actor.id, "Команды:\n/verify — подтвердить контакт\n/book — создать заявку\n/my — мои заявки\n/pay ID — оплатить\n/cancel [ID] — отменить\n/support — поддержка\n/paysupport — помощь с оплатой")
            if actor.id in self.config.admin_ids:
                from leads.links import menu
                self.say(actor.id, 'ZARUKA — выберите раздел:', reply_markup={'inline_keyboard': menu()})
        elif command == "/verify":
            user.state = "verify"
            self.say(actor.id, "Подтвердите свой контакт кнопкой ниже.", reply_markup={"keyboard": [[{"text": "Подтвердить контакт", "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True})
        elif command == "/book":
            if not user.verified:
                self.say(actor.id, "Сначала подтвердите контакт: /verify")
            else:
                user.state = "booking_details"
                self.say(actor.id, "Опишите заявку одним сообщением (5–1000 символов). Для выхода: /cancel")
        elif command == "/cancel":
            if not arg:
                user.state = "idle"
                self.say(actor.id, "Диалог отменён.", reply_markup={"remove_keyboard": True})
            else:
                booking = self.booking(arg)
                if booking and booking.user_id == actor.id and booking.status == "pending_review":
                    booking.status = "cancelled"
                    self.audit(actor.id, "cancelled", arg)
                    self.say(actor.id, "Заявка отменена.")
                else:
                    self.say(actor.id, "Отмена недоступна. Одобренные и оплаченные заявки — через /support.")
        elif command == "/my":
            bookings = self.db.scalars(select(Booking).where(Booking.user_id == actor.id).order_by(Booking.created_at.desc()).limit(10)).all()
            self.say(actor.id, "\n".join(f"{b.id}: {b.status}, {b.amount} {b.currency}" for b in bookings) or "Заявок пока нет.")
        elif command == "/pay":
            booking = self.booking(arg)
            if not booking or booking.user_id != actor.id or booking.status != "awaiting_payment":
                self.say(actor.id, "Счёт недоступен.")
            else:
                self.emit("sendInvoice", {"chat_id": actor.id, "title": booking.title, "description": "Оплата одобренной заявки", "payload": booking.id, "currency": booking.currency, "provider_token": "", "prices": [{"label": booking.title, "amount": booking.amount}]})
        elif command in {"/support", "/paysupport"}:
            self.notify_admins(f"Обращение пользователя {actor.id}. Для ответа: /reply {actor.id} текст")
            self.say(actor.id, "Обращение передано администратору. Опишите вопрос: /support_message текст")
        elif command == "/support_message" and 1 <= len(arg) <= 1000:
            self.notify_admins(f"Поддержка, пользователь {actor.id}:\n{arg}")
            self.say(actor.id, "Сообщение передано.")
        elif command in {"/admin", "/approve", "/reject", "/confirm", "/reply"}:
            self.admin(actor.id, command, arg)
        elif user.state == "booking_details" and not text.startswith("/"):
            if not 5 <= len(text) <= 1000:
                self.say(actor.id, "Нужно от 5 до 1000 символов.")
            elif self.db.scalar(select(func.count()).select_from(Booking).where(Booking.user_id == actor.id, Booking.status.in_(["pending_review", "awaiting_payment", "paid"]))) >= 3:
                self.say(actor.id, "У вас уже 3 активные заявки. Дождитесь их обработки.")
            else:
                booking = Booking(id=uuid4().hex, user_id=actor.id, details=text,
                                  amount=self.config.service_price, title=self.config.service_title)
                self.db.add(booking)
                self.db.flush()
                user.state = "idle"
                self.audit(actor.id, "created", booking.id)
                self.say(actor.id, f"Заявка {booking.id} отправлена на проверку.")
                self.notify_admins(f"Заявка {booking.id}, пользователь {actor.id}\n{text}\n{booking.amount} XTR\n/approve {booking.id}\n/reject {booking.id}")
        else:
            self.say(actor.id, "Доступные команды: /help")
        return True

    def admin(self, actor, command, arg):
        if actor not in self.config.admin_ids:
            self.say(actor, "Недостаточно прав.")
            return
        if command == "/admin":
            bookings = self.db.scalars(select(Booking).where(Booking.status.in_(["pending_review", "paid"])).order_by(Booking.created_at).limit(15)).all()
            failed = self.db.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "failed"))
            issues = self.db.scalar(select(func.count()).select_from(PaymentIssue))
            self.say(actor, f"Админка: /approve ID, /reject ID, /confirm ID, /reply USER_ID текст\nОшибки доставки: {failed}; платежи для сверки: {issues}\n" + ("\n".join(f"{b.id}: {b.status}" for b in bookings) or "Нет заявок для обработки."))
            return
        if command == "/reply":
            target, _, body = arg.partition(" ")
            if target.isdigit() and self.db.get(User, int(target)) and 1 <= len(body) <= 1000:
                self.say(int(target), f"Ответ поддержки:\n{body}")
                self.audit(actor, "support_reply", target)
                self.say(actor, "Ответ поставлен в очередь.")
            else:
                self.say(actor, "Формат: /reply USER_ID текст")
            return
        booking = self.booking(arg)
        transitions = {"/approve": ("pending_review", "awaiting_payment"), "/reject": ("pending_review", "rejected"), "/confirm": ("paid", "confirmed")}
        before, after = transitions[command]
        if not booking or booking.status != before:
            self.say(actor, "Заявка отсутствует или переход недоступен.")
            return
        booking.status = after
        self.audit(actor, after, booking.id)
        self.say(actor, f"Заявка {booking.id}: {after}")
        self.say(booking.user_id, f"Заявка {booking.id}: {after}" + (f"\nДля оплаты: /pay {booking.id}" if after == "awaiting_payment" else ""))

    def payment(self, actor, payment):
        booking = self.booking(payment.invoice_payload)
        previous = self.db.get(Payment, payment.telegram_payment_charge_id)
        if previous and previous.booking_id == payment.invoice_payload and booking and booking.user_id == actor and previous.amount == payment.total_amount and previous.currency == payment.currency:
            return
        if previous or not self.payable(booking, actor, payment.currency, payment.total_amount):
            insert_once(self.db, PaymentIssue, {"charge_id": payment.telegram_payment_charge_id,
                        "actor_id": actor, "invoice_payload": payment.invoice_payload,
                        "amount": payment.total_amount, "currency": payment.currency}, "charge_id")
            self.audit(actor, "payment_reconciliation_required", payment.invoice_payload[:32])
            self.notify_admins(f"Требуется сверка оплаты заявки {payment.invoice_payload[:32]}. Автоподтверждение остановлено.")
            return
        self.db.add(Payment(charge_id=payment.telegram_payment_charge_id, booking_id=booking.id,
                            amount=payment.total_amount, currency=payment.currency))
        booking.status = "paid"
        self.audit(actor, "payment_received", booking.id)
        self.say(actor, f"Оплата заявки {booking.id} получена. Ожидайте подтверждения администратора.")
        self.notify_admins(f"Заявка {booking.id} оплачена. /confirm {booking.id}")
