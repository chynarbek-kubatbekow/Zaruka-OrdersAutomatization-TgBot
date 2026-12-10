"""Re-assess fresh legacy updates that bypassed order classification. No publishing."""
import argparse
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session
from leads.config import load, destination
from leads.models import Candidate, Job, SearchRun
from leads.pipeline import once, runtime_lock
from orders_sender.db import engine
from orders_sender.models import now


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    config, _ = load()
    count = 0
    with Session(engine()) as db, db.begin():
        runtime_lock(db)
        rows = db.scalars(select(Candidate).join(SearchRun, Candidate.run_id==SearchRun.id)
            .where(SearchRun.chat_id==destination(config), Candidate.status=='update',
                Candidate.result.is_(None), Candidate.expires_at>now())).all()
        for row in rows:
            if not args.apply:
                count += 1
                continue
            if once(db,Job,{'id':uuid4().hex,'run_id':row.run_id,'task_key':'classify-update-v1:'+row.id,
                'kind':'assess','available_at':now()+timedelta(seconds=60),
                'payload':{'candidate':row.id,'changed':True,'priority':50}}):
                row.status='pending'
                count += 1
    print(json.dumps({'applied':args.apply,'updates_for_recheck':count}))


if __name__ == '__main__':
    main()
