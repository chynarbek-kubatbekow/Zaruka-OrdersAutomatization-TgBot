"""Database queue; never starts detached work after a serverless HTTP response."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic
from uuid import uuid4

from sqlalchemy import func, select, or_, case, and_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from leads import ai, sources
from leads.config import LeadConfig, destination
from leads.contracts import canonical_url, deadline, digest, fresh, render, utc, plain
from leads.models import Candidate, Job, LeadRecord, RuntimeLock, SearchRun, SourceRecord
from leads import dedup
from leads.network import ExternalError
from orders_sender.models import Outbox, now

MAX_ATTEMPTS = 4
LEASE_SECONDS = 120


def before_database_cutover(published_at):
    """A fresh DB cannot know which pre-move cards were already delivered."""
    cutoff = os.environ.get('LEADS_AUTO_PUBLISH_NOT_BEFORE')
    return bool(cutoff) and utc(published_at).timestamp() < int(cutoff)


def once(db, model, values):
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    primary_key = next(iter(model.__table__.primary_key.columns))
    statement = insert(model).values(**values).on_conflict_do_nothing().returning(primary_key)
    return db.execute(statement).scalar_one_or_none() is not None


def runtime_lock(db):
    once(db, RuntimeLock, {"id": 1})
    db.scalar(select(RuntimeLock).where(RuntimeLock.id == 1).with_for_update())


def hourly_slot(current):
    # Keep the old :00 slot IDs so deployment cannot duplicate an existing
    # hourly-boundary run. Historical :30 slots remain untouched.
    return int(current.timestamp())//3600*2


def schedule(engine, config, criteria, current=None, manual=False):
    if not config.enabled:
        return {"enabled": False, "scheduled": 0}
    current = current or now()
    chat_id = destination(config)
    # Manual refreshes have a separate ten-minute idempotency namespace and
    # never consume or move the regular hourly :00 slot.
    slot = -1 - int(current.timestamp()) // 600 if manual else hourly_slot(current)
    with Session(engine) as db, db.begin():
        runtime_lock(db)
        if db.scalar(select(SearchRun.id).where(SearchRun.slot == slot)):
            return {"enabled": True, "scheduled": 0}
        from leads.maintenance import compact_history, retire_manual
        retire_manual(db, current=current)
        compact_history(db, current=current)
        from leads.discovery import expanded_config
        config = expanded_config(db, config)
        run = SearchRun(id=uuid4().hex, slot=slot, criteria=criteria, config=config.model_dump(), chat_id=chat_id, created_at=current)
        db.add(run)
        db.flush()
        count = 0
        for source in config.sources:
            if count >= config.max_jobs_per_run:
                raise ValueError("Source/query count exceeds max_jobs_per_run")
            if source.kind == "tavily" and config.generate_queries:
                db.add(Job(id=uuid4().hex, run_id=run.id, task_key="plan:" + source.id,
                           kind="plan", payload={"source": source.id, "priority": 20}))
                count += 1
                continue
            from leads.query_rotation import select_queries
            queries = select_queries(source,current) if source.kind in {"tavily", "tavily_links", "telegram_api", "gemini_search"} else [(0,"")]
            for index, query in queries:
                if count >= config.max_jobs_per_run:
                    raise ValueError("Source/query count exceeds max_jobs_per_run")
                db.add(Job(id=uuid4().hex, run_id=run.id, task_key=f"search:{source.id}:{index}",
                           kind="search", payload={"source": source.id, "query": query, "query_index":index,
                               "rotation_hour":int(current.timestamp())//3600, "priority": 40 if source.kind=='telegram_api' else 20,
                               **({'exclusive':'telegram-session'} if source.kind=='telegram_api' else {})}))
                count += 1
    return {"enabled": True, "scheduled": count}


def add_candidates(db, run, config, source_id, listings, current, window_end=None):
    accepted = 0
    scope = digest(run.criteria + str(run.chat_id) + json.dumps(run.config, sort_keys=True))
    existing = db.scalar(select(func.count()).select_from(Candidate).where(Candidate.run_id == run.id))
    jobs = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id))
    for listing in sorted(listings, key=lambda item: utc(item.original_published_at or item.published_at), reverse=True):
        if existing >= config.max_candidates_per_run or jobs >= config.max_jobs_per_run:
            break
        if utc(listing.published_at) > current or (window_end is not None and not fresh(listing.published_at, config, window_end)):
            continue
        try:
            source_profile = next((source for source in config.sources if source.id == source_id), None)
            record = dedup.observe(db, run.chat_id, listing, config, current,
                trusted_date=source_profile is None or source_profile.kind != "tavily")
            url = canonical_url(listing.original_url or listing.url)
        except ValueError:
            continue
        published = utc(record.first_published_at)
        if source_profile is None or source_profile.kind!='tavily':
            # A subsequently verified original replaces the undated draft,
            # including when the actual date proves the announcement is old.
            unknown=db.get(Candidate,digest(str(run.chat_id)+':undated:'+url))
            if unknown and unknown.published_at is None and unknown.status!='expired':
                unknown.status='expired'
                for pending in db.scalars(select(Job).where(Job.payload['candidate'].as_string()==unknown.id,
                    Job.status.in_(['pending','running']))):
                    pending.status,pending.lease,pending.error_code='done',None,'date_resolved'
        if not fresh(published, config, current):
            continue
        changed = record.original_url == url and not dedup.similar(dedup.normalized(listing.content), record.normalized_text,
            dedup.contacts(listing.content), record.contacts)
        previous = db.get(Candidate, record.owner_id) if record.owner_id else None
        if previous and not changed:
            if record.status in {"queued", "duplicate"} or previous.status not in {"rejected", "failed"}:
                continue
            # A changed requirements snapshot can re-evaluate a rejected order.
            old_run = db.get(SearchRun, previous.run_id)
            if old_run.criteria == run.criteria and old_run.config == run.config:
                continue
        candidate_id = digest(scope + url + (dedup.normalized(listing.content) if changed else ""))
        fingerprint = digest(scope + " ".join(listing.content.casefold().split()))
        if once(db, Candidate, {"id": candidate_id, "fingerprint": fingerprint, "run_id": run.id,
                "source_id": source_id, "url": url, "title": listing.title, "content": listing.content,
                "published_at": published, "expires_at": deadline(published, config),
                "record_id": record.id, "reply_available": listing.reply_available,
                "status": "pending"}):
            if not changed:
                record.owner_id, record.status = candidate_id, "pending"
            # A changed page can be news or advertising. It must be assessed
            # before entering the operator's order queue, just like a new page.
            db.add(Job(id=uuid4().hex, run_id=run.id, task_key="assess:" + candidate_id,
                       kind="assess", payload={"candidate": candidate_id, "changed": changed,
                           "priority": 100 if published >= utc(run.created_at) - timedelta(minutes=30) else 50}))
            jobs += 1
            existing += 1
            accepted += 1
    return accepted


def ingest(engine, config, criteria, source_id, listings, current=None):
    """Trusted adapters (including allowlisted Telegram updates) share this boundary."""
    current = current or now()
    schedule(engine, config, criteria, current)
    if not config.enabled:
        return 0
    with Session(engine) as db, db.begin():
        runtime_lock(db)
        run = db.scalar(select(SearchRun).where(SearchRun.slot == hourly_slot(current)))
        return add_candidates(db, run, LeadConfig.model_validate(run.config), source_id, listings, current)


def add_undated(db, run, config, source_id, listings):
    """Unknown publication time is NULL; detection time only bounds retention."""
    count=db.scalar(select(func.count()).select_from(Candidate).where(Candidate.run_id==run.id))
    jobs=db.scalar(select(func.count()).select_from(Job).where(Job.run_id==run.id))
    for listing in listings:
        if count>=config.max_candidates_per_run or jobs>=config.max_jobs_per_run:
            break
        try:url=canonical_url(listing.url)
        except ValueError:continue
        identifier=digest(str(run.chat_id)+':undated:'+url)
        if once(db,Candidate,{'id':identifier,'fingerprint':identifier,'run_id':run.id,'source_id':source_id,
            'url':url,'title':listing.title,'content':listing.content,'published_at':None,
            'expires_at':now()+timedelta(hours=25),'reply_available':listing.reply_available,'status':'pending'}):
            db.add(Job(id=uuid4().hex,run_id=run.id,task_key='assess:'+identifier,kind='assess',
                payload={'candidate':identifier,'priority':40}))
            count+=1
            jobs+=1
        else:
            stored=db.get(Candidate,identifier)
            # Re-extracting a cleaner source body must not retain polluted
            # menus/comments forever or renew the manual retention window.
            if stored and stored.status!='expired' and now()<utc(stored.expires_at) and stored.content!=listing.content:
                key='refresh:'+identifier+':'+digest(listing.content)[:16]
                if once(db,Job,{'id':uuid4().hex,'run_id':run.id,'task_key':key,'kind':'assess',
                    'payload':{'candidate':identifier,'priority':40}}):
                    for active in db.scalars(select(Job).where(Job.payload['candidate'].as_string()==identifier,
                        Job.task_key!=key,Job.status.in_(['pending','running']))):
                        active.status,active.lease,active.error_code='done',None,'source_text_replaced'
                    stored.title,stored.content,stored.result,stored.status=listing.title,listing.content,None,'pending'
                    jobs+=1


def claim(engine, concurrency):
    current = now()
    with Session(engine) as db, db.begin():
        # One short DB lock makes this a GLOBAL cap across worker invocations.
        runtime_lock(db)
        busy = db.scalar(select(func.count()).select_from(Job).where(Job.status == "running", Job.available_at > current))
        if busy >= concurrency:
            return None
        exhausted = db.scalars(select(Job).where(Job.status == "running", Job.available_at <= current, Job.attempts >= MAX_ATTEMPTS))
        for job in exhausted:
            job.status, job.error_code = "failed", "lease_exhausted"
        session_busy = db.scalar(select(Job.id).where(Job.status=='running',Job.available_at>current,
            Job.payload['exclusive'].as_string()=='telegram-session').limit(1))
        session_available = or_(Job.payload['exclusive'].as_string().is_(None),
            Job.payload['exclusive'].as_string()!='telegram-session') if session_busy else True
        # First-page discovery must not wait behind hundreds of older AI jobs.
        # Apply at claim time so already queued runs benefit as well. Recent
        # candidates (100) still precede discovery; pagination (10) stays last.
        priority = Job.payload["priority"].as_integer()
        discovery_priority = case(
            (and_(Job.kind.in_(["search", "plan"]), priority >= 20), 60),
            else_=priority,
        )
        job = db.scalar(select(Job).where(session_available,
            Job.status.in_(["pending", "running"]), Job.available_at <= current,
            Job.attempts < MAX_ATTEMPTS).order_by(discovery_priority.desc().nulls_last(), priority.desc().nulls_last(),
                Job.created_at, Job.id).with_for_update(skip_locked=True).limit(1))
        if job is None:
            return None
        job.status, job.lease = "running", uuid4().hex
        job.attempts += 1
        job.available_at = current + timedelta(seconds=LEASE_SECONDS)
        return job.id, job.lease


def execute(engine, claim_id, search=None, assess=None):
    job_id, lease = claim_id
    with Session(engine) as db:
        job = db.get(Job, job_id)
        run = db.get(SearchRun, job.run_id)
        config = LeadConfig.model_validate(run.config)
        candidate = db.get(Candidate, job.payload["candidate"]) if job.kind in {"assess", "review"} else None
    source = None
    try:
        # Do not perform paid work for a lease already reclaimed by another worker.
        if job.lease != lease or job.status != "running" or utc(job.available_at) <= now():
            return "lease_lost"
        if now() >= utc(run.created_at) + timedelta(hours=24):
            outcome, result = "expired", None
        elif job.kind == "plan":
            source = next(s for s in config.sources if s.id == job.payload["source"])
            profile = ai.pick_profile(config, "plan", job.id, job.attempts)
            result = ai.plan_queries(profile, run.criteria, source.queries)
            outcome = "planned"
        elif job.kind in {"search", "telegram_discovery"}:
            if job.kind == 'telegram_discovery':
                from leads.config import SourceProfile
                source = SourceProfile(id=job.payload['source'], kind='telegram_public', url=job.payload['url'], max_pages=6)
            else:
                source = next(s for s in config.sources if s.id == job.payload["source"])
            from leads.discovery import paused
            with Session(engine) as db:
                cooldown = paused(db, source)
            if cooldown:
                outcome, result = 'source_paused', None
            elif source.kind == "gemini_search":
                result = sources.grounded_links(source, job.payload["query"], utc(run.created_at))
                outcome = "grounded"
            elif source.kind == 'tavily_links':
                result = sources.tavily_links(source, job.payload['query'], config.max_results_per_source)
                outcome = 'grounded'
            elif source.kind == 'telegram_api':
                from leads.mtproto import search as telegram_search
                result = telegram_search(source,job.payload['query'],utc(run.created_at),config.max_results_per_source)
                outcome = 'discovered'
            elif source.kind == 'platform_orders':
                from leads.crawler import public_page
                from leads.platforms import bee_orders
                _,html=public_page(source.url)
                result=(bee_orders(html,config.max_results_per_source),0)
                outcome='discovered'
            elif source.kind == 'uk_ocds':
                from leads.public_apis import uk_ocds
                result=uk_ocds(source,utc(run.created_at),config.max_results_per_source)
                outcome='discovered'
            elif source.kind == "public_index":
                from leads.crawler import index_links
                result = index_links(source.url, source.link_paths)
                outcome = "grounded"
            elif source.kind == "telegram_public":
                from leads.crawler import public_page
                from leads.telegram_public import parse_posts, previous_page, undated_posts
                page_url = job.payload.get("page_url", source.url)
                _, html = public_page(page_url)
                if 'data-post="' not in html:
                    raise ExternalError("public_feed_unavailable", False)
                from leads.discovery import channel_references
                result = (*parse_posts(html), previous_page(html, page_url, utc(run.created_at) - timedelta(hours=24)),
                    channel_references(html, source.url) if config.discover_public_channels else [], undated_posts(html))
                outcome = "telegram_posts"
            else:
                result = (search or sources.search)(source, job.payload["query"], config.max_results_per_source)
                outcome = "discovered"
        elif job.kind == "fetch":
            from leads.crawler import fetch_listing, UndatedPage
            from leads.discovery import date_failure_cached
            with Session(engine) as db:
                cached = date_failure_cached(db, job.payload['url'])
            if cached:
                outcome, result = 'undated_cached', None
            else:
                try:
                    result = fetch_listing(job.payload["url"])
                    outcome = "fetched"
                except UndatedPage as error:
                    outcome,result='undated',error.listing
        elif now() >= utc(candidate.expires_at):
            outcome, result = "expired", None
        else:
            source_profile = next((s for s in config.sources if s.id == candidate.source_id), None)
            if candidate.published_at is not None and source_profile and source_profile.kind == "tavily" and not source_profile.accept_search_dates:
                from leads.page_date import verified_date
                # One network operation per lease. Persist verified publication
                # metadata, then let the next lease invoke AI separately.
                if not job.payload.get("date_verified"):
                    verified = verified_date(candidate.url, source_profile.domains)
                    with Session(engine) as db, db.begin():
                        runtime_lock(db)
                        owned = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
                        if owned.lease != lease or utc(owned.available_at) <= now():
                            return "lease_lost"
                        stored = db.get(Candidate, candidate.id)
                        if verified > now():
                            owned.status, stored.status, owned.error_code = "done", "manual", "publication_in_future"
                            owned.lease, owned.available_at = None, now()
                            return "date_invalid"
                        if stored.record_id:
                            record = db.get(LeadRecord, stored.record_id)
                            verified = dedup.confirm_publication(db, record, verified, stored.url, config)
                        stored.published_at, stored.expires_at = verified, deadline(verified, config)
                        if not fresh(verified, config, now()):
                            owned.status, stored.status = "done", "expired"
                        else:
                            owned.status = "pending"
                            owned.payload = {**owned.payload, "date_verified": True}
                            owned.attempts = 0
                        owned.lease, owned.available_at = None, now()
                    return "date_verified"
            # A different profile is tried after a failure; a stable hash distributes load.
            if job.kind == "review":
                from leads.contracts import Assessment
                profile = ai.pick_profile(config, "review", candidate.id, job.attempts, exclude=candidate.model_id)
                with Session(engine) as db:
                    neighbors = dedup.review_neighbors(db, candidate, run.chat_id, now())
                result = ai.review(profile, run.criteria, candidate, Assessment.model_validate(candidate.result), neighbors)
                if result.duplicate_of and result.duplicate_of not in {value["id"] for value in neighbors}:
                    raise ExternalError("invalid_duplicate_reference", False)
                outcome = "possible_duplicate" if result.duplicate_of else (("update" if job.payload.get('changed') else "reviewed") if result.approved else "manual")
            else:
                profile = ai.pick_profile(config, "assess", candidate.id, job.attempts)
                result = (assess or ai.assess)(profile, run.criteria, candidate)
                if result.routing == "prospect" and result.relevant and result.lead_class != "EXCLUDE" and result.kyrgyzstan != "forbidden":
                    outcome = "prospect"
                elif not result.relevant or not result.is_customer_order or result.lead_class == "EXCLUDE" or result.kyrgyzstan == "forbidden" or result.routing == "exclude":
                    outcome = "rejected"
                elif result.routing != "main":
                    outcome = result.routing
                elif result.lead_class in {"C", "D"} or result.confidence < config.min_confidence:
                    outcome = "manual"
                elif result.product.strip().casefold() in {"", "не указано", "не указан", "unknown"}:
                    outcome = "manual"
                else:
                    outcome = "awaiting_review" if config.require_review else ("update" if job.payload.get('changed') else "qualified")
                if candidate.published_at is None and outcome not in {'rejected','prospect','tender'}:
                    outcome='undated'
                if source_profile and source_profile.kind=='uk_ocds' and outcome not in {'rejected','prospect'}:
                    outcome='tender'
        with Session(engine) as db, db.begin():
            runtime_lock(db)
            owned = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
            # Fencing: an expired/stolen lease cannot publish or change job state.
            if owned.lease != lease or owned.status != "running" or utc(owned.available_at) <= now():
                return "lease_lost"
            if outcome == 'source_paused':
                owned.error_code = 'source_cooldown'
            elif outcome == 'undated_cached':
                owned.error_code = 'publication_date_unverified'
            elif job.kind == "plan" and outcome == "planned":
                existing = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id))
                queries = list(dict.fromkeys(source.queries + result.queries))[:config.max_queries_per_source]
                for index, query in enumerate(queries):
                    if existing >= config.max_jobs_per_run:
                        break
                    db.add(Job(id=uuid4().hex, run_id=run.id, task_key=f"search:{source.id}:{index}",
                               kind="search", payload={"source": source.id, "query": query, "priority": 20}))
                    existing += 1
            elif job.kind == "search" and outcome == "grounded":
                from leads.discovery import record_source
                from leads.config import SourceProfile
                record_source(db, source, 'active')
                existing = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id))
                for url in result:
                    if existing >= config.max_jobs_per_run:
                        break
                    from urllib.parse import urlsplit
                    import re
                    parts = urlsplit(url)
                    channel = parts.path.strip('/')
                    first = channel.split('/')[0]
                    if parts.hostname == 't.me' and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{4,31}',first):
                        record_source(db, SourceProfile(id='discovered',kind='telegram_public',url='https://t.me/s/'+first), 'candidate')
                    if parts.hostname == 't.me' and re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{4,31}',channel):
                        kind = 'telegram_discovery'
                        payload = {'source':'tg-'+digest(channel)[:20], 'url':'https://t.me/s/'+channel, 'priority':20}
                    else:
                        kind, payload = 'fetch', {'url':url, 'source':source.id, 'priority':20}
                    key = kind + ':' + digest(url)
                    if once(db, Job, {"id": uuid4().hex, "run_id": run.id, "task_key": key,
                        "kind": kind, "payload": payload}):
                        existing += 1
            elif job.kind in {"search", "telegram_discovery"} and outcome == "telegram_posts":
                listings, originals, next_page, neighbors, undated = result
                from leads.discovery import record_source
                from leads.config import SourceProfile
                record_source(db, source, 'active')
                for url in neighbors:
                    record_source(db, SourceProfile(id='discovered', kind='telegram_public', url=url), 'candidate')
                add_candidates(db, run, config, source.id, listings, now(), window_end=utc(run.created_at))
                add_undated(db,run,config,source.id,undated)
                existing = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id))
                page = job.payload.get("page", 1)
                if next_page and page < source.max_pages and existing < config.max_jobs_per_run:
                    payload = {"source": source.id, "query": "", "page_url": next_page, "page": page + 1, "priority": 10}
                    if job.kind == 'telegram_discovery':
                        payload['url'] = source.url
                    if once(db, Job, {"id": uuid4().hex, "run_id": run.id,
                        "task_key": "page:" + source.id + ":" + digest(next_page), "kind": job.kind,
                        "payload": payload}):
                        existing += 1
                elif next_page and page >= source.max_pages:
                    owned.error_code = "source_page_limit"
                for url in originals[:12]:
                    if existing >= config.max_jobs_per_run:
                        break
                    if once(db, Job, {"id": uuid4().hex, "run_id": run.id, "task_key": "fetch:" + digest(url),
                        "kind": "fetch", "payload": {"url": url, "source": source.id}}):
                        existing += 1
            elif job.kind == "fetch" and outcome == "fetched":
                add_candidates(db, run, config, job.payload["source"], [result], now(), window_end=utc(run.created_at))
            elif job.kind == 'fetch' and outcome == 'undated':
                from leads.discovery import remember_date_failure
                add_undated(db,run,config,job.payload['source'],[result])
                remember_date_failure(db,job.payload['url'])
                owned.error_code='publication_date_unverified'
            elif job.kind == "search" and outcome == "discovered":
                from leads.contracts import UndatedListing
                from leads.discovery import record_source
                listings, invalid, *extra = result
                record_source(db,source,'active')
                add_candidates(db, run, config, source.id, [r for r in listings if not isinstance(r,UndatedListing)], now(), window_end=utc(run.created_at))
                add_undated(db,run,config,source.id,[r for r in listings if isinstance(r,UndatedListing)])
                owned.error_code = 'source_page_limit' if extra and extra[0] else ("undated_or_invalid_items" if invalid else None)
            elif candidate is not None:
                stored = db.get(Candidate, candidate.id)
                stored.status = outcome
                if result is not None and job.kind != "review":
                    stored.result, stored.model_id = result.model_dump(), profile.id
                elif job.kind == "review" and result is not None:
                    stored.result = {**stored.result, "_review": result.model_dump(), "_review_model": profile.id}
                if outcome == "awaiting_review":
                    db.add(Job(id=uuid4().hex, run_id=run.id, task_key="review:" + stored.id,
                               kind="review", payload={"candidate": stored.id, "changed": job.payload.get('changed',False), "priority": job.payload.get("priority", 50)}))
                if outcome in {'qualified','reviewed'} and stored.published_at is None:
                    stored.status,outcome='undated','undated'
                if outcome in {"qualified", "reviewed"}:
                    record = db.get(LeadRecord, stored.record_id) if stored.record_id else None
                    if record:
                        stored.published_at = min(utc(stored.published_at), utc(record.first_published_at))
                        stored.expires_at = min(utc(stored.expires_at), deadline(stored.published_at, config))
                    if now() >= utc(stored.expires_at):
                        stored.status = "expired"
                    elif before_database_cutover(stored.published_at):
                        stored.status = 'manual'
                        stored.result = {**stored.result, '_migration_review':True,
                            'reason':'Нужна сверка: публикация появилась до переноса базы; прежний реестр отправок временно недоступен.'}
                    elif record and not record.publication_verified:
                        stored.status = "manual"
                    elif record and (record.owner_id != stored.id or record.status in {"queued", "duplicate"}):
                        stored.status = "duplicate"
                    else:
                        from leads.contracts import Assessment
                        card = Assessment.model_validate({k: v for k, v in stored.result.items() if not k.startswith("_")})
                        # URL-based key persists across requirement changes.
                        queued = False
                        previous_id = None
                        for index, part in enumerate(render(stored, card, config.timezone)):
                            message_id = uuid4().hex
                            inserted = once(db, Outbox, {"id": message_id,
                                "event_key": "lead:" + digest(str(run.chat_id) + stored.url) + f":{index:03d}",
                                "method": "sendMessage", "payload": {"chat_id": run.chat_id,
                                    "text": part, "link_preview_options": {"is_disabled": True}},
                                "expires_at": stored.expires_at, "depends_on": previous_id})
                            if index == 0:
                                queued = inserted
                                if not queued:
                                    break
                            previous_id = message_id
                        stored.status = "queued" if queued else "duplicate"
                if stored.record_id:
                    record = db.get(LeadRecord, stored.record_id)
                    if record.owner_id == stored.id:
                        record.status = stored.status
            owned.status, owned.lease = "done", None
        return outcome
    except Exception as error:
        known = isinstance(error, ExternalError)
        code = error.code if known else "processing_error"
        # No exception messages, source bodies, model replies or keys in logs/HTTP.
        retryable = error.retryable if known else True
        quota_pause = bool(source and ((source.kind=='gemini_search' and code=='http_429') or
            (source.kind=='tavily_links' and code in {'http_429','http_432','http_433'}) or
            (source.kind == 'telegram_api' and code in {'telegram_search_rate_limit','telegram_search_payment_required'})))
        if quota_pause:
            retryable = False
        delay = max(30 * 2 ** (job.attempts - 1), error.retry_after if known else 60)
        with Session(engine) as db, db.begin():
            runtime_lock(db)
            owned = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
            if owned.lease == lease and owned.status == "running":
                if code=='publication_date_unverified' and candidate is not None:
                    stored=db.get(Candidate,candidate.id)
                    stored.published_at=None
                    stored.status='undated'
                    stored.expires_at=utc(stored.created_at)+timedelta(hours=25)
                    owned.status,owned.lease,owned.error_code='done',None,code
                    return 'undated'
                if quota_pause:
                    from leads.discovery import record_source
                    record_source(db, source, 'paused', code, getattr(error,'cooldown_until',now()+timedelta(hours=1)))
                if job.kind == 'fetch' and code == 'publication_date_unverified':
                    from leads.discovery import remember_date_failure
                    remember_date_failure(db, job.payload['url'])
                if job.kind == 'search' and source and source.kind == 'telegram_public' and not retryable:
                    from leads.discovery import record_source
                    record_source(db, source, 'rejected')
                # Missing/configured-down profiles can fail over to another model.
                role = {"assess": "assess", "review": "review", "plan": "plan"}.get(job.kind)
                fallback = role is not None and len(config.models) > 1
                retry = (retryable or fallback) and owned.attempts < MAX_ATTEMPTS
                owned.status, owned.lease, owned.error_code = "pending" if retry else "failed", None, code
                owned.available_at = now() + timedelta(seconds=min(3600, delay))
                if candidate is not None and not retry:
                    stored=db.get(Candidate,candidate.id)
                    stored.status='undated' if stored.published_at is None else 'failed'
                    if stored.published_at is None and not stored.result:
                        stored.result={'reason':'Дата не подтверждена; разбор ИИ недоступен. Проверьте исходник вручную.'}
        return "deferred"


def work(engine, config, *, budget=40, search=None, assess=None):
    if not config.enabled:
        return {"enabled": False, "processed": 0}
    from leads.maintenance import cleanup
    # Retention follows stored runs; executing queued jobs does not require
    # the current destination env to be the same as when they were scheduled.
    cleanup(engine)
    started, processed = monotonic(), 0
    # Only claim work that can fit within the remaining HTTP invocation budget.
    with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
        while processed < config.max_jobs_per_tick and monotonic() - started < max(0, budget - 22):
            claims = []
            for _ in range(min(config.concurrency, config.max_jobs_per_tick - processed)):
                item = claim(engine, config.concurrency)
                if item:
                    claims.append(item)
            if not claims:
                break
            futures = [pool.submit(execute, engine, item, search, assess) for item in claims]
            for future in futures:
                future.result()
                processed += 1
    report_completed(engine)
    return {"enabled": True, "processed": processed}


def report_completed(engine):
    from zoneinfo import ZoneInfo
    with Session(engine) as db, db.begin():
        runtime_lock(db)
        runs = db.scalars(select(SearchRun).where(SearchRun.reported.is_(False)).order_by(SearchRun.created_at).limit(20))
        for run in runs:
            if db.scalar(select(Job.id).where(Job.run_id == run.id, Job.status.in_(["pending", "running"])).limit(1)):
                continue
            config = LeadConfig.model_validate(run.config)
            if config.send_run_reports and now() < utc(run.created_at) + timedelta(hours=2):
                counts = dict(db.execute(select(Candidate.status, func.count()).where(Candidate.run_id == run.id).group_by(Candidate.status)).all())
                failed = db.scalars(select(Job).where(Job.run_id == run.id, Job.status == "failed")).all()
                undated = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id,
                    Job.error_code == 'publication_date_unverified'))
                search_api = sum(job.kind in {'search', 'plan'} and (job.error_code or '').startswith(('http_', 'network_')) for job in failed)
                model_errors = sum(job.kind in {'assess', 'review'} and job.error_code != 'publication_date_unverified' for job in failed)
                access_errors = sum(job.error_code != 'publication_date_unverified' for job in failed) - search_api - model_errors
                paused_count = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id, Job.error_code == 'source_cooldown'))
                recent = dict(db.execute(select(Candidate.status, func.count()).where(Candidate.run_id == run.id,
                    Candidate.published_at >= utc(run.created_at) - timedelta(minutes=30)).group_by(Candidate.status)).all())
                limited = db.scalar(select(func.count()).select_from(Job).where(Job.run_id == run.id, Job.error_code == 'source_page_limit'))
                end = utc(run.created_at).astimezone(ZoneInfo(config.timezone))
                start = end - timedelta(hours=24)
                elapsed=max(0,int((now()-utc(run.created_at)).total_seconds()))
                partial = bool(failed or limited or undated or paused_count)
                useful = sum(counts.get(s,0) for s in ('queued','manual','possible_duplicate','update','undated','prospect'))
                if not config.send_empty_run_reports and not partial and not useful:
                    run.reported = True
                    continue
                title = 'проверка завершена, охват ограничен' if partial else 'проверка завершена'
                text = (f"ZARUKA SEARCH — {title}\nОкно публикаций: {start:%d.%m %H:%M} — {end:%d.%m %H:%M} (UTC+06).\n"
                    f"Начало поиска: {end:%H:%M:%S}. До готовности отчёта: {elapsed//60} мин {elapsed%60:02d} с.\n"
                    f"Новых подтверждённых заказов: {counts.get('queued', 0)}.\n"
                    f"Из них опубликованы за последние 30 минут: {recent.get('queued', 0)}.\n"
                    f"Исключено неподходящих публикаций: {counts.get('rejected', 0)}.\n"
                    f"На ручной проверке: {sum(counts.get(s,0) for s in ('manual','possible_duplicate','update','undated'))} (без подтверждённой даты: {counts.get('undated',0)}). Потенциальных покупателей: {counts.get('prospect', 0)}.\n"
                    f"Страниц без подтверждённой даты: {undated}.\n"
                    f"Не выполнено поисковых API-запросов: {search_api}; разборов ИИ: {model_errors}; других проверок: {access_errors}.\n"
                    f"Достигнут лимит страниц: {limited}.\n"
                    + (f"Поисковых заданий на паузе до восстановления квоты: {paused_count}.\n" if paused_count else "")
                    + ("Нулевой результат не означает отсутствие заказов: часть поиска не выполнена.\n" if partial else "")
                    + "Следующий поиск — в начале следующего часа (:00), Бишкек UTC+06.")
                from leads.links import button
                manual = db.scalars(select(Candidate).where(Candidate.run_id==run.id,
                    Candidate.status.in_(['manual','possible_duplicate','update','undated']), Candidate.expires_at>now())
                    .order_by(Candidate.published_at.desc()).limit(5)).all()
                keyboard = []
                for index, row in enumerate(manual,1):
                    title = plain((row.result or {}).get('title') or row.title)
                    text += f'\n\n{index}. {title[:110]}'
                    keyboard.append([button(f'{index}. {title[:52]}','lead',row.id)])
                keyboard.append([button('Все заявки на проверке','manual'),button('Состояние поиска','search_status')])
                once(db, Outbox, {"id": uuid4().hex, "event_key": "lead-report:" + run.id, "method": "sendMessage",
                    "payload": {"chat_id": run.chat_id, "text": text,
                        "reply_markup": {'inline_keyboard':keyboard}, 'link_preview_options':{'is_disabled':True}},
                    "expires_at": utc(run.created_at) + timedelta(hours=2)})
            run.reported = True


def status(engine):
    with Session(engine) as db:
        from leads.models import SchedulerState
        clock = db.get(SchedulerState, 1)
        scheduler = {key: utc(getattr(clock, key)).isoformat() if getattr(clock, key) else None
            for key in ("next_due", "queued_until", "last_tick", "last_worker")} if clock else None
        jobs = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        candidates = dict(db.execute(select(Candidate.status, func.count()).group_by(Candidate.status)).all())
        failures = dict(db.execute(select(Job.error_code, func.count()).where(Job.status == "failed").group_by(Job.error_code)).all())
        sources = dict(db.execute(select(SourceRecord.status, func.count()).group_by(SourceRecord.status)).all())
        delivery = dict(db.execute(select(Outbox.status, func.count()).where(Outbox.expires_at.is_not(None)).group_by(Outbox.status)).all())
        latest = db.scalar(select(SearchRun).order_by(SearchRun.created_at.desc()).limit(1))
        current_run = {"started_at": utc(latest.created_at).isoformat(),
            "jobs": dict(db.execute(select(Job.status, func.count()).where(Job.run_id == latest.id).group_by(Job.status)).all()),
            "candidates": dict(db.execute(select(Candidate.status, func.count()).where(Candidate.run_id == latest.id).group_by(Candidate.status)).all()),
            "failures": dict(db.execute(select(Job.error_code, func.count()).where(Job.run_id == latest.id, Job.status == 'failed').group_by(Job.error_code)).all())} if latest else None
        cooldowns = [{"error": row.error_code, "retry_at": utc(row.retry_at).isoformat()} for row in db.scalars(
            select(SourceRecord).where(SourceRecord.status == 'paused', SourceRecord.retry_at > now()).limit(100))]
    return {"jobs": jobs, "candidates": candidates, "failures": failures, "sources": sources, "delivery": delivery,
        "scheduler": scheduler, "current_run": current_run, "source_cooldowns": cooldowns}
