"""Read public channel search results only. Never join, send, or spend Stars."""
import asyncio
import os
import logging
import re
from types import SimpleNamespace
from datetime import timedelta
from leads.contracts import Listing, plain, utc
from leads.network import ExternalError
logging.getLogger('telethon').setLevel(logging.WARNING)


def convert(result, window_end):
    chats = {chat.id:chat for chat in result.chats if getattr(chat,'username',None)}
    users = {user.id:user for user in getattr(result,'users',[]) if getattr(user,'username',None)}
    listings = []
    for message in result.messages:
        chat = chats.get(getattr(getattr(message,'peer_id',None),'channel_id',None))
        content = getattr(message,'message','')
        if not chat or not content or not getattr(message,'date',None) or getattr(message,'fwd_from',None):
            continue
        published = utc(message.date)
        if not window_end-timedelta(hours=24) < published <= window_end:
            continue
        text = plain(content)
        if getattr(chat,'megagroup',False):
            author = users.get(getattr(getattr(message,'from_id',None),'user_id',None))
            username = getattr(author,'username','')
            if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}',username):
                text += '\nПубличный автор: @'+username
        if 5 <= len(text) <= 40000:
            listings.append(Listing(url=f'https://t.me/{chat.username}/{message.id}',
                title=text.splitlines()[0][:500],content=text,published_at=published,
                reply_available=bool(getattr(chat,'megagroup',False))))
    return listings


async def _search(source, query, window_end, limit):
    from telethon import TelegramClient, functions, types, errors
    from telethon.sessions import StringSession
    secret = os.getenv(source.key_env,'')
    if not secret:
        raise ExternalError('telegram_login_required',False)
    try:
        api_id, api_hash = int(os.environ['TELEGRAM_API_ID']),os.environ['TELEGRAM_API_HASH']
    except (ValueError,KeyError):
        raise ExternalError('telegram_app_credentials_missing',False) from None
    client = TelegramClient(StringSession(secret),api_id,api_hash,device_model='Zaruka Search',
        timeout=5,connection_retries=0,request_retries=0,flood_sleep_threshold=0)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ExternalError('telegram_login_required',False)
        if query.startswith('channel:'):
            # Channel-name discovery is separate from paid global post search.
            found = await client(functions.contacts.SearchRequest(q=query[8:].strip(),limit=20))
            public = [chat for chat in found.chats if getattr(chat,'username',None) and
                (getattr(chat,'broadcast',False) or getattr(chat,'megagroup',False))]
            listings = []
            for chat in public[:3]:
                peer = await client.get_input_entity(chat)
                history = await client(functions.messages.GetHistoryRequest(peer=peer,offset_id=0,offset_date=None,
                    add_offset=0,limit=min(20,limit),max_id=0,min_id=0,hash=0))
                listings.extend(convert(SimpleNamespace(chats=[chat],messages=history.messages,
                    users=getattr(history,'users',[])),window_end))
            return sorted(listings,key=lambda row:row.published_at,reverse=True)[:limit], 0
        result = await client(functions.channels.SearchPostsRequest(query=query,offset_rate=0,
            offset_peer=types.InputPeerEmpty(),offset_id=0,limit=min(50,limit),allow_paid_stars=0))
        return convert(result,window_end), 0
    except errors.FloodWaitError as error:
        from orders_sender.models import now
        failure = ExternalError('telegram_search_rate_limit',False,retry_after=error.seconds)
        failure.cooldown_until = now()+timedelta(seconds=error.seconds)
        raise failure from None
    except errors.RPCError as error:
        name = type(error).__name__
        code = 'telegram_search_payment_required' if 'Paid' in name or 'Premium' in name else 'telegram_search_rpc_unavailable'
        raise ExternalError(code,False) from None
    finally:
        try:
            await asyncio.wait_for(client.disconnect(),2)
        except Exception:
            pass


def search(source, query, window_end, limit):
    async def bounded():
        try:
            return await asyncio.wait_for(_search(source,query,window_end,limit),18)
        except asyncio.TimeoutError:
            raise ExternalError('telegram_search_timeout') from None
    return asyncio.run(bounded())
