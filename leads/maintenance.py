"""Remove stale manual cards from active views, preserving deduplication history."""
from datetime import timedelta
from sqlalchemy import select, update, func, exists, delete, cast, Text
from sqlalchemy.orm import Session
from leads.models import Candidate, Job, LeadRecord, SearchRun
from orders_sender.models import Outbox, now

MANUAL_STATUSES = ('manual', 'possible_duplicate', 'update', 'undated')


def retire_manual(db, chat_id=None, current=None):
    from leads.pipeline import runtime_lock
    runtime_lock(db)
    current = current or now()
    query = select(Candidate.id).join(SearchRun, Candidate.run_id==SearchRun.id)
    if chat_id is not None:
        query = query.where(SearchRun.chat_id==chat_id)
    ids = db.scalars(query.where(Candidate.status.in_(MANUAL_STATUSES),
            func.coalesce(Candidate.published_at,Candidate.created_at) < current-timedelta(hours=25))
        .order_by(Candidate.published_at).limit(500).with_for_update(of=Candidate)).all()
    if not ids:
        return 0
    db.execute(update(Job).where(Job.payload['candidate'].as_string().in_(ids),
        Job.status.in_(['pending','running'])).values(status='done',lease=None,error_code='retention_expired'))
    db.execute(update(LeadRecord).where(LeadRecord.owner_id.in_(ids))
        .values(status='expired'))
    db.execute(update(Candidate).where(Candidate.id.in_(ids)).values(status='expired'))
    return len(ids)


def compact_history(db, current=None):
    """Hourly, bounded housekeeping. Keep identities and uncertain deliveries.

    Job payloads are unnecessary after a reported run; counters/error codes stay.
    Unsuccessful expired cards lose bodies after 48h. Useful cards last 30 days.
    Exact URL/text aliases and outbox event keys are never removed here.
    """
    current = current or now()
    terminal_runs = select(SearchRun.id).where(SearchRun.reported.is_(True),
        SearchRun.created_at < current-timedelta(hours=2),
        ~exists(select(Job.id).where(Job.run_id==SearchRun.id, Job.status.in_(['pending','running']))))
    job_ids = select(Job.id).where(Job.run_id.in_(terminal_runs), Job.status.in_(['done','failed']),
        cast(Job.payload,Text) != '{}').limit(2000)
    jobs = db.execute(update(Job).where(Job.id.in_(job_ids)).values(payload={}),
        execution_options={'synchronize_session':False}).rowcount
    card_ids = select(Candidate.id).where(Candidate.expires_at < current-timedelta(hours=24),
        Candidate.status.in_(['expired','rejected','duplicate','failed']), Candidate.content!='',
        Candidate.run_id.in_(terminal_runs)).limit(1000)
    cards = db.execute(update(Candidate).where(Candidate.id.in_(card_ids))
        .values(content='',result=None),execution_options={'synchronize_session':False}).rowcount
    record_ids = select(LeadRecord.id).where(LeadRecord.created_at < current-timedelta(days=7),
        LeadRecord.normalized_text!='').limit(1000)
    records = db.execute(update(LeadRecord).where(LeadRecord.id.in_(record_ids))
        .values(normalized_text='',contacts=[]),execution_options={'synchronize_session':False}).rowcount
    # Preserve pending/running work and all of its original snapshots.
    old_runs = list(db.scalars(select(SearchRun.id).where(SearchRun.reported.is_(True),
        SearchRun.created_at < current-timedelta(days=30),
        ~exists(select(Job.id).where(Job.run_id==SearchRun.id, Job.status.in_(['pending','running']))))
        .order_by(SearchRun.created_at).limit(10)))
    if old_runs:
        db.execute(delete(Job).where(Job.run_id.in_(old_runs)),execution_options={'synchronize_session':False})
        db.execute(delete(Candidate).where(Candidate.run_id.in_(old_runs)),execution_options={'synchronize_session':False})
        db.execute(delete(SearchRun).where(SearchRun.id.in_(old_runs)),execution_options={'synchronize_session':False})
    delivery_ids = select(Outbox.id).where(Outbox.status.in_(['sent','expired','failed']),
        Outbox.created_at < current-timedelta(days=2), cast(Outbox.payload,Text)!='{}').limit(1000)
    deliveries = db.execute(update(Outbox).where(Outbox.id.in_(delivery_ids)).values(payload={}),
        execution_options={'synchronize_session':False}).rowcount
    return {'job_payloads':jobs,'card_bodies':cards,'record_bodies':records,
        'old_runs':len(old_runs),'delivery_payloads':deliveries}


def cleanup(engine, chat_id=None, current=None):
    with Session(engine) as db, db.begin():
        return retire_manual(db,chat_id,current)
