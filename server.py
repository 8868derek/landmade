#!/usr/bin/env python3
"""LANDMADE catalog. Local by default, optionally shared on the local network."""
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from functools import lru_cache
from pathlib import Path
import sqlite3, json, base64, uuid, mimetypes, zipfile, io, argparse, webbrowser, threading, time
from urllib.parse import urlparse, unquote, parse_qs
from urllib.request import urlopen
from http.cookies import SimpleCookie
import secrets, hashlib, hmac, re, ipaddress, subprocess, os, tempfile, shutil
from image_optimizer import client_variants,load_manifest,queue_images
ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'; UP=DATA/'uploads'; DB=DATA/'catalog.sqlite3'
MAX=90*1024*1024
RESTORE_MAX=1024*1024*1024
RESTORE_EXPANDED_MAX=2*1024*1024*1024
PRIVATE_NETWORKS=tuple(ipaddress.ip_network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
AUTH_FILE=DATA/'auth.json'
SESSIONS={}
SESSION_SECONDS=8*60*60
AUTH_LOCK=threading.Lock()
PASSWORD_GRANTS={}
PASSWORD_GRANT_SECONDS=5*60
INTERNAL_SESSIONS={}
INTERNAL_ATTEMPTS={}
INTERNAL_COOKIE='landmade_internal'
INTERNAL_LOGIN_WINDOW=5*60
INTERNAL_LOGIN_LIMIT=10
PUBLIC_STAGES={'making','listed'}
PRODUCT_MEDIA_FIELDS=('cover','hero','banner','channelBanner','cardImage')

def secret_record(value):
 salt=secrets.token_hex(32)
 return {'salt':salt,'digest':hashlib.pbkdf2_hmac('sha256',value.encode(),bytes.fromhex(salt),200000).hex()}

def secret_matches(value,record):
 if not isinstance(value,str) or len(value)>256 or not record:return False
 digest=hashlib.pbkdf2_hmac('sha256',value.encode(),bytes.fromhex(record['salt']),200000).hex()
 return hmac.compare_digest(digest,record['digest'])

def write_auth(config):
 temporary=None
 try:
  with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=AUTH_FILE.parent,prefix='.auth-',delete=False) as f:
   temporary=Path(f.name);os.chmod(temporary,0o600);json.dump(config,f);f.flush();os.fsync(f.fileno())
  os.replace(temporary,AUTH_FILE)
 finally:
  if temporary and temporary.exists():temporary.unlink()

def local_networks():
 """Discover active physical IPv4 interfaces without contacting another host."""
 result=[]
 output=subprocess.check_output(['/sbin/ifconfig'],text=True)
 for block in re.split(r'\n(?=\S)',output):
  if not re.match(r'en\d+:',block) or 'status: active' not in block:continue
  for address,mask in re.findall(r'\binet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-f]+)',block):
   ip=ipaddress.ip_address(address)
   if not any(ip in network for network in PRIVATE_NETWORKS):continue
   netmask=str(ipaddress.IPv4Address(int(mask,16)))
   result.append((address,ipaddress.ip_network(address+'/'+netmask,strict=False)))
 return result

def allowed_peer(address,lan_enabled=False):
 try:
  ip=ipaddress.ip_address(address)
 except ValueError:return False
 return ip.is_loopback or (lan_enabled and any(ip in network for network in PRIVATE_NETWORKS))

def public_mode():
 return os.environ.get('DEPLOYMENT','').strip().lower()=='public'

def configure_data_dir():
 """Point runtime data at a persistent directory and seed it once from the image."""
 global DATA,UP,DB,AUTH_FILE
 target=Path(os.environ.get('DATA_DIR') or '/data').resolve()
 seed=ROOT/'data'
 target.mkdir(parents=True,exist_ok=True)
 target_db=target/'catalog.sqlite3'
 seed_db=seed/'catalog.sqlite3'
 if target!=seed.resolve() and not target_db.exists() and seed_db.is_file():
  for name in ('uploads','optimized'):
   source=seed/name
   if source.is_dir():shutil.copytree(source,target/name,dirs_exist_ok=True)
  # Publish the database last so an interrupted media copy can be retried.
  with tempfile.NamedTemporaryFile(dir=target,prefix='.seed-',delete=False) as stream:
   snapshot=Path(stream.name)
  try:
   with sqlite3.connect(seed_db.as_uri()+'?mode=ro',uri=True) as source, sqlite3.connect(snapshot) as dest:
    source.backup(dest)
   os.replace(snapshot,target_db)
  finally:
   if snapshot.exists():snapshot.unlink()
 DATA,UP,DB,AUTH_FILE=target,target/'uploads',target/'catalog.sqlite3',target/'auth.json'

def ensure_admin():
 if AUTH_FILE.exists():return
 from initialize_admin import initialize
 password=os.environ.get('ADMIN_PASSWORD','');answer=os.environ.get('ADMIN_ANSWER','')
 if not password or not answer:
  raise SystemExit('公网部署还没有后台密码。请在 Zeabur 设置 ADMIN_PASSWORD 和 ADMIN_ANSWER 后重新部署。')
 try:initialize(AUTH_FILE,password,answer)
 except ValueError as error:raise SystemExit(str(error))
 print('已创建后台密码。登录确认后，请从 Zeabur 删除 ADMIN_PASSWORD 和 ADMIN_ANSWER。',flush=True)

def update_network_access(http,networks):
 http.allowed_hosts={'127.0.0.1','localhost'}|{address for address,_ in networks}
 http.lan_urls=['http://'+address+':'+str(http.server_port) for address,_ in networks]

def write_share_addresses(urls):
 (ROOT/'同事访问地址.txt').write_text('同事浏览（请完整复制 http:// 开头的网址）：\n'+'\n'.join(urls)+'\n\n后台编辑（需管理密码）：\n'+'\n'.join(url+'/#/admin/home' for url in urls)+'\n\n仅本机使用的 127.0.0.1 / localhost 不能发给同事。保持主机开机、联网和网站启动窗口运行。同事的设备能通过内网连到这台电脑，就可以直接浏览。\n',encoding='utf-8')

def refresh_network_loop(http,stop):
 previous=list(getattr(http,'lan_urls',[]))
 while not stop.wait(10):
  try:
   networks=local_networks();update_network_access(http,networks)
   if http.lan_urls!=previous:write_share_addresses(http.lan_urls);previous=list(http.lan_urls);print('局域网地址已更新：'+', '.join(previous),flush=True)
  except (OSError,ValueError) as e:print('网络地址检查失败：'+str(e),flush=True)

def network_info(http):
 return {'lan':getattr(http,'lan_enabled',False),'urls':list(getattr(http,'lan_urls',[]))}

def password_ok(password):
 return secret_matches(password,json.loads(AUTH_FILE.read_text()))

def product_media(product):
 return {path for path in product['images']+[product.get(key) for key in PRODUCT_MEDIA_FIELDS] if path}

def publicly_listed(product):
 # The cover is the same image the storefront uses for its status badge.
 images=product['images']
 cover=product.get('cardImage') or product.get('cover') or (images[0] if images else '')
 return product.get('imageStatuses',{}).get(cover) in PUBLIC_STAGES

def browsing_catalog(catalog,internal=False):
 categories=[category for category in catalog['categories'] if not category.get('hidden',False)]
 category_ids={category['id'] for category in categories}
 products=[]
 for product in catalog['products']:
  available=[category for category in product.get('categories',[product['category']]) if category in category_ids]
  if not product.get('published') or not available or (not internal and not publicly_listed(product)):
   continue
  category=product['category'] if product['category'] in available else available[0]
  products.append(dict(product,categories=available,category=category))
 visible={product['id']:product for product in products}
 visible_media={path for product in products for path in product_media(product)}
 hidden_media={path for product in catalog['products'] for path in product_media(product)}-visible_media
 visible_categories=[]
 for category in categories:
  category=dict(category)
  hero_product=category.get('heroProduct')
  if category.get('hero') in hidden_media or (hero_product and hero_product not in visible):
   category.update(hero='',heroProduct='',heroMode='custom')
  if 'productOrder' in category:
   category['productOrder']=[pid for pid in category['productOrder'] if pid in visible]
  visible_categories.append(category)
 settings=dict(catalog['settings'])
 settings['slides']=[
  slide for slide in settings.get('slides',[])
  if slide.get('product') in visible and slide.get('image') not in hidden_media
 ]
 for key in ('newArrivals','homeCollectionOrder'):
  if key in settings:
   settings[key]=[pid for pid in settings[key] if pid in visible]
 if not internal and catalog['settings'].get('newArrivals') and len(settings['newArrivals'])<3:
  # Keep the manual picks first and preserve an explicitly disabled section.
  arrivals=settings['newArrivals']
  remaining=[product for product in products if product['id'] not in arrivals]
  def uploaded_at(product):
   timestamp=product.get('created')
   return timestamp if isinstance(timestamp,(int,float)) else 0
  remaining.sort(key=uploaded_at,reverse=True)
  arrivals.extend(product['id'] for product in remaining[:3-len(arrivals)])
 return {'categories':visible_categories,'products':products,'settings':settings,'_revision':catalog.get('_revision')}

def public_state(internal=False):
 return browsing_catalog(read_state(),internal)

def catalog_media(catalog):
 media={path for product in catalog['products'] for path in product_media(product)}
 media.update(category['hero'] for category in catalog['categories'] if category.get('hero'))
 media.update(slide['image'] for slide in catalog['settings']['slides'] if slide.get('image'))
 return media

@lru_cache(maxsize=8)
def browsing_media(body,internal,data,manifest_revision):
 # Changing the catalog or optimized manifest invalidates the allowed paths.
 sources=catalog_media(browsing_catalog(json.loads(body),internal))
 manifest,_=load_manifest(data)
 variants={
  variant['url'] for source in sources
  for variant in manifest.get(source,{}).get('variants',{}).values()
 }
 return frozenset(sources | variants)


def client_state(admin=False,internal=False):
 state=read_state() if admin else public_state(internal)
 state['mediaVariants'],state['_mediaRevision']=client_variants(state,DATA)
 if not admin:
  sources=catalog_media(state)
  state['mediaVariants']={source:value for source,value in state['mediaVariants'].items() if source in sources}
  state['_internal']=internal
 return state

def read_catalog_body():
 with sqlite3.connect(DB) as db:
  return db.execute('SELECT body FROM catalog WHERE id=1').fetchone()[0]

def read_state():
 body=read_catalog_body()
 state=json.loads(body);state['_revision']=hashlib.sha256(body.encode()).hexdigest();return state

@lru_cache(maxsize=1)
def default_about():
 return json.loads((ROOT/'static/about/content.json').read_text(encoding='utf-8'))

def validate_about(about):
 def text(value,limit,required=True):
  return isinstance(value,str) and len(value)<=limit and (not required or bool(value.strip()))
 if not isinstance(about,dict):raise ValueError('关于我们设置不正确')
 for key in ('brand','assets'):
  section=about.get(key)
  if not isinstance(section,dict) or not text(section.get('title'),40) or not text(section.get('subtitle'),80,False):
   raise ValueError('请填写两个频道的名称，名称最多 40 字，副标题最多 80 字')
 paragraphs=about['brand'].get('paragraphs')
 if not isinstance(paragraphs,list) or len(paragraphs)>30 or any(not text(p,1500) for p in paragraphs):
  raise ValueError('品牌介绍最多 30 个段落，每段最多 1500 字')
 items=about['assets'].get('items')
 if not isinstance(items,list) or len(items)>50 or any(
  not isinstance(item,dict) or not text(item.get('title'),40) or not text(item.get('description'),1000)
  for item in items
 ):
  raise ValueError('独家资产最多 50 项，每项需填写名称和说明')

def validate(s):
 if not isinstance(s,dict) or not isinstance(s.get('products'),list) or not isinstance(s.get('categories'),list) or not isinstance(s.get('settings'),dict):raise ValueError('数据结构不完整')
 if 'about' in s['settings']:validate_about(s['settings']['about'])
 ids=[c.get('id') for c in s['categories']]
 if len(ids)!=len(set(ids)) or not ids:raise ValueError('分类编号重复或为空')
 pids=[p.get('id') for p in s['products']]
 if len(pids)!=len(set(pids)) or not all(isinstance(i,str) and i for i in ids+pids):raise ValueError('产品编号不正确')
 for key,limit in [('newArrivals',3),('homeCollectionOrder',10000)]:
  if key in s['settings']:
   values=s['settings'][key]
   if not isinstance(values,list) or len(values)>limit or any(not isinstance(v,str) or not v for v in values) or len(values)!=len(set(values)):raise ValueError('推荐或排序设置不正确')
 def image(path):
  if not isinstance(path,str) or not path.startswith(('/assets/','/uploads/')) or '..' in path or '?' in path:raise ValueError('图片路径不正确')
 for p in s['products']:
  if p.get('category') not in ids or not p.get('en','').strip() or not isinstance(p.get('images'),list):raise ValueError('请填写产品英文名称、分类和组图')
  if 'categories' in p and (not isinstance(p['categories'],list) or not p['categories'] or any(c not in ids for c in p['categories']) or p['category'] not in p['categories']):raise ValueError('产品分类不正确')
  for f in p['images']:image(f)
  statuses=p.get('imageStatuses',{})
  if not isinstance(statuses,dict) or any(k not in p['images'] or v not in ('design','making','listed') for k,v in statuses.items()):raise ValueError('图片状态不正确，请选择完成设计、制作中或已上架')
  names=p.get('mediaNames',{})
  if not isinstance(names,dict) or any(k not in p['images'] or not isinstance(v,str) or len(v)>120 for k,v in names.items()):raise ValueError('图片名称不正确')
  for k in ('cover','hero','banner','channelBanner','cardImage'):
   if p.get(k):image(p[k])
  if p.get('cover') and p['cover'] not in p['images']:raise ValueError('封面必须属于产品组图')
  if p.get('hero') and p['hero'] not in p['images']:raise ValueError('顶部大图必须属于产品组图')
  if p.get('cardImage') and p['cardImage'] not in p['images']:raise ValueError('推荐展示图必须属于产品组图')
 for c in s['categories']:
  if not c.get('zh','').strip() or not c.get('en','').strip():raise ValueError('请填写导航中英文文案')
  if 'hidden' in c and not isinstance(c['hidden'],bool):raise ValueError('频道显示状态不正确')
  if 'productOrder' in c:
   order=c['productOrder']
   if not isinstance(order,list) or len(order)>10000 or any(not isinstance(v,str) or not v for v in order) or len(order)!=len(set(order)):raise ValueError('频道产品排序设置不正确')
  if c.get('hero'):image(c['hero'])
 for slide in s['settings'].get('slides',[]):
  image(slide.get('image',''))
  if slide.get('product') not in pids:raise ValueError('轮播跳转产品不存在')
 return s
def sync_product_images(s,previous):
 """Resolve product-backed images once, for all three administration screens."""
 products={p['id']:p for p in s['products']}
 old_products={p['id']:p for p in previous.get('products',[])}
 def source(p,channel=False):
  return (p.get('channelBanner') if channel else '') or p.get('banner') or p.get('hero') or p.get('cover') or ''
 for p in products.values():
  old=old_products.get(p['id'],{})
  # Freeze legacy shared channel images before a homepage-only edit.
  if 'channelBanner' not in p and old:p['channelBanner']=source(old,True)
  if p.get('bannerSource') in ('hero','cover'):p['banner']=p.get(p['bannerSource'],'') or source(p)
 old_slides=previous.get('settings',{}).get('slides',[])
 for slide in s['settings'].get('slides',[]):
  p=products.get(slide.get('product'))
  if not p or slide.get('imageMode')=='custom':continue
  old=old_products.get(p['id'],{})
  old_slide=next((a for a in old_slides if a.get('product')==p['id'] and a.get('image')==slide.get('image')),None)
  linked=slide.get('imageMode')=='product' or (p.get('banner') and slide.get('image')==p['banner']) or (old_slide and slide.get('image')==source(old))
  if linked and source(p):slide['image']=source(p);slide['imageMode']='product'
 old_channels={c['id']:c for c in previous.get('categories',[])}
 for c in s['categories']:
  p=products.get(c.get('heroProduct'))
  if not p:continue
  old_c=old_channels.get(c['id'],{});old_p=old_products.get(p['id'],{})
  linked=c.get('heroMode') in ('shared','product') or (old_c.get('heroProduct')==p['id'] and c.get('hero')==old_c.get('hero')==source(old_p,True))
  if linked:
   if c['id'] not in p.get('categories',[p.get('category')]):c.update(hero='',heroProduct='',heroMode='custom')
   elif source(p,True):c.update(hero=source(p,True),heroMode='shared')
 return s

def save_state(s,require_revision=False):
 validate(s)
 clean=dict(s);expected=clean.pop('_revision',None);clean.pop('mediaVariants',None);clean.pop('_mediaRevision',None);clean.pop('_internal',None)
 with sqlite3.connect(DB) as db:
  db.execute('BEGIN IMMEDIATE')
  current=db.execute('SELECT body FROM catalog WHERE id=1').fetchone()[0]
  if require_revision and expected!=hashlib.sha256(current.encode()).hexdigest():raise StaleCatalogError('产品资料已在其他页面更新。请先刷新本页，再重新编辑保存，避免覆盖新上传的产品。')
  if require_revision:sync_product_images(clean,json.loads(current));validate(clean)
  body=json.dumps(clean,ensure_ascii=False);db.execute('UPDATE catalog SET body=? WHERE id=1',(body,))
 return hashlib.sha256(body.encode()).hexdigest()
class StaleCatalogError(Exception):pass
def image_ext(raw):
 if raw.startswith(b'\x89PNG\r\n\x1a\n'):return 'png'
 if raw.startswith(b'\xff\xd8\xff'):return 'jpg'
 if raw[:6] in (b'GIF87a',b'GIF89a'):return 'gif'
 if raw.startswith(b'RIFF') and raw[8:12]==b'WEBP':return 'webp'
 if len(raw)>=24 and raw[4:8]==b'ftyp':
  size=int.from_bytes(raw[:4],'big')
  brands=[raw[8:12]]+[raw[i:i+4] for i in range(16,min(size,len(raw)),4)]
  if 16<=size<=len(raw) and any(b in (b'isom',b'iso2',b'mp41',b'mp42',b'avc1',b'M4V ') for b in brands):return 'mp4'
 raise ValueError('仅支持 PNG、JPG、WebP、GIF 图片和 MP4 视频')
def restore_backup(source):
 with zipfile.ZipFile(source) as z,tempfile.TemporaryDirectory(prefix='landmade-restore-') as temp:
  items=z.infolist();names=[i.filename for i in items]
  if len(names)!=len(set(names)) or len(items)>10000:raise ValueError('备份含重复或过多文件')
  if sum(i.file_size for i in items)>RESTORE_EXPANDED_MAX:raise ValueError('备份解压后最大 2GB')
  if z.getinfo('catalog.json').file_size>MAX:raise ValueError('产品资料过大')
  state=validate(json.loads(z.read('catalog.json')));pending=[]
  for item in items:
   if item.filename=='catalog.json':continue
   p=Path(item.filename)
   if len(p.parts)!=2 or p.parts[0]!='uploads' or p.name in ('.','..') or '\\' in item.filename:raise ValueError('备份含不允许的文件路径')
   staged=Path(temp)/p.name
   with z.open(item) as src,staged.open('wb') as dest:shutil.copyfileobj(src,dest,65536)
   with staged.open('rb') as f:image_ext(f.read(4096))
   dest=UP/p.name
   if dest.exists():
    def digest(path):
     h=hashlib.sha256()
     with path.open('rb') as f:
      for chunk in iter(lambda:f.read(65536),b''):h.update(chunk)
     return h.digest()
    if digest(dest)!=digest(staged):raise ValueError('备份图片存在同名冲突，请使用原始备份')
   pending.append((dest,staged))
  available={'/uploads/'+d.name for d,_ in pending}|{'/uploads/'+p.name for p in UP.iterdir() if p.is_file()}
  paths=[]
  for p in state['products']:paths+=p['images']+[p.get(k,'') for k in ('cover','hero','banner','channelBanner','cardImage')]
  paths += [c.get('hero','') for c in state['categories']]+[s['image'] for s in state['settings'].get('slides',[])]
  if any(p.startswith('/uploads/') and p not in available for p in paths):raise ValueError('备份缺少图片文件')
  snapshot=DATA/('before-restore-'+time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:6]+'.json');snapshot.write_text(json.dumps(read_state(),ensure_ascii=False))
  for dest,staged in pending:
   if not dest.exists():shutil.copyfile(staged,dest)
  save_state(state)

class Handler(BaseHTTPRequestHandler):
 def parsed_host(self):
  try:
   url=urlparse('http://'+self.headers.get('Host',''))
   url.port
  except ValueError:return None
  if url.username or url.password or url.path or url.query or url.fragment or not url.hostname:return None
  return url
 def valid_host(self):
  if getattr(self.server,'public',False):return self.public_host_ok()
  hosts=getattr(self.server,'allowed_hosts',{'127.0.0.1','localhost'})
  url=self.parsed_host()
  return bool(url) and url.hostname in hosts and url.port==self.server.server_port
 def public_host_ok(self):
  url=self.parsed_host()
  if not url or url.port not in (None,443,self.server.server_port):return False
  host=url.hostname.lower().rstrip('.')
  if host in ('127.0.0.1','localhost') or host.endswith('.zeabur.app'):return True
  return host in getattr(self.server,'extra_hosts',())
 def request_scheme(self):
  if not getattr(self.server,'public',False):return 'http'
  proto=self.headers.get('X-Forwarded-Proto','').split(',')[0].strip().lower()
  if proto in ('https','http'):return proto
  url=self.parsed_host()
  if url and url.hostname.lower().rstrip('.').endswith('.zeabur.app'):return 'https'
  return 'http'
 def origin_ok(self):
  origin=self.headers.get('Origin')
  if not getattr(self.server,'public',False):return not origin or origin=='http://'+self.headers.get('Host','')
  url=self.parsed_host()
  if not url or not origin:return False
  scheme=self.request_scheme()
  expected=scheme+'://'+url.hostname.lower().rstrip('.')
  # Zeabur's reverse proxy can forward the app's port in Host.
  return origin==expected or (url.port is not None and origin==expected+':'+str(url.port))
 def session_cookie(self,token='',clear=False,name='landmade_session'):
  parts=[name+'='+token,'HttpOnly','SameSite=Strict','Path=/']
  if clear:parts.append('Max-Age=0')
  if getattr(self.server,'public',False) and self.request_scheme()=='https':parts.append('Secure')
  return '; '.join(parts)
 def valid_client(self):
  if getattr(self.server,'public',False):return True
  return allowed_peer(self.client_address[0],getattr(self.server,'lan_enabled',False))
 def deny_access(self):
  if not self.valid_client():
   message='此网站仅供本机和已开启共享的内网访问。'
  else:
   message='访问地址不正确或已过期，请向管理员获取最新地址。'
  return self.respond(403,{'error':message})
 def do_HEAD(self):self.do_GET()
 def session_token(self,name='landmade_session'):
  try:
   cookie=SimpleCookie();cookie.load(self.headers.get('Cookie',''));return cookie[name].value if name in cookie else ''
  except Exception:return ''
 def logged_in(self):
  token=self.session_token()
  with AUTH_LOCK:
   now=time.monotonic()
   for key in list(SESSIONS):
    if SESSIONS[key]<=now:SESSIONS.pop(key,None);PASSWORD_GRANTS.pop(key,None)
   return token in SESSIONS
 def password_access(self):
  with AUTH_LOCK:return self.session_token() in SESSIONS and PASSWORD_GRANTS.get(self.session_token(),0)>time.monotonic()

 def internal_logged_in(self):
  token=self.session_token(INTERNAL_COOKIE)
  if not token:return False
  with AUTH_LOCK:
   if INTERNAL_SESSIONS.get(token,0)>time.monotonic():return True
   INTERNAL_SESSIONS.pop(token,None)
   return False

 def internal_cookie(self,token=''):
  return self.session_cookie(token,clear=not token,name=INTERNAL_COOKIE)

 def internal_login(self,body):
  password=body.get('password') if isinstance(body,dict) else None
  if not isinstance(password,str) or not 1<=len(password)<=128:
   return self.respond(400,{'error':'请输入内部浏览密码'})
  peer=self.client_address[0]
  with AUTH_LOCK:
   record=json.loads(AUTH_FILE.read_text()).get('internalBrowsing') if AUTH_FILE.is_file() else None
   if record:
    now=time.monotonic()
    for ip,(end,_) in list(INTERNAL_ATTEMPTS.items()):
     if end<=now:del INTERNAL_ATTEMPTS[ip]
    end,count=INTERNAL_ATTEMPTS.get(peer,(now+INTERNAL_LOGIN_WINDOW,0))
    if count<INTERNAL_LOGIN_LIMIT:INTERNAL_ATTEMPTS[peer]=(end,count+1)
  if not record:return self.respond(403,{'error':'内部浏览密码尚未设置，请联系管理员'})
  if count>=INTERNAL_LOGIN_LIMIT:
   return self.respond(429,{'error':'尝试次数过多，请稍后再试'},extra={'Retry-After':str(max(1,int(end-now)+1))})
  if not secret_matches(password,record):
   return self.respond(401,{'error':'内部浏览密码不正确'})
  with AUTH_LOCK:
   # Reject a login if the password was replaced during verification.
   current=json.loads(AUTH_FILE.read_text()).get('internalBrowsing')
   token=''
   if current==record:
    now=time.monotonic()
    for key,expiry in list(INTERNAL_SESSIONS.items()):
     if expiry<=now:del INTERNAL_SESSIONS[key]
    INTERNAL_SESSIONS.pop(self.session_token(INTERNAL_COOKIE),None)
    INTERNAL_ATTEMPTS.pop(peer,None)
    token=secrets.token_urlsafe(32)
    INTERNAL_SESSIONS[token]=now+SESSION_SECONDS
  if not token:return self.respond(401,{'error':'内部浏览密码已更新，请重试'})
  return self.respond(200,{'ok':True},extra={'Set-Cookie':self.internal_cookie(token)})

 def set_internal_password(self,body):
  password=body.get('newPassword') if isinstance(body,dict) else None
  if not isinstance(password,str) or not 6<=len(password)<=128 or not password.strip():
   raise ValueError('内部浏览密码须为 6–128 个字符')
  if password!=body.get('confirmPassword'):
   raise ValueError('两次输入的密码不一致')
  record=secret_record(password)
  with AUTH_LOCK:
   if SESSIONS.get(self.session_token(),0)<=time.monotonic():
    return self.respond(401,{'error':'请重新登录管理后台'})
   config=json.loads(AUTH_FILE.read_text())
   if secret_matches(password,config):
    raise ValueError('内部浏览密码请与后台管理密码分开设置')
   config['internalBrowsing']=record
   write_auth(config)
   INTERNAL_SESSIONS.clear()
   INTERNAL_ATTEMPTS.clear()
  return self.respond(200,{'configured':True},extra={'Set-Cookie':self.internal_cookie()})

 def media_cache_policy(self,path):
  if self.logged_in():return 'private, no-store'
  body=read_catalog_body()
  _,stamp=load_manifest(DATA)
  if path in browsing_media(body,False,DATA,stamp):return 'private, no-cache'
  if self.internal_logged_in() and path in browsing_media(body,True,DATA,stamp):return 'private, no-store'
  return None

 def respond(self,code,body,kind='application/json; charset=utf-8',extra=None):
  if isinstance(body,(dict,list)):body=json.dumps(body,ensure_ascii=False).encode()
  if isinstance(body,str):body=body.encode()
  self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(body)));self.send_header('X-Content-Type-Options','nosniff');self.send_header('Cache-Control','no-store' if 'json' in kind or 'html' in kind or 'zip' in kind else 'public, max-age=3600')
  for k,v in (extra or {}).items():self.send_header(k,v)
  self.end_headers()
  if self.command!='HEAD':
   try:self.wfile.write(body)
   except (BrokenPipeError,ConnectionResetError):pass
 def do_GET(self):
  if not self.valid_host() or not self.valid_client():return self.deny_access()
  path=unquote(urlparse(self.path).path)
  if path=='/api/about':
   about=read_state()['settings'].get('about')
   return self.respond(200,default_about() if about is None else about)
  if path=='/about':
   self.send_response(308);self.send_header('Location','/about/');self.end_headers()
   return
  if path=='/api/network':return self.respond(200,network_info(self.server))
  if path=='/api/revision':
   admin=parse_qs(urlparse(self.path).query).get('admin')==['1']
   if admin and not self.logged_in():return self.respond(401,{'error':'请先登录管理后台'})
   revision=hashlib.sha256(read_catalog_body().encode()).hexdigest()
   return self.respond(200,{'revision':revision,'mediaRevision':load_manifest(DATA)[1],'internal':not admin and self.internal_logged_in()})
  if path=='/api/auth/session':return self.respond(200,{'authenticated':self.logged_in()})
  if path=='/api/auth/internal/settings':
   if not self.logged_in():return self.respond(401,{'error':'请先登录管理后台'})
   configured=bool(json.loads(AUTH_FILE.read_text()).get('internalBrowsing'))
   return self.respond(200,{'configured':configured})
  if path=='/api/auth/password/access':
   if not self.logged_in():return self.respond(401,{'error':'请先登录管理后台'})
   return self.respond(200,{'allowed':self.password_access()})
  if path=='/api/state':
   admin=parse_qs(urlparse(self.path).query).get('admin')==['1']
   if admin and not self.logged_in():return self.respond(401,{'error':'请先登录管理后台'})
   return self.respond(200,client_state(admin,not admin and self.internal_logged_in()),extra={'Vary':'Cookie'})
  if path=='/api/backup':
   if not self.logged_in():return self.respond(401,{'error':'请先登录管理后台'})
   with tempfile.TemporaryDirectory(prefix='landmade-backup-') as folder:
    backup=Path(folder)/'backup.zip'
    with zipfile.ZipFile(backup,'w',zipfile.ZIP_DEFLATED) as z:
     z.writestr('catalog.json',json.dumps(read_state(),ensure_ascii=False))
     for f in UP.iterdir():
      if f.is_file():z.write(f,'uploads/'+f.name)
    return self.stream_file(backup,'application/zip',download='landmade-backup-'+time.strftime('%Y%m%d-%H%M%S')+'.zip')
  if path.startswith('/optimized/'):
   base=DATA/'optimized';prefix='/optimized/';rel=path[len(prefix):]
   if not rel.endswith('.webp'):return self.respond(404,{'error':'文件不存在'})
  elif path.startswith('/uploads/'):
   base=UP;prefix='/uploads/';rel=path[len(prefix):]
  else:
   base=ROOT/'static';prefix='/'
   rel='about/index.html' if path=='/about/' else 'index.html' if path in ('/','/admin','/admin/') else path.lstrip('/')
  if '\x00' in rel:
   return self.respond(404,{'error':'文件不存在'})
  f=(base/rel).resolve()
  if not f.is_relative_to(base.resolve()) or not f.is_file():return self.respond(404,{'error':'文件不存在'})
  resource=prefix+f.relative_to(base.resolve()).as_posix()
  cache=None
  if resource not in ('/index.html','/app.js','/style.css','/assets/logo.png') and not resource.startswith('/about/'):
   cache=self.media_cache_policy(resource)
   if cache is None:return self.respond(404,{'error':'文件不存在'})
  return self.stream_file(f,mimetypes.guess_type(str(f))[0] or 'application/octet-stream',cache=cache)
 def stream_file(self,f,kind,download=None,cache=None):
  stat=f.stat();size=stat.st_size;start=0;end=size-1;partial=False
  etag='"'+str(stat.st_mtime_ns)+'-'+str(size)+'"'
  extra={'X-Content-Type-Options':'nosniff','Cache-Control':'no-store' if download or 'html' in kind else 'public, max-age=3600','ETag':etag}
  if cache:extra.update({'Cache-Control':cache,'Vary':'Cookie'})
  if download:extra['Content-Disposition']='attachment; filename="'+download+'"'
  elif self.headers.get('If-None-Match')==etag and 'html' not in kind and cache!='private, no-store':
   self.send_response(304)
   for k,v in extra.items():self.send_header(k,v)
   self.end_headers();return
  value=self.headers.get('Range') if kind=='video/mp4' and self.command!='HEAD' else None
  if value:
   m=re.fullmatch(r'bytes=(\d*)-(\d*)',value)
   if not m or not any(m.groups()):return self.respond(416,b'',kind,{'Content-Range':f'bytes */{size}'})
   a,b=m.groups()
   if a:start=int(a);end=min(int(b),end) if b else end
   else:start=max(0,size-int(b))
   if start>=size or end<start:return self.respond(416,b'',kind,{'Content-Range':f'bytes */{size}'})
   partial=True
  self.send_response(206 if partial else 200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(max(0,end-start+1)))
  if kind=='video/mp4':self.send_header('Accept-Ranges','bytes')
  if partial:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
  for k,v in extra.items():self.send_header(k,v)
  self.end_headers()
  if self.command=='HEAD':return
  try:
   with f.open('rb') as stream:
    stream.seek(start);remaining=end-start+1
    while remaining:
     chunk=stream.read(min(65536,remaining))
     if not chunk:break
     self.wfile.write(chunk);remaining-=len(chunk)
  except (BrokenPipeError,ConnectionResetError):pass
 def do_POST(self):
  if not self.valid_host() or not self.valid_client() or self.headers.get('X-Landmade')!='local' or not self.origin_ok():return self.respond(403,{'error':'请求来源不正确'})
  path=urlparse(self.path).path
  open_auth=('/api/auth/login','/api/auth/logout','/api/auth/internal/login','/api/auth/internal/logout')
  if path not in open_auth and not self.logged_in():return self.respond(401,{'error':'请先登录管理后台，或登录已过期；重新登录后再保存'})
  try:
   size=int(self.headers.get('Content-Length','0'))
   if path=='/api/restore/file':
    if size<=0 or size>RESTORE_MAX:raise ValueError('备份 ZIP 最大 1GB')
    with tempfile.TemporaryFile() as uploaded:
     remaining=size
     while remaining:
      chunk=self.rfile.read(min(65536,remaining))
      if not chunk:raise ValueError('备份上传中断，请重试')
      uploaded.write(chunk);remaining-=len(chunk)
     uploaded.seek(0);restore_backup(uploaded)
    if getattr(self.server,'optimize_uploads',False):queue_images(UP.iterdir(),DATA)
    return self.respond(200,{'ok':True})
   if size<=0 or size>MAX:raise ValueError('请求过大，单次上传请小于 60MB')
   body=json.loads(self.rfile.read(size))
   if path=='/api/auth/internal/login':return self.internal_login(body)
   if path=='/api/auth/internal/logout':
    with AUTH_LOCK:INTERNAL_SESSIONS.pop(self.session_token(INTERNAL_COOKIE),None)
    return self.respond(200,{'ok':True},extra={'Set-Cookie':self.internal_cookie()})
   if path=='/api/auth/internal/settings':return self.set_internal_password(body)
   if path=='/api/auth/login':
    if not isinstance(body,dict) or not password_ok(body.get('password')):return self.respond(401,{'error':'密码不正确，请重试'})
    token=secrets.token_urlsafe(32)
    with AUTH_LOCK:SESSIONS[token]=time.monotonic()+SESSION_SECONDS
    return self.respond(200,{'ok':True},extra={'Set-Cookie':self.session_cookie(token)})
   if path=='/api/auth/logout':
    with AUTH_LOCK:SESSIONS.pop(self.session_token(),None);PASSWORD_GRANTS.pop(self.session_token(),None)
    return self.respond(200,{'ok':True},extra={'Set-Cookie':self.session_cookie(clear=True)})
   if path=='/api/auth/password/verify':
    config=json.loads(AUTH_FILE.read_text());token=self.session_token()
    if not secret_matches(body.get('answer'),config.get('verification')):
     with AUTH_LOCK:PASSWORD_GRANTS.pop(token,None)
     return self.respond(403,{'error':'验证密码不正确，请根据提示重新输入'})
    with AUTH_LOCK:PASSWORD_GRANTS[token]=time.monotonic()+PASSWORD_GRANT_SECONDS
    return self.respond(200,{'ok':True})
   if path=='/api/auth/password/change':
    if not self.password_access():return self.respond(403,{'error':'请先完成“我是谁”验证，验证有效期为5分钟'})
    new_password=body.get('newPassword');confirmation=body.get('confirmPassword')
    if not isinstance(new_password,str) or not 6<=len(new_password)<=128:raise ValueError('新密码请使用6–128个字符')
    if new_password!=confirmation:raise ValueError('两次输入的新密码不一致')
    token=self.session_token()
    with AUTH_LOCK:
     if token not in SESSIONS or PASSWORD_GRANTS.get(token,0)<=time.monotonic():return self.respond(403,{'error':'验证已过期，请重新验证'})
     config=json.loads(AUTH_FILE.read_text())
     if secret_matches(new_password,config.get('internalBrowsing')):raise ValueError('后台管理密码请与内部浏览密码分开设置')
     config.update(secret_record(new_password));write_auth(config)
     SESSIONS.clear();PASSWORD_GRANTS.clear()
    return self.respond(200,{'ok':True},extra={'Set-Cookie':self.session_cookie(clear=True)})
   if path=='/api/state':
    revision=save_state(body,require_revision=True)
    return self.respond(200,{'ok':True,'revision':revision,'state':client_state(True)})
   if path=='/api/upload':
    files=body.get('files',[])
    if not files or len(files)>100:raise ValueError('每次请选择 1–100 个图片或视频')
    pending=[]
    for f in files:
     raw=base64.b64decode(f['data'].split(',')[-1],validate=True)
     ext=image_ext(raw)
     if len(raw)>(60 if ext=='mp4' else 20)*1024*1024:raise ValueError('图片最大 20MB，MP4 视频最大 60MB')
     name=uuid.uuid4().hex+'.'+ext;pending.append((name,raw))
    for name,raw in pending:(UP/name).write_bytes(raw)
    if getattr(self.server,'optimize_uploads',False):queue_images([UP/name for name,_ in pending],DATA)
    return self.respond(200,{'images':['/uploads/'+n for n,_ in pending]})
   if path=='/api/restore':
    raw=base64.b64decode(body['data'].split(',')[-1],validate=True)
    restore_backup(io.BytesIO(raw))
    return self.respond(200,{'ok':True})
   self.respond(404,{'error':'接口不存在'})
  except StaleCatalogError as e:return self.respond(409,{'error':str(e)})
  except (ValueError,KeyError,TypeError,zipfile.BadZipFile) as e:self.respond(400,{'error':str(e)})
  except Exception as e:
   print('Request failed:',repr(e));self.respond(500,{'error':'保存失败，请检查本地磁盘或稍后重试'})
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--port',type=int,default=8765);p.add_argument('--open',action='store_true');p.add_argument('--lan',action='store_true',help='Share on active private local networks');args=p.parse_args()
 public=public_mode()
 if public:
  configure_data_dir()
  args.port=int(os.environ.get('PORT') or '8080')
 UP.mkdir(parents=True,exist_ok=True)
 if not DB.exists():raise SystemExit('缺少数据库，请确认交接包中的 data/catalog.sqlite3 或挂载的数据卷。')
 if public:ensure_admin()
 networks=[] if public or not args.lan else local_networks()
 if args.lan and not public and not networks:raise SystemExit('未找到可用的局域网，请先连接公司 Wi-Fi 或有线网络后重试。')
 try:server=ThreadingHTTPServer(('0.0.0.0' if args.lan or public else '127.0.0.1',args.port),Handler)
 except PermissionError:raise SystemExit('系统未允许启动本地服务。请在终端直接运行启动网站.command。')
 except OSError:
  if public:raise SystemExit('服务端口无法监听')
  address='http://127.0.0.1:'+str(args.port)
  try:
   with urlopen(address+'/api/state',timeout=3) as response:existing=json.load(response)
   if not isinstance(existing,dict) or not all(k in existing for k in ('products','categories','settings')):raise ValueError('unexpected service')
   if args.lan:
    with urlopen(address+'/api/network',timeout=3) as response:sharing=json.load(response)
    if not sharing.get('lan'):raise SystemExit('当前网站仍是仅本机模式。请先关闭原服务窗口，再双击启动网站.command。')
  except Exception:raise SystemExit('端口被其他程序占用，暂时无法启动网站。')
  print('LANDMADE 已在运行，打开网站：'+address,flush=True)
  if args.open:webbrowser.open(address)
  raise SystemExit(0)
 server.lan_enabled=args.lan and not public;server.public=public;server.optimize_uploads=True
 server.extra_hosts=tuple(item.strip().lower().rstrip('.') for item in os.environ.get('ALLOWED_HOSTS','').split(',') if item.strip())
 update_network_access(server,networks)
 queue_images(UP.iterdir(),DATA)
 network_stop=threading.Event()
 if server.lan_enabled:threading.Thread(target=refresh_network_loop,args=(server,network_stop),daemon=True).start()
 if public:
  print('LANDMADE 公网服务：0.0.0.0:'+str(args.port),flush=True)
  print('数据目录：'+str(DATA),flush=True)
  print('使用 Zeabur 分配的 *.zeabur.app 域名即可，无需另外配置网址。',flush=True)
 else:
  print('LANDMADE 本地网站：http://127.0.0.1:'+str(args.port),flush=True)
  print('后台管理：http://127.0.0.1:'+str(args.port)+'/admin',flush=True)
  for address in server.lan_urls:print('同事访问：'+address+'　后台：'+address+'/#/admin/home',flush=True)
  if args.lan:write_share_addresses(server.lan_urls)
 if args.open and not public:threading.Timer(.6,lambda:webbrowser.open('http://127.0.0.1:'+str(args.port))).start()
 try:server.serve_forever()
 except KeyboardInterrupt:print('\n网站已停止。')
 finally:network_stop.set();server.server_close()
