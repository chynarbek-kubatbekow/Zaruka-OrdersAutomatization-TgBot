"""Read-only evidence from actual persisted production jobs, without secrets."""
import argparse,json
from pathlib import Path
from collections import Counter
from sqlalchemy import select
from sqlalchemy.orm import Session
from leads.config import SourceProfile
from leads.models import SearchRun,Job,Candidate,SourceRecord
from leads.query_rotation import select_queries
from leads.contracts import utc
from leads.discovery import source_id,registry_url
from orders_sender.db import engine
from orders_sender.models import now,Outbox


def main():
 parser=argparse.ArgumentParser()
 parser.add_argument('--run-id')
 parser.add_argument('--output',default='docs/evidence/production-run.json')
 args=parser.parse_args()
 with Session(engine()) as db:
  run=db.get(SearchRun,args.run_id) if args.run_id else db.scalar(select(SearchRun).order_by(SearchRun.created_at.desc()).limit(1))
  if run is None:raise SystemExit('No search run')
  profiles={s['id']:SourceProfile.model_validate(s) for s in run.config['sources']}
  jobs=db.scalars(select(Job).where(Job.run_id==run.id)).all()
  web=[j for j in jobs if j.kind=='search' and profiles.get(j.payload.get('source')) and profiles[j.payload['source']].kind=='tavily_links']
  expected={(s.id,index,text) for s in profiles.values() if s.kind=='tavily_links' for index,text in select_queries(s,utc(run.created_at))}
  actual={(j.payload['source'],j.payload.get('query_index'),j.payload.get('query')) for j in web}
  sources=[]
  for s in profiles.values():
   if s.kind not in {'rss','platform_orders','uk_ocds'}:continue
   rows=[j for j in jobs if j.kind=='search' and j.payload.get('source')==s.id]
   health=db.get(SourceRecord,source_id(registry_url(s)))
   sources.append({'source':s.id,'kind':s.kind,'jobs':[{'status':j.status,'attempts':j.attempts,'error':j.error_code} for j in rows],
      'health':health.status if health else None})
  candidates=db.scalars(select(Candidate).where(Candidate.run_id==run.id)).all()
  report=db.scalar(select(Outbox).where(Outbox.event_key=='lead-report:'+run.id))
  output={'checked_at_utc':now().isoformat(),'run_id':run.id,'start_utc':utc(run.created_at).isoformat(),
   'reported':run.reported,'report_delivery':report.status if report else None,
   'web_query_count':len(web),'rotation_matches_saved_jobs':actual==expected,
   'web_statuses':dict(Counter(j.status for j in web)),
   'web_queries':[{'source':j.payload['source'],'index':j.payload.get('query_index'),'query':j.payload.get('query'),'status':j.status,'error':j.error_code} for j in web],
   'direct_sources':sources,'all_job_statuses':dict(Counter(j.status for j in jobs)),
   'failed_job_errors':dict(Counter(j.kind+':'+str(j.error_code) for j in jobs if j.status=='failed')),
   'candidate_statuses':dict(Counter(c.status for c in candidates))}
 Path(args.output).parent.mkdir(parents=True,exist_ok=True)
 Path(args.output).write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 print(json.dumps({k:v for k,v in output.items() if k!='web_queries'}))


if __name__=='__main__':
 try:main()
 except Exception as error:
  print(json.dumps({'audit_ok':False,'error_type':type(error).__name__}))
  raise SystemExit(1) from None
