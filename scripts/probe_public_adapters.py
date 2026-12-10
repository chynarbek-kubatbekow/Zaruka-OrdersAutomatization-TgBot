"""Live, read-only probes. No Telegram messages, AI calls or invented leads."""
import argparse,json
from datetime import datetime,timezone
from pathlib import Path
from leads.config import load
from leads.contracts import UndatedListing
from leads.crawler import public_page,fetch_listing,UndatedPage,index_links
from leads.platforms import bee_orders
from leads.public_apis import uk_ocds
from leads.sources import search,tavily_links
from leads.query_rotation import select_queries
from leads.network import ExternalError


def main():
 parser=argparse.ArgumentParser()
 parser.add_argument('--output',default='.tools/public-adapter-proof.json')
 parser.add_argument('--probe-search',action='store_true')
 args=parser.parse_args()
 config,_=load();current=datetime.now(timezone.utc)
 results=[]
 for source in config.sources:
  if source.kind not in {'rss','platform_orders','uk_ocds'}:continue
  item={'source':source.id,'kind':source.kind,'url':source.url}
  try:
   if source.kind=='platform_orders':
    canonical,html=public_page(source.url);rows=bee_orders(html,30);invalid=0;limited=False
    original_links=set(index_links(source.url,['/orders/']))
    item['all_original_links_in_public_index']=all(r.url in original_links for r in rows)
   elif source.kind=='uk_ocds':rows,invalid,limited=uk_ocds(source,current,30)
   else:rows,invalid=search(source,'',30);limited=False
   item.update(ok=True,candidates=len(rows),unknown_dates=sum(isinstance(r,UndatedListing) for r in rows),
     fresh_dates=sum(not isinstance(r,UndatedListing) and 0<=(current-r.published_at).total_seconds()<86400 for r in rows),
     malformed=invalid,coverage_limited=limited,example_urls=[r.url for r in rows[:3]])
  except Exception as e:item.update(ok=False,error=e.code if isinstance(e,ExternalError) else type(e).__name__)
  results.append(item)
 try:
  links=index_links('https://sew.ooo/projects/woman',['/projects/woman/'])
  if not links:raise ExternalError('no_public_order_links',False)
  try:row=fetch_listing(links[0])
  except UndatedPage as e:row=e.listing
  results.append({'source':'sew-specific-extractor','ok':True,'url':row.url,'content_chars':len(row.content),
    'unknown_date':isinstance(row,UndatedListing),'supplier_comment_marker_absent':'ЛЮМОС' not in row.content})
 except Exception as e:results.append({'source':'sew-specific-extractor','ok':False,'error':e.code if isinstance(e,ExternalError) else type(e).__name__})
 if args.probe_search:
  for source in [s for s in config.sources if s.id in {'web-dresses','web-knitwear'}]:
   index,query=select_queries(source,current)[0]
   try:
    links=tavily_links(source,query,10)
    results.append({'source':source.id,'kind':'live_search','ok':True,'query_index':index,'query':query,'urls':links})
   except Exception as e:results.append({'source':source.id,'ok':False,'error':e.code if isinstance(e,ExternalError) else type(e).__name__})
 output={'checked_at_utc':current.isoformat(),'results':results}
 Path(args.output).parent.mkdir(parents=True,exist_ok=True)
 Path(args.output).write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 print(json.dumps(output))


if __name__=='__main__':main()
