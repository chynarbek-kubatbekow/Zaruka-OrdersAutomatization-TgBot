"""Public order pages only: no account login, hidden contacts or JS execution."""
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit
from leads.contracts import Listing,UndatedListing,canonical_url,plain,strip_html
from leads.network import ExternalError
from leads.sources import timestamp


class SewOrder(HTMLParser):
 def __init__(self):
  super().__init__();self.depth=0;self.root=None;self.done=False;self.skip=0;self.title_open=False;self.title=[];self.parts=[]
 def handle_starttag(self,tag,attrs):
  attrs=dict(attrs)
  if tag=='div':
   self.depth+=1
   classes=set(attrs.get('class','').split())
   if self.root is None and not self.done and {'tp-block-background-white','tp-padding-large-small','uk-margin-bottom'}<=classes:self.root=self.depth
  if self.root is None:return
  if tag in {'script','style','noscript'}:self.skip+=1
  if tag=='h2':self.title_open=True
  if tag in {'p','br','li'}:self.parts.append('\n')
 def handle_endtag(self,tag):
  if tag=='h2':self.title_open=False
  if tag in {'script','style','noscript'}:self.skip=max(0,self.skip-1)
  if tag=='div':
   if self.root==self.depth:self.root=None;self.done=True
   self.depth=max(0,self.depth-1)
 def handle_data(self,text):
  if self.root is not None and not self.skip:
   if self.title_open:self.title.append(text)
   else:self.parts.append(text)


def sew_listing(url,html):
 parts=urlsplit(url)
 if parts.hostname!='sew.ooo' or not parts.path.startswith('/projects/') or parts.path.count('/')<3:return None
 parser=SewOrder();parser.feed(html)
 title=plain(' '.join(parser.title))
 content=plain(''.join(parser.parts))
 # This separator belongs to the site's registration instructions, not the order.
 content=content.split('________________________________')[0].strip()
 if not title or not 5<=len(content)<=40000:raise ExternalError('platform_layout_changed',False)
 from leads.page_date import PublicationParser,parsed_dates
 dates=PublicationParser(url);dates.feed(html)
 values=parsed_dates(dates)
 if len(values)==1:return Listing(url=url,title=title[:500],content=content,published_at=values.pop())
 return UndatedListing(url=url,title=title[:500],content=content)


class NuxtData(HTMLParser):
 def __init__(self):super().__init__();self.capture=False;self.parts=[]
 def handle_starttag(self,tag,attrs):
  if tag=='script' and dict(attrs).get('id')=='__NUXT_DATA__':self.capture=True
 def handle_endtag(self,tag):
  if tag=='script':self.capture=False
 def handle_data(self,text):
  if self.capture:self.parts.append(text)


def bee_orders(html,limit=30):
 parser=NuxtData();parser.feed(html)
 try:data=json.loads(''.join(parser.parts))
 except (ValueError,TypeError):raise ExternalError('platform_layout_changed',False) from None
 if not isinstance(data,list) or len(data)>20000:raise ExternalError('platform_payload_limit',False)
 def resolve(index,seen=None,depth=0):
  if not isinstance(index,int) or index<0 or index>=len(data) or depth>12:return None
  seen=set() if seen is None else seen
  if index in seen:return None
  seen=seen|{index};value=data[index]
  if isinstance(value,dict):return {k:resolve(v,seen,depth+1) for k,v in value.items()}
  if isinstance(value,list):
   if value and isinstance(value[0],str) and value[0] in {'Reactive','ShallowReactive','Ref','ShallowRef'}:
    return resolve(value[1],seen,depth+1) if len(value)>1 else None
   return [resolve(v,seen,depth+1) for v in value]
  return value
 result=[]
 for item in data:
  if not isinstance(item,dict) or not {'name','description','batch','active_from'}<=item.keys():continue
  order=resolve(item.get('id'));title=resolve(item.get('name'));description=resolve(item.get('description'))
  if not isinstance(order,int) or order<=0 or not isinstance(title,str) or not isinstance(description,str):continue
  content='Содержание: '+strip_html(description)
  for key,label in [('conditions','Условия'),('material','Материал'),('pattern','Лекала'),('batch','Партия'),('price','Цена'),('deadline_at','Срок')]:
   value=resolve(item.get(key))
   if value not in (None,'',[],{}):content+='\n'+label+': '+strip_html(str(value))
  raw_date=resolve(item.get('active_from'))
  if raw_date:content+='\nДата размещения, как указана источником (часовой пояс не подтверждён): '+str(raw_date)
  url=canonical_url('https://bee-online.ru/orders/'+str(order))
  try:published=timestamp(raw_date)
  except (ValueError,TypeError,OverflowError):published=None
  values={'url':url,'title':plain(title)[:500],'content':plain(content)[:40000]}
  # created_at and updated_at are never substituted for original publication.
  result.append(Listing(**values,published_at=published) if published else UndatedListing(**values))
  if len(result)>=limit:break
 if not result:raise ExternalError('platform_layout_changed',False)
 return result
