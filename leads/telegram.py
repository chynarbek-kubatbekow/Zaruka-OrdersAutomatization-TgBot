import re
from datetime import datetime, timezone

from pydantic import BaseModel, Field, ValidationError
from leads.config import load
from leads.contracts import Listing
from leads.pipeline import ingest


class SourceChat(BaseModel):
    id: int = Field(strict=True)
    type: str
    username: str | None = None


class SourcePost(BaseModel):
    message_id: int = Field(gt=0, strict=True)
    date: int = Field(gt=0, strict=True)
    chat: SourceChat
    text: str | None = Field(default=None, max_length=40000)
    caption: str | None = Field(default=None, max_length=40000)
    forward_origin: dict | None = None
    author: dict | None = Field(default=None, alias="from")


def receive(engine, raw):
    """Called only AFTER webhook secret verification; source chats are allowlisted."""
    if not isinstance(raw, dict):
        return False
    message = raw.get("channel_post") or raw.get("message")
    if not isinstance(message, dict) or message.get("chat", {}).get("type") not in {"group", "supergroup", "channel"}:
        return False
    config, criteria = load()
    from leads.config import destination
    from leads.commands import group_command
    if message.get('chat',{}).get('id') == destination(config):
        # Own-group commands must reach BotService; own-group posts never
        # become incoming order candidates.
        return not bool(group_command(message.get('text')))
    if not config.enabled:
        return True
    try:
        post = SourcePost.model_validate(message)
        if post.chat.id not in config.telegram_source_chat_ids or post.chat.id == destination(config):
            return True
        content = post.text or post.caption
        if not content or len(content) < 5:
            return True
        # Original forwarding time, when available, prevents old reposts becoming fresh.
        published = post.date
        original_url = None
        if post.forward_origin:
            original = post.forward_origin.get("date")
            if not isinstance(original, int) or isinstance(original, bool) or original <= 0:
                return True
            published = min(published, original)
            # Forwarded text without an accessible original is never a new lead.
            origin_chat = post.forward_origin.get("chat") or {}
            origin_username = origin_chat.get("username", "")
            origin_message = post.forward_origin.get("message_id")
            if not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", origin_username) or not isinstance(origin_message, int) or isinstance(origin_message, bool) or origin_message <= 0:
                return True
            original_url = f"https://t.me/{origin_username}/{origin_message}"
        username = post.chat.username
        if username and re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username):
            url = f"https://t.me/{username}/{post.message_id}"
        elif str(post.chat.id).startswith("-100"):
            url = f"https://t.me/c/{str(post.chat.id)[4:]}/{post.message_id}"
        else:
            # Basic groups have no usable permalink; migrate to a supergroup.
            return True
        author_username = (post.author or {}).get("username", "")
        if re.fullmatch(r"[a-zA-Z0-9_]{5,32}", author_username) and not post.forward_origin:
            content += "\nПубличный автор: @" + author_username
        listing = Listing(url=url, title=content.splitlines()[0][:500] or "Заказ из Telegram", content=content,
                          published_at=datetime.fromtimestamp(post.date, tz=timezone.utc),
                          original_url=original_url,
                          original_published_at=datetime.fromtimestamp(published, tz=timezone.utc) if original_url else None,
                          reply_available=post.chat.type in {"group", "supergroup"} and not post.forward_origin)
    except (ValidationError, ValueError, TypeError, OverflowError, OSError):
        return True
    ingest(engine, config, criteria, "telegram:" + str(post.chat.id), [listing])
    return True
