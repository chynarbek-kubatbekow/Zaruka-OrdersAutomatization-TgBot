"""Order identity survives requirements changes and multiple source URLs.

Call mutation functions while holding pipeline.runtime_lock. A UNIQUE alias
and the same DB lock fence simultaneous crawler/AI completions.
"""
from datetime import timedelta
from difflib import SequenceMatcher
import re
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy import select, update
from leads.contracts import canonical_url, deadline, digest, utc
from leads.models import Candidate, LeadAlias, LeadRecord, SourceRecord
from orders_sender.models import Outbox


def normalized(text):
    value = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    value = re.sub(r"(?m)^(?:дата публикации|опубликовано|переслано из)\s*[:—-].*$", "", value)
    value = re.sub(r"(?<!\d)\+?\d[\d ()-]{8,20}\d(?!\d)", lambda m: re.sub(r"\D", "", m.group()), value)
    value = re.sub(r"https?://(?:t\.me|telegram\.me)/([a-z][a-z0-9_]{4,31})(?![\w/])", r"@\1", value)
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[^\w@+]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def contacts(text):
    found = {value.casefold() for value in re.findall(r"(?<![\w@])[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|(?<!\w)@[a-zA-Z][a-zA-Z0-9_]{4,31}", text)}
    for phone in re.findall(r"(?<!\d)\+?\d[\d ()-]{8,20}\d(?!\d)", text):
        digits = re.sub(r"\D", "", phone)
        if 10 <= len(digits) <= 15:
            found.add(digits)
    for username in re.findall(r"https?://(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{4,31})(?![\w/])", text):
        found.add("@" + username.casefold())
    return sorted(found)


def numbers(text):
    # Changed quantity/price/date are not silently merged as a mere repost.
    return sorted(re.findall(r"\d+(?:[.,]\d+)?", text))


def similar(left, right, left_contacts, right_contacts):
    if left == right:
        return True
    if numbers(left) != numbers(right) or min(len(left), len(right)) < 50:
        return False
    shared_contact = bool(set(left_contacts) & set(right_contacts))
    a, b = set(left.split()), set(right.split())
    overlap = len(a & b) / max(1, len(a | b))
    if shared_contact and overlap >= 0.8:
        return True
    if not ((shared_contact and overlap >= 0.6) or overlap >= 0.96):
        return False
    # Avoid quadratic comparison for unrelated records and bound long prefixes.
    ratio = SequenceMatcher(None, left[:2000], right[:2000], autojunk=False).ratio()
    return (shared_contact and (overlap >= 0.8 or ratio >= 0.9)) or (overlap >= 0.96 and ratio >= 0.96 and len(a) >= 12)


def confirm_publication(db, record, published, url, config):
    already_verified = record.publication_verified
    if already_verified and published >= utc(record.first_published_at):
        return utc(record.first_published_at)
    record.first_published_at, record.original_url, record.publication_verified = published, url, True
    for candidate in db.scalars(select(Candidate).where(Candidate.record_id == record.id)):
        candidate.published_at = published
        expiry = deadline(published, config)
        candidate.expires_at = min(utc(candidate.expires_at), expiry) if already_verified else expiry
        db.execute(update(Outbox).where(Outbox.event_key.like("lead:" + digest(str(record.chat_id) + candidate.url) + ":%"),
            Outbox.status.in_(["pending", "sending"])).values(expires_at=candidate.expires_at))
    return published


def observe(db, chat_id, listing, config, current, trusted_date=True):
    from leads.pipeline import once
    url = canonical_url(listing.original_url or listing.url)
    published = utc(listing.original_published_at or listing.published_at)
    text, public_contacts = normalized(listing.content), contacts(listing.content)
    keys = [digest(f"{chat_id}:url:{url}"), digest(f"{chat_id}:text:{text}")]
    alias = db.scalar(select(LeadAlias).where(LeadAlias.id.in_(keys)).limit(1))
    record = db.get(LeadRecord, alias.record_id) if alias else None
    if record is None:
        # Exact aliases cover all history; fuzzy matching is a bounded recent window.
        # A source batch used to download the same 500 bodies for EVERY item.
        # Cache only within this transaction, while the caller holds runtime_lock.
        cache_key = (db.get_transaction(), chat_id, current)
        cache = db.info.setdefault('dedup_recent', {})
        if cache_key not in cache:
            cache.clear()
            cache[cache_key] = list(db.scalars(select(LeadRecord).where(LeadRecord.chat_id == chat_id,
                LeadRecord.created_at >= current - timedelta(days=7)).order_by(LeadRecord.created_at.desc()).limit(500)))
        recent = cache[cache_key]
        record = next((item for item in recent if similar(text, item.normalized_text, public_contacts, item.contacts)), None)
    if record is None:
        record = LeadRecord(id=digest(f"{chat_id}:{url}"), chat_id=chat_id, original_url=url,
            normalized_text=text, contacts=public_contacts, first_published_at=published,
            publication_verified=trusted_date, created_at=current)
        db.add(record)
        db.flush()
        if 'recent' in locals():
            recent.insert(0, record)
            del recent[500:]
    elif trusted_date:
        # Finding an older original can shorten, NEVER renew, a queued card's life.
        confirm_publication(db, record, published, url, config)
    for key in keys:
        once(db, LeadAlias, {"id": key, "record_id": record.id})
    domain = urlsplit(url).hostname
    registry_id = digest(domain)
    source = db.get(SourceRecord, registry_id)
    if source:
        source.observations += 1
        source.last_seen_at = current
    else:
        db.add(SourceRecord(id=registry_id, url="https://" + domain, domain=domain, last_seen_at=current))
    return record


def review_neighbors(db, candidate, chat_id, current):
    values = []
    own_contacts = set(contacts(candidate.content))
    for record in db.scalars(select(LeadRecord).where(LeadRecord.chat_id == chat_id,
        LeadRecord.id != candidate.record_id, LeadRecord.created_at >= current - timedelta(days=7),
        LeadRecord.status.in_(["queued", "duplicate", "manual", "possible_duplicate"]))
        .order_by(LeadRecord.created_at.desc()).limit(500)):
        if not own_contacts or own_contacts & set(record.contacts):
            values.append({"id": record.id, "text": record.normalized_text[:4000],
                           "url": record.original_url, "published_at": utc(record.first_published_at).isoformat()})
        if len(values) >= 10:
            break
    return values
