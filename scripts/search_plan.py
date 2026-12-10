"""Read-only proof of static query selection and complete daily rotation."""
import argparse,json
from datetime import datetime,timedelta,timezone
from pathlib import Path
from leads.config import load
from leads.query_rotation import select_queries


def main():
 parser=argparse.ArgumentParser()
 parser.add_argument('--at')
 parser.add_argument('--output')
 args=parser.parse_args()
 current=datetime.fromisoformat(args.at.replace('Z','+00:00')) if args.at else datetime.now(timezone.utc)
 if current.tzinfo is None:parser.error('Timezone is required')
 config,_=load()
 matrix=json.loads((Path(__file__).resolve().parents[1]/'config/search_matrix.json').read_text(encoding='utf-8'))
 metadata={(r['source'],r['index']):r for r in matrix['rows']}
 profiles=[s for s in config.sources if s.kind=='tavily_links']
 selected=[{'source':s.id,'query_index':index,'query':q,**{k:v for k,v in metadata.get((s.id,index),{}).items() if k in {'product','language','region','intent'}}} for s in profiles for index,q in select_queries(s,current)]
 coverage={s.id:len({i for h in range(24) for i,_ in select_queries(s,current+timedelta(hours=h))}) for s in profiles}
 output={'at':current.isoformat(),'selected':selected,'per_run':len(selected),'max_basic_credits_per_24_runs':len(selected)*24,'coverage_24_hours':coverage,'bank_sizes':{s.id:len(s.queries) for s in profiles}}
 if args.output:Path(args.output).write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 print(json.dumps({'per_run':len(selected),'coverage_24_hours':coverage,'output':args.output}))


if __name__=='__main__':main()
