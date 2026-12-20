"""GenBot R1 | python bot.py | Flask, requests | одна реплика, Volume /data.
Railway Variables: BOT_TOKEN, REPLICATE_TOKEN, PUBLIC_URL, ADMINS.
FREE_GENS=3, PACK_GENS=100. Продажи отключены до задания PRICE_STARS.
Не храните ключи в GitHub. Проверка без запуска генерации: /diag.
"""
import os, re, json, time, threading, sqlite3, hmac, base64, secrets
from urllib.parse import parse_qsl, urlsplit
from pathlib import Path
from contextlib import contextmanager, closing
import requests
from flask import Flask, request, jsonify, g

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 4000000

def env(k, default=''):
    return os.getenv(k, '').strip() or default

TOKEN = env('BOT_TOKEN')
KEY = env('REPLICATE_TOKEN') or env('REPLICATE_API_TOKEN')
DOMAIN = env('RAILWAY_PUBLIC_DOMAIN', 'paygenbot1-production.up.railway.app')
URL = env('PUBLIC_URL', 'https://' + DOMAIN).rstrip('/')
if '://' not in URL:
    URL = 'https://' + URL
if not re.fullmatch(r'https://[a-zA-Z0-9.-]+', URL):
    raise SystemExit('PUBLIC_URL: нужен HTTPS-домен без пути')
ADMINS = {int(x) for x in re.split(r'[,;\s]+', env('ADMINS','9058978435')) if x}
FREE = max(0, int(env('FREE_GENS','3')))
PACK = max(1, int(env('PACK_GENS','100')))
PRICE = int(env('PRICE_STARS','0'))
LEGACY = Path(env('DB_PATH','/data/db.json'))
DB = LEGACY.with_suffix('.sqlite3') if LEGACY.suffix.lower()=='.json' else LEGACY
DB.parent.mkdir(parents=True, exist_ok=True)

@contextmanager
def db():
    with closing(sqlite3.connect(DB, timeout=12)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute('BEGIN IMMEDIATE')
        yield c

with db() as c:
    c.execute('CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, gens INTEGER NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY)')
    if c.execute("INSERT OR IGNORE INTO events VALUES('migration')").rowcount and LEGACY!=DB and LEGACY.exists():
        for k,v in json.loads(LEGACY.read_text(encoding='utf8'))['users'].items():
            if k.isdecimal() and int(k)>0:
                c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(int(k),max(0,int(v['gens']))))

def balance(c,u):
    c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(u,FREE))
    return c.execute('SELECT gens FROM users WHERE uid=?',(u,)).fetchone()[0]

@app.before_request
def auth():
    if not request.path.startswith('/api/'):
        return
    try:
        pairs = parse_qsl(request.headers.get('X-Telegram-Init-Data',''),keep_blank_values=True,strict_parsing=True,max_num_fields=40)
        d = dict(pairs)
        if not TOKEN or len(d)!=len(pairs):
            raise ValueError
        sig = d.pop('hash')
        data = '\n'.join(k+'='+d[k] for k in sorted(d))
        secret = hmac.digest(b'WebAppData',TOKEN.encode(),'sha256')
        if not hmac.compare_digest(sig,hmac.digest(secret,data.encode(),'sha256').hex()):
            raise ValueError
        if not -60 <= time.time()-int(d['auth_date']) <= 7200:
            raise ValueError
        g.uid = int(json.loads(d['user'])['id'])
        if g.uid<=0:
            raise ValueError
    except (KeyError,ValueError,TypeError):
        return jsonify(error='Откройте студию заново через /start в Telegram.'),401

@app.after_request
def headers(r):
    r.headers['Cache-Control']='no-store'
    r.headers['Referrer-Policy']='no-referrer'
    return r

@app.get('/health')
def health():
    with db() as c:
        c.execute('SELECT 1')
    return jsonify(web='ok',build='GenBot-R1')

@app.get('/api/balance')
def account():
    with db() as c:
        return jsonify(gens=balance(c,g.uid),admin=g.uid in ADMINS,price=PRICE,pack=PACK)

with db() as c:
    c.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,uid INTEGER,kind TEXT,cost INTEGER,created REAL,pid TEXT,url TEXT,error TEXT)')
    c.execute('CREATE INDEX IF NOT EXISTS recent ON jobs(uid,created)')

MODELS={'photo':'black-forest-labs/flux-schnell','video':'minimax/hailuo-02'}
MOVES={'zoom':'Slow smooth camera push in', 'pan':'Gentle lateral camera pan', 'still':'Static camera, subtle natural movement'}
API='https://api.replicate.com/v1'

class Problem(Exception):
    pass

@app.errorhandler(Problem)
def problem(e):
    return jsonify(error=str(e)),400

@app.errorhandler(413)
def large(e):
    return jsonify(error='Фото слишком большое.'),413

def reserve(uid,kind,nonce):
    jid=str(uid)+'-'+nonce
    with db() as c:
        if c.execute('SELECT 1 FROM jobs WHERE id=?',(jid,)).fetchone():
            return jid
        if c.execute('SELECT 1 FROM jobs WHERE uid=? AND url IS NULL AND error IS NULL',(uid,)).fetchone():
            raise Problem('Задание уже выполняется. Нажмите «Последнее задание».')
        if c.execute('SELECT count(*) FROM jobs WHERE url IS NULL AND error IS NULL').fetchone()[0]>=10:
            raise Problem('Очередь заполнена. Повторите позже.')
        cost=int(uid not in ADMINS)
        if balance(c,uid)<cost:
            raise Problem('Недостаточно генераций.')
        c.execute('UPDATE users SET gens=gens-? WHERE uid=?',(cost,uid))
        c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,NULL,NULL,NULL)',(jid,uid,kind,cost,time.time()))
    return jid

def finish(jid,url=None,error=None):
    with db() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=? AND url IS NULL AND error IS NULL',(jid,)).fetchone()
        if not row:
            return
        c.execute('UPDATE jobs SET url=?,error=? WHERE id=?',(url,error,jid))
        if error:
            c.execute('UPDATE users SET gens=gens+? WHERE uid=?',(row['cost'],row['uid']))
    return row['uid']

@app.get('/api/gen/status')
def status():
    jid=request.args.get('job_id','')
    with db() as c:
        r=c.execute('SELECT id,kind,url,error,created FROM jobs WHERE uid=? AND (?=\'\' OR id=?) ORDER BY created DESC LIMIT 1',(g.uid,jid,jid)).fetchone()
    if not r:
        return jsonify(error='Задание не найдено.'),404
    return jsonify(dict(r))

def inputs(d):
    if not isinstance(d,dict) or d.get('kind') not in ('photo','video'):
        raise Problem('Выберите режим.')
    if d.get('image'):
        data=d['image']
        move=d.get('move')
        if d['kind']!='video' or not isinstance(data,str) or not data.startswith('data:image/jpeg;base64,') or not isinstance(move,str) or move not in MOVES:
            raise Problem('Выберите фото и движение камеры.')
        try:
            raw=base64.b64decode(data.split(',',1)[1],validate=True)
            if not raw.startswith(b'\xff\xd8\xff') or not raw.endswith(b'\xff\xd9') or len(raw)>2000000:
                raise ValueError
        except ValueError:
            raise Problem('Нужен JPEG до 2 МБ.')
        return dict(prompt=MOVES[move]+'. Preserve the original scene, subjects and clothing exactly. Family friendly.',first_frame_image=data,duration=6,resolution='768p',prompt_optimizer=False)
    p=d.get('prompt')
    if not isinstance(p,str) or not 1<=len(p.strip())<=900:
        raise Problem('Введите описание до 900 символов.')
    p='Family-friendly, fully clothed subjects. '+p.strip()
    if d['kind']=='photo':
        ratio=d.get('ratio','1:1')
        if ratio not in ('1:1','16:9','9:16'):
            raise Problem('Неверный формат.')
        return dict(prompt=p,aspect_ratio=ratio,output_format='jpg',num_outputs=1,disable_safety_checker=False)
    return dict(prompt=p,duration=6,resolution='768p')

def api(path,body=None):
    if not re.fullmatch(r'r8_[a-zA-Z0-9_-]+',KEY):
        raise Problem('Проверьте REPLICATE_TOKEN в Railway.')
    r=requests.request('GET' if body is None else 'POST',API+path,headers={'Authorization':'Bearer '+KEY},json=body,timeout=(5,22),allow_redirects=False)
    if not 200<=r.status_code<300:
        why={401:'проверьте ключ',402:'проверьте баланс Replicate',403:'нет доступа',404:'ресурс недоступен',422:'модель отклонила параметры',429:'лимит запросов'}
        raise Problem('Replicate HTTP %s: %s'%(r.status_code,why.get(r.status_code,'нет ответа модели')))
    return r.json()

def submit(jid,kind,inp):
    try:
        pred=api('/models/'+MODELS[kind]+'/predictions',{'input':inp})
        pid=pred['id']
        if not re.fullmatch('[a-zA-Z0-9_-]+',pid):
            raise ValueError
        with db() as c:
            c.execute('UPDATE jobs SET pid=? WHERE id=?',(pid,jid))
    except Exception as e:
        finish(jid,error=str(e) if isinstance(e,Problem) else 'Не удалось подтвердить запуск. Проверьте историю Replicate перед повтором.')

@app.post('/api/gen/start')
def start():
    d=request.get_json(silent=True)
    inp=inputs(d)
    nonce=d.get('nonce')
    if not isinstance(nonce,str) or not re.fullmatch('[a-f0-9]{32}',nonce):
        raise Problem('Переоткройте студию.')
    if not re.fullmatch(r'r8_[a-zA-Z0-9_-]+',KEY):
        raise Problem('Проверьте REPLICATE_TOKEN в Railway.')
    jid=reserve(g.uid,d['kind'],nonce)
    with db() as c:
        claim=c.execute("UPDATE jobs SET pid='' WHERE id=? AND pid IS NULL AND error IS NULL",(jid,)).rowcount
    if claim:
        threading.Thread(target=submit,args=(jid,d['kind'],inp),daemon=True).start()
    return jsonify(job_id=jid),202

def tick(row):
    jid=row['id']
    if time.time()-row['created']>(1800 if row['pid'] else 100):
        finish(jid,error='Время ожидания истекло. Проверьте историю Replicate.')
        return
    if not row['pid']:
        return
    pred=api('/predictions/'+row['pid'])
    if pred['status'] in ('failed','canceled','aborted'):
        finish(jid,error='Модель не завершила работу. ID: '+row['pid'])
    elif pred['status']=='succeeded':
        out=pred.get('output')
        if isinstance(out,list):
            out=next(iter(out),None)
        if not isinstance(out,str) or not out.startswith('https://') or not (urlsplit(out).hostname or '').endswith(('replicate.delivery',)):
            finish(jid,error='Нет доступного файла результата.')
            return
        uid=finish(jid,url=out)
        if uid:
            try:
                send(uid,'Готово! Сохраните файл, пока ссылка активна:\n'+out)
            except Exception:
                print('Telegram: результат доступен в студии',flush=True)

def monitor():
    while True:
        try:
            with db() as c:
                rows=c.execute('SELECT * FROM jobs WHERE url IS NULL AND error IS NULL').fetchall()
                c.execute('DELETE FROM jobs WHERE created<? AND (url IS NOT NULL OR error IS NOT NULL)',(time.time()-86400,))
            for row in rows:
                try:
                    tick(row)
                except Exception as e:
                    print('Status:',str(e) if isinstance(e,Problem) else type(e).__name__,flush=True)
        except Exception as e:
            print('Monitor:',type(e).__name__,flush=True)
        time.sleep(5)

def tg(method,**params):
    r=requests.post('https://api.telegram.org/bot'+TOKEN+'/'+method,json=params,timeout=(5,40 if method=='getUpdates' else 8))
    if not r.ok or not r.json().get('ok'):
        raise Problem('Telegram '+method+' HTTP '+str(r.status_code))
    return r.json()['result']

def menu():
    rows=[[dict(text='Открыть студию',web_app={'url':URL+'/'} )],[dict(text='Баланс',callback_data='balance')]]
    if PRICE>0:
        rows.append([dict(text=f'Купить {PACK} за {PRICE} ⭐',callback_data='buy')])
    return {'inline_keyboard':rows}

def send(u,text):
    tg('sendMessage',chat_id=u,text=text,reply_markup=menu(),disable_web_page_preview=True)

def payload(u):
    return f'gen:{u}:{PACK}:{PRICE}'

def valid(u,p):
    return PRICE>0 and p.get('invoice_payload')==payload(u) and p.get('currency')=='XTR' and p.get('total_amount')==PRICE

def credit(u,p):
    if not valid(u,p):
        return False
    with db() as c:
        balance(c,u)
        if c.execute('INSERT OR IGNORE INTO events VALUES(?)',('stars:'+p['telegram_payment_charge_id'],)).rowcount:
            c.execute('UPDATE users SET gens=gens+? WHERE uid=?',(PACK,u))
    return True

def invoice(u):
    if PRICE<=0:
        raise Problem('Продажи отключены.')
    return dict(title='GenBot',description=f'{PACK} генераций',payload=payload(u),currency='XTR',prices=[dict(label='Генерации',amount=PRICE)],provider_token='')

@app.post('/api/pay')
def buy():
    return jsonify(url=tg('createInvoiceLink',**invoice(g.uid)))

def diag():
    result=['GenBot-R1',URL]
    for path in ['/account']+['/models/'+x for x in MODELS.values()]:
        try:
            data=api(path)
            label='OK'
            if path!='/account':
                props=data['latest_version']['openapi_schema']['components']['schemas']['Input']['properties']
                keys={'prompt','duration','resolution','first_frame_image','prompt_optimizer'} if 'hailuo' in path else {'prompt','aspect_ratio','output_format','num_outputs','disable_safety_checker'}
                if keys-set(props):
                    label='Схема изменилась: '+', '.join(sorted(keys-set(props)))
            result.append(path+': '+label)
        except Exception as e:
            result.append(path+': '+(str(e) if isinstance(e,Problem) else 'не удалось проверить'))
    return '\n'.join(result+['Это проверка доступа и полей, не запуск модели.'])

def handle(update):
    q=update.get('pre_checkout_query')
    if q:
        ok=valid(q['from']['id'],q)
        return tg('answerPreCheckoutQuery',pre_checkout_query_id=q['id'],ok=ok,**({} if ok else {'error_message':'Запросите новый счёт.'}))
    cb=update.get('callback_query')
    if cb:
        u=cb['from']['id']
        tg('answerCallbackQuery',callback_query_id=cb['id'])
        text='/buy' if cb.get('data')=='buy' else '/balance'
    else:
        m=update.get('message',{})
        if m.get('chat',{}).get('type')!='private':
            return
        u=m['from']['id']
        if 'successful_payment' in m:
            if not credit(u,m['successful_payment']):
                print('Проверить платёж вручную, update_id:',update['update_id'],flush=True)
                return send(u,'Платёж требует сверки. Напишите /paysupport.')
            return send(u,'Оплата учтена. Проверьте /balance.')
        text=m.get('text','').strip()
    with db() as c:
        n=balance(c,u)
    if text=='/buy':
        if PRICE<=0:
            return send(u,'Продажи отключены.')
        return tg('sendInvoice',chat_id=u,**invoice(u))
    if text=='/paysupport':
        for admin in ADMINS:
            send(admin,f'Запрос о платеже: пользователь {u}. Свяжитесь с ним.')
        return send(u,'Запрос передан администратору. Сохраните чек Telegram.')
    if u in ADMINS:
        if text=='/diag':
            threading.Thread(target=diagnose_user,args=(u,),daemon=True).start()
            return
        if text=='/admin stats':
            with db() as c:
                count=c.execute('SELECT count(*) FROM users').fetchone()[0]
                paid=c.execute("SELECT count(*) FROM events WHERE id LIKE 'stars:%'").fetchone()[0]
            return send(u,f'Пользователей: {count}. Покупок Stars: {paid}.')
        match=re.fullmatch(r'/admin add ([1-9][0-9]{0,15}):([1-9][0-9]{0,5})',text)
        if match:
            target,amount=map(int,match.groups())
            with db() as c:
                balance(c,target)
                if c.execute('INSERT OR IGNORE INTO events VALUES(?)',('add:'+str(update['update_id']),)).rowcount:
                    c.execute('UPDATE users SET gens=gens+? WHERE uid=?',(amount,target))
                n=balance(c,target)
            return send(u,f'Баланс {target}: {n}')
        if text.startswith('/admin'):
            return send(u,'/admin stats\n/admin add ID:100\n/diag')
    label='∞ · администратор' if u in ADMINS else str(n)
    return send(u,f'GenBot · Баланс: {label}\nВаш ID: {u}\nФото, видео и анимация. Загружайте только разрешённые материалы. Фото передаётся Replicate.')

def diagnose_user(u):
    try:
        send(u,diag())
    except Exception:
        print('Не удалось отправить диагностику',flush=True)

def poll():
    offset=0
    ready=False
    while True:
        try:
            if not ready:
                me=tg('getMe')
                print('Telegram @'+me['username'],flush=True)
                tg('deleteWebhook',drop_pending_updates=False)
                ready=True
                try:
                    tg('setChatMenuButton',menu_button=dict(type='web_app',text='Студия',web_app={'url':URL+'/'}))
                except Exception:
                    print('Проверьте Menu Button в BotFather',flush=True)
            for upd in tg('getUpdates',offset=offset,timeout=25,allowed_updates=['message','callback_query','pre_checkout_query']):
                try:
                    handle(upd)
                except Exception as e:
                    print('Update',upd['update_id'],str(e) if isinstance(e,Problem) else type(e).__name__,flush=True)
                    if 'successful_payment' in upd.get('message',{}) and isinstance(e,sqlite3.Error):
                        raise
                offset=upd['update_id']+1
        except Exception as e:
            print(str(e) if isinstance(e,Problem) else type(e).__name__,flush=True)
            time.sleep(5)

@app.get('/')
@app.get('/studio')
def studio():
    return """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>GenBot</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box}body{background:#101419;color:#f6f6fa;font:16px system-ui;max-width:580px;margin:auto;padding:22px 16px 60px}header,nav{display:flex;align-items:center;justify-content:space-between;gap:6px}h1{letter-spacing:-1px;margin:0;font-size:26px}h1 span{color:#adf4cf}nav{margin:26px 0 16px}button,textarea,input,select{font:inherit;background:#202830;color:inherit;border:1px solid #36414b;border-radius:13px;padding:12px;max-width:100%}nav button{flex:1;font-size:14px;padding:12px 3px}button{cursor:pointer}button:disabled{opacity:.55}.on,#go{background:#adf4cf;color:#102319;font-weight:650}textarea,select,input,video,img,main button{width:100%;margin:6px 0}textarea{resize:vertical}video,img{border-radius:14px;max-height:58vh;object-fit:contain}small,p{color:#b4c1ce;line-height:1.5}#msg,a{color:#adf4cf}#go{padding:16px;margin-top:16px}#msg{overflow-wrap:anywhere}a{display:block;margin:10px 0}
</style></head><body><header><h1>Gen<span>Bot</span></h1><button id="bal">Баланс</button></header>
<nav><button class="on">Фото</button><button>Видео</button><button>Оживить</button></nav>
<main><div id="words"><textarea id="p" rows="5" maxlength="900" placeholder="Например: маяк на скале, утренний туман, мягкий свет"></textarea></div>
<select id="ratio"><option>1:1</option><option>16:9</option><option>9:16</option></select>
<div hidden id="anim"><input type="file" id="file" accept="image/*"><select id="move"><option value="zoom">Приближение</option><option value="pan">Панорама</option><option value="still">Лёгкое движение</option></select><p>Загружайте только фото, на которые у вас есть права и согласие изображённых людей. Фото передаётся Replicate.</p></div>
<small id="model">FLUX Schnell · изображение</small>
<button id="go" disabled>Создать · 1 генерация</button>
<p id="msg" role="status"></p><div id="out"></div>
<button id="last">Последнее задание</button><button hidden id="buy"></button>
<small>Ссылки временные. Скачайте результат сразу после генерации.</small></main>
<script>
const $=id=>document.getElementById(id), t=window.Telegram?.WebApp, say=s=>$('msg').textContent=s;
t?.ready(); t?.expand();let mode=0,timer,busy=false;
async function api(path,data){
 if(!t?.initData)throw Error('Откройте студию через /start в @paygen1bot.');
 const r=await fetch('/api/'+path,{method:data?'POST':'GET',headers:{'X-Telegram-Init-Data':t.initData,'Content-Type':'application/json'},body:JSON.stringify(data)});
 const j=await r.json().catch(()=>({error:'Ошибка сервера '+r.status}));if(!r.ok)throw Error(j.error||'Ошибка запроса');return j;
}
async function balance(show=false){const j=await api('balance');$('bal').textContent='Баланс: '+(j.admin?'∞':j.gens);$('buy').hidden=!j.price||j.admin;$('buy').textContent=`Купить ${j.pack} за ${j.price} ⭐`;if(show)alert($('bal').textContent);$('go').disabled=busy}
const fail=e=>say(e.message||'Проверьте соединение');
$('bal').onclick=()=>balance(true).catch(fail);
$('buy').onclick=async()=>{try{const j=await api('pay',{});t.openInvoice(j.url,s=>{if(s==='paid')setTimeout(()=>balance(true).catch(fail),1800)})}catch(e){fail(e)}};
document.querySelectorAll('nav button').forEach((b,i)=>b.onclick=()=>{mode=i;document.querySelector('.on').classList.remove('on');b.classList.add('on');$('words').hidden=i===2;$('anim').hidden=i!==2;$('ratio').hidden=i!==0;$('model').textContent=i?'Hailuo 02 · 6 секунд · 768p':'FLUX Schnell · изображение'});
async function photo(){const f=$('file').files[0];if(!f||f.size>15000000)throw Error('Выберите фото до 15 МБ.');const im=new Image(),url=URL.createObjectURL(f);try{im.src=url;await im.decode();const k=Math.min(1,1280/Math.max(im.naturalWidth,im.naturalHeight)),c=document.createElement('canvas');c.width=Math.round(im.naturalWidth*k);c.height=Math.round(im.naturalHeight*k);c.getContext('2d').drawImage(im,0,0,c.width,c.height);return c.toDataURL('image/jpeg',.86)}finally{URL.revokeObjectURL(url)}}
function lock(v){busy=v;$('go').disabled=v;$('last').disabled=v}
async function watch(id='',tries=0){clearTimeout(timer);lock(true);try{
 const j=await api('gen/status?job_id='+encodeURIComponent(id));
 if(!j.error&&!j.url){say('Генерация идёт. Можно закрыть студию.');timer=setTimeout(()=>watch(j.id),4000);return}
 $('out').replaceChildren();say(j.error?j.error+' Баланс не списан.':'Готово');
 if(j.url){const m=document.createElement(j.kind==='photo'?'img':'video');m.controls=true;m.playsInline=true;m.src=j.url;const a=document.createElement('a');a.href=j.url;a.target='_blank';a.rel='noopener';a.textContent='Открыть оригинал ↗';$('out').append(m,a)}
 }catch(e){if(id&&tries<3){timer=setTimeout(()=>watch(id,tries+1),5000);return}fail(e)}lock(false);balance().catch(fail)}
$('last').onclick=()=>watch();
$('go').onclick=async()=>{if(busy)return;lock(true);$('out').replaceChildren();say('Запуск…');try{
 const d={nonce:Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join(''),kind:mode?'video':'photo',ratio:$('ratio').value,move:$('move').value,prompt:$('p').value};if(mode===2)d.image=await photo();const r=await api('gen/start',d);watch(r.job_id)
 }catch(e){lock(false);fail(e)}};
balance().catch(fail);
</script></body></html>"""

if __name__=='__main__':
    port=int(env('PORT','8080'))
    print('GenBot-R1 | web',port,'|',URL,flush=True)
    if not re.fullmatch('[0-9]+:[A-Za-z0-9_-]+',TOKEN):
        print('BOT_TOKEN отсутствует или неверен. Запущен только веб-сервер.',flush=True)
    else:
        threading.Thread(target=poll,daemon=True).start()
        threading.Thread(target=monitor,daemon=True).start()
    if not KEY:
        print('Не задан REPLICATE_TOKEN',flush=True)
    try:
        from waitress import serve
    except ImportError:
        app.run(host='0.0.0.0',port=port,threaded=True,use_reloader=False,debug=False)
    else:
        serve(app,host='0.0.0.0',port=port,threads=8,max_request_body_size=4100000)
