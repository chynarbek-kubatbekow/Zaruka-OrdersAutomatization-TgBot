"""Reassess fresh A/B manual cards once under the optional-contact policy."""
import argparse
import json
from datetime import timedelta
from uuid import uuid4
from sqlalchemy import select
from sqlalchemy.orm import Session
from leads.config import load, destination
from leads.models import Candidate, Job, LeadRecord, SearchRun
from leads.pipeline import once, runtime_lock
from orders_sender.db import engine
from orders_sender.models import now


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    count=0
    with Session(engine()) as db, db.begin():
        runtime_lock(db)
        rows=db.scalars(select(Candidate).join(SearchRun,Candidate.run_id==SearchRun.id).where(
            SearchRun.chat_id==destination(load()[0]),Candidate.status=='manual',Candidate.expires_at>now())
            .limit(500)).all()
        for row in rows:
            result=row.result or {}
            if result.get('lead_class') not in {'A','B'} or not result.get('is_customer_order'):
                continue
            if not args.apply:
                count+=1
                continue
            record=db.get(LeadRecord,row.record_id) if row.record_id else None
            if once(db,Job,{'id':uuid4().hex,'run_id':row.run_id,
                'task_key':'optional-contact-v1:'+row.id,'kind':'assess','available_at':now()+timedelta(seconds=60),
                'payload':{'candidate':row.id,'changed':bool(record and record.owner_id!=row.id),'priority':50}}):
                row.status='pending'
                count+=1
    print(json.dumps({'applied':args.apply,'recheck_count':count}))


if __name__=='__main__':
    main()
