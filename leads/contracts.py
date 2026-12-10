import hashlib
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, model_validator
from leads.config import StrictModel


class UndatedListing(StrictModel):
    url: str = Field(min_length=1, max_length=2000)
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=5, max_length=40000)
    reply_available: bool = False


class Listing(StrictModel):
    url: str = Field(min_length=1, max_length=2000)
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=5, max_length=40000)
    published_at: AwareDatetime
    original_url: str | None = Field(default=None, max_length=2000)
    original_published_at: AwareDatetime | None = None
    reply_available: bool = False

    @model_validator(mode="after")
    def valid_origin(self):
        if bool(self.original_url) != (self.original_published_at is not None):
            raise ValueError("Original URL and original timestamp must be supplied together")
        if self.original_published_at and self.original_published_at > self.published_at:
            raise ValueError("Original cannot be newer than repost")
        return self


class Assessment(StrictModel):
    relevant: bool = Field(strict=True)
    is_customer_order: bool = Field(strict=True)
    confidence: float = Field(ge=0, le=1)
    title: str = Field(min_length=1, max_length=140)
    explanation: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=12000)
    contacts: list[str] = Field(max_length=15)
    reason: str = Field(min_length=1, max_length=500)
    lead_class: Literal["A", "B", "C", "D", "EXCLUDE"] = "B"
    score: int = Field(default=0, ge=0, le=100)
    routing: Literal["main", "manual", "tender", "prospect", "exclude"] = "main"
    product: str = Field(default="не указано", max_length=500)
    quantity: str = Field(default="не указано", max_length=300)
    regularity: str = Field(default="не указано", max_length=300)
    materials: str = Field(default="не указано", max_length=500)
    budget: str = Field(default="не указан", max_length=300)
    production_deadline: str = Field(default="не указан", max_length=300)
    geography: str = Field(default="не указана", max_length=300)
    kyrgyzstan: Literal["allowed", "forbidden", "unknown"] = "unknown"
    clarifications: list[Annotated[str, Field(max_length=300)]] = Field(default_factory=list, max_length=15)


class Review(StrictModel):
    approved: bool = Field(strict=True)
    reason: str = Field(min_length=1, max_length=1000)
    duplicate_of: str | None = Field(default=None, max_length=64)


class QueryPlan(StrictModel):
    queries: list[Annotated[str, Field(min_length=3, max_length=200)]] = Field(min_length=1, max_length=30)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def deadline(published, config):
    published = utc(published)
    end = published + timedelta(hours=24)
    if config.freshness == "today":
        local = published.astimezone(ZoneInfo(config.timezone))
        midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo)
        end = min(end, midnight.astimezone(timezone.utc))
    return end


def fresh(published, config, current):
    published, current = utc(published), utc(current)
    return published <= current < deadline(published, config)


def canonical_url(value):
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError("Only public HTTPS listing URLs allowed")
    # Listing links are displayed, never fetched automatically.
    import ipaddress
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        if "." not in parts.hostname or parts.hostname.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Invalid listing host")
    else:
        if not address.is_global:
            raise ValueError("Private listing host")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    host = parts.hostname.lower()
    path = parts.path or "/"
    if host in {"telegram.me", "www.t.me", "t.me"}:
        host = "t.me"
        if path.startswith("/s/"):
            path = path[2:]
        path = path.rstrip("/").lower()
        # Single-post links: comment/thread/tracking do not identify a new order.
        query = []
    return urlunsplit(("https", host, path.rstrip("/") or "/", urlencode(sorted(query)), ""))


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def plain(value):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", value).strip()


def strip_html(value):
    return plain(unescape(re.sub(r"<[^>]*>", " ", value)))


def render(candidate, assessment, timezone_name="UTC"):
    if candidate.published_at is None:
        raise ValueError('Undated publications cannot enter the automatic feed')
    # Contacts must occur verbatim in source text, regardless of AI output.
    evidence = unescape(candidate.title + "\n" + candidate.content)
    contacts = list(dict.fromkeys(plain(c) for c in assessment.contacts if 1 <= len(c) <= 200 and c in evidence))
    published = utc(candidate.published_at).astimezone(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %H:%M %z")
    detected = utc(candidate.created_at).astimezone(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %H:%M %z")
    head = f"Название: {plain(assessment.title)}\n({plain(assessment.explanation)})"
    facts = "\n".join(f"{label}: {plain(value)}" for label, value in [
        ("Изделие", assessment.product), ("Количество", assessment.quantity),
        ("Регулярность", assessment.regularity), ("Материалы и схема", assessment.materials),
        ("Бюджет", assessment.budget), ("Срок", assessment.production_deadline),
        ("География", assessment.geography),
        ("Производство в Кыргызстане", {"allowed": "допускается", "forbidden": "исключено", "unknown": "уточнить"}[assessment.kyrgyzstan])])
    contact_text = ', '.join(contacts) if contacts else ('не указан; отклик через площадку' if candidate.reply_available else 'не указан')
    tail = f"\n\nКонтакты: {contact_text}\n\nСсылка на объявление:\n{candidate.url}"
    details = (f"\n\nДата оригинальной публикации: {published}\nДата обнаружения: {detected}"
               "\nРекомендация: связаться с заказчиком и уточнить условия."
               f"\nИсточник: {plain(candidate.source_id)}\nПочему подходит: {plain(assessment.reason)}"
               f"\nЧто уточнить: {'; '.join(plain(c) for c in assessment.clarifications) or 'не указано'}"
               f"\nОценка: {assessment.score}/100; уверенность: {assessment.confidence:.0%}"
               "\nДостоверность: дата проверена по источнику; заказчик отдельно не проверен.")
    text = head + "\n\nСодержание:\n" + plain(assessment.content) + "\n\n" + facts + tail + f"\n\nКласс: {assessment.lead_class}" + details
    # Keep ALL model content. Telegram limits use UTF-16 units, not Python len.
    parts = []
    while text:
        piece = text.encode("utf-16-le")[:3900 * 2].decode("utf-16-le", errors="ignore")
        if len(piece) < len(text):
            boundary = piece.rfind("\n")
            if boundary > len(piece) // 2:
                piece = piece[:boundary + 1]
        parts.append(piece)
        text = text[len(piece):]
    return parts
