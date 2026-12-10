"""Anonymous, read-only official public procurement API; no submissions."""
import json,re
from datetime import timedelta
from urllib.parse import urlencode
from leads.contracts import Listing,plain,strip_html
from leads.network import request_json,ExternalError
from leads.sources import timestamp


def uk_ocds(source,window_end,limit):
 endpoint='https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages'
 query=urlencode({'stages':'tender','limit':100,'updatedFrom':(window_end-timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%S'),
   'updatedTo':window_end.strftime('%Y-%m-%dT%H:%M:%S')})
 data=request_json(endpoint+'?'+query,max_bytes=4_000_000)
 if not isinstance(data,dict) or not isinstance(data.get('releases'),list):raise ExternalError('invalid_public_api_response',False)
 output=[];invalid=0
 for release in data['releases'][:100]:
  tender=release.get('tender') or {};tags=set(release.get('tag') or [])
  # Amendments, awards and completed procedures are not new buyer requests.
  if 'tender' not in tags or 'tenderUpdate' in tags or tender.get('status')!='active':continue
  title=tender.get('title','');description=tender.get('description','')
  code=str((tender.get('classification') or {}).get('id',''))
  if not code.startswith('18') and not re.search(r'\b(clothing|garment|sewing|uniform|workwear|textile|dress|trousers|shirts|knitwear)\b',title+' '+description,re.I):continue
  notice=release.get('id','')
  if not re.fullmatch(r'\d{6}-\d{4}',notice):invalid+=1;continue
  try:published=timestamp(release.get('date'))
  except (ValueError,TypeError,OverflowError):invalid+=1;continue
  content='ТЕНДЕР: '+strip_html(description)+'\nЗаказчик: '+str((release.get('buyer') or {}).get('name','не указан'))
  for key,label in [('value','Стоимость'),('items','Предметы и количества'),('tenderPeriod','Период подачи'),('contractTerms','Условия договора')]:
   if tender.get(key):content+='\n'+label+': '+json.dumps(tender[key],ensure_ascii=False)
  for party in release.get('parties') or []:
   if 'buyer' in (party.get('roles') or []):
    contact=party.get('contactPoint') or {}
    for key in ['name','email','telephone','url']:
     if contact.get(key):content+='\nКонтакт заказчика ('+key+'): '+str(contact[key])
  if not 5<=len(content)<=40000:invalid+=1;continue
  output.append(Listing(url='https://www.find-tender.service.gov.uk/Notice/'+notice,title=plain(title)[:500],content=plain(content),published_at=published))
  if len(output)>=limit:break
 links=data.get('links') or {}
 return output,invalid,bool(links.get('next'))
