import os, json, time, threading, requests
from flask import Flask, request, jsonify, Response

# ==================== НАСТРОЙКИ ====================
BOT_TOKEN        = os.environ.get("BOT_TOKEN", "")
REPLICATE_TOKEN  = os.environ.get("REPLICATE_TOKEN", "")
CRYPTOBOT_TOKEN  = os.environ.get("CRYPTOBOT_TOKEN", "")
CRYPTOBOT_SECRET = os.environ.get("CRYPTOBOT_SECRET", "")
PUBLIC_URL       = os.environ.get("PUBLIC_URL", "").rstrip("/")
TON_WALLET       = os.environ.get("TON_WALLET", "")
PORT             = int(os.environ.get("PORT", "8080"))
ADMINS           = [x.strip() for x in os.environ.get("ADMINS", "9058978435").split(",") if x.strip()]

MODEL_VERSION    = os.environ.get("H3_VERSION", "26f3b98bb0dcc6f9b0cfaaf191c270ef0a84bfc8d1df3d45b1893d34a4fb86ef")
LORA             = os.environ.get("H3_LORA", "Sentinel7/h3/2834417/3446189/HMNSFW-Extreme-Realism.safetensors")
LORA_SCALE       = float(os.environ.get("H3_LORA_SCALE", "1.0"))
STEPS            = int(os.environ.get("H3_STEPS", "20"))

FREE_GENS        = int(os.environ.get("FREE_GENS", "3"))
PACK_GENS        = int(os.environ.get("PACK_GENS", "100"))
PACK_USD         = float(os.environ.get("PACK_USD", "1.0"))

TG_API   = f"https://api.telegram.org/bot{BOT_TOKEN}"
R8_API   = "https://api.replicate.com/v1"
CB_API   = "https://pay.crypt.bot/api"
DB_PATH  = os.environ.get("DB_PATH", "/data/db.json")
_lock    = threading.Lock()

# ==================== БАЗА ====================
def _db_load():
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"users": {}, "invoices": {}}

def _db_save(db):
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False)
    os.replace(tmp, DB_PATH)

def db():
    with _lock:
        return _db_load()

def is_admin(uid):
    return str(uid) in ADMINS

def user(uid):
    uid = str(uid)
    with _lock:
        d = _db_load()
        u = d["users"].setdefault(uid, {"gens": FREE_GENS, "spent": 0, "paid": 0})
        _db_save(d)
        return u

def add_gens(uid, n):
    uid = str(uid)
    with _lock:
        d = _db_load()
        u = d["users"].setdefault(uid, {"gens": FREE_GENS, "spent": 0, "paid": 0})
        u["gens"] += n
        u["paid"] += n
        _db_save(d)
        return u

def take_gen(uid):
    """Списывает генерацию. У админов — не списывает никогда."""
    if is_admin(uid):
        return True
    uid = str(uid)
    with _lock:
        d = _db_load()
        u = d["users"].setdefault(uid, {"gens": FREE_GENS, "spent": 0, "paid": 0})
        if u["gens"] <= 0:
            return False
        u["gens"] -= 1
        u["spent"] += 1
        _db_save(d)
        return True

def refund_gen(uid):
    if is_admin(uid):
        return
    uid = str(uid)
    with _lock:
        d = _db_load()
        u = d["users"].setdefault(uid, {"gens": FREE_GENS, "spent": 0, "paid": 0})
        u["gens"] += 1
        u["spent"] = max(0, u["spent"] - 1)
        _db_save(d)

# ==================== TELEGRAM ====================
def tg(method, **data):
    try:
        r = requests.post(f"{TG_API}/{method}", json=data, timeout=40)
        return r.json()
    except Exception as e:
        print("TG ERR", method, e)
        return {}

def tg_send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    return tg("sendMessage", **p)

def webapp_kb(uid):
    return {"inline_keyboard": [[
        {"text": "🎬 Открыть студию", "web_app": {"url": f"{PUBLIC_URL}/?uid={uid}"}},
        {"text": "💳 Пополнить · 100 генераций", "callback_data": "buy"}
    ]]}

# ==================== REPLICATE ====================
def r8_headers():
    return {"Authorization": f"Bearer {REPLICATE_TOKEN}", "Content-Type": "application/json"}

def snap_frames(n):
    n = max(120, min(345, int(n or 124)))
    k = round((n - 5) / 17)
    return max(120, min(345, 17 * k + 5))

def snap_dim(v, d):
    try:
        v = int(v)
    except Exception:
        return d
    v = max(256, min(1280, v))
    return v // 32 * 32 or d

def run_replicate(prompt, image=None, frames=124, w=960, h=544, scale=LORA_SCALE, steps=STEPS, seed=None):
    inp = {
        "prompt": prompt,
        "lora": LORA,
        "lora_scale": float(scale),
        "width": snap_dim(w, 960),
        "height": snap_dim(h, 544),
        "num_frames": snap_frames(frames),
        "num_inference_steps": int(steps),
    }
    if seed is not None:
        inp["seed"] = int(seed)
    if image:
        inp["image"] = image
    r = requests.post(f"{R8_API}/predictions", headers=r8_headers(),
                      json={"version": MODEL_VERSION, "input": inp}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"replicate {r.status_code}: {r.text[:300]}")
    pred = r.json()
    pid = pred["id"]
    t0 = time.time()
    while pred.get("status") not in ("succeeded", "failed", "canceled"):
        if time.time() - t0 > 900:
            raise RuntimeError("timeout")
        time.sleep(2)
        pred = requests.get(f"{R8_API}/predictions/{pid}", headers=r8_headers(), timeout=40).json()
    if pred.get("status") != "succeeded":
        raise RuntimeError(pred.get("error") or "generation failed")
    out = pred.get("output")
    if isinstance(out, list):
        out = out[0] if out else None
    if isinstance(out, dict):
        out = out.get("url") or out.get("video") or out.get("image")
    if not out:
        raise RuntimeError("empty output")
    return out

# ==================== CRYPTOBOT ====================
def cb(method, **data):
    try:
        r = requests.post(f"{CB_API}/{method}", headers={"Crypto-Pay-API-Token": CRYPTOBOT_TOKEN},
                          json=data, timeout=30)
        return r.json()
    except Exception as e:
        print("CB ERR", method, e)
        return {}

def make_invoice(uid):
    res = cb("createInvoice", asset="USDT", amount=str(PACK_USD),
             description=f"{PACK_GENS} генераций видео (MiniMax H3)",
             payload=json.dumps({"uid": str(uid), "ts": int(time.time())}),
             paid_btn_name="openBot",
             paid_btn_url=f"https://t.me/{(tg('getMe').get('result') or {}).get('username', 'paygen1bot')}",
             allow_comments=False, allow_anonymous=False, expires_in=3600)
    if not (res or {}).get("ok"):
        raise RuntimeError((res or {}).get("error", "cryptobot error"))
    inv = res["result"]
    with _lock:
        d = _db_load()
        d["invoices"][str(inv["invoice_id"])] = {"uid": str(uid), "status": "active"}
        _db_save(d)
    return inv

def confirm_invoice(invoice_id):
    with _lock:
        d = _db_load()
        rec = d["invoices"].get(str(invoice_id))
        if not rec:
            return None, "unknown"
        if rec.get("status") == "paid":
            return rec["uid"], "already"
        rec["status"] = "paid"
        u = d["users"].setdefault(rec["uid"], {"gens": FREE_GENS, "spent": 0, "paid": 0})
        u["gens"] += PACK_GENS
        u["paid"] += PACK_GENS
        _db_save(d)
        return rec["uid"], "ok"

def invoice_check(invoice_id):
    res = cb("getInvoices", invoice_ids=[str(invoice_id)])
    items = ((res or {}).get("result") or {}).get("items") or []
    return bool(items and items[0].get("status") == "paid")

# ==================== ОБРАБОТКА АПДЕЙТОВ ====================
def handle_update(upd):
    cbq = upd.get("callback_query")
    msg = upd.get("message")
    if cbq:
        uid = cbq["from"]["id"]
        tg("answerCallbackQuery", callback_query_id=cbq["id"])
        if cbq.get("data") == "buy":
            send_buy(uid)
        return
    if not msg:
        return
    uid = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        u = user(uid)
        tag = " · <b>ADMIN</b>" if is_admin(uid) else ""
        bal = "∞ (админ)" if is_admin(uid) else f"<b>{u['gens']}</b>"
        tg_send(uid,
                f"<b>PayGenBot1</b>{tag}\nMiniMax H3 + NSFW LoRA\n\n"
                f"Баланс: {bal}\n\n"
                "Жми «Открыть студию», впиши промпт — получишь видео со звуком.",
                webapp_kb(uid))
        return

    if text.startswith("/balance"):
        u = user(uid)
        bal = "∞ (админ)" if is_admin(uid) else f"<b>{u['gens']}</b>"
        tg_send(uid, f"Баланс: {bal}", webapp_kb(uid))
        return

    if text.startswith("/buy"):
        send_buy(uid)
        return

    if text.startswith("/studio"):
        tg_send(uid, "Студия:", webapp_kb(uid))
        return

    if text.startswith("/admin"):
        if not is_admin(uid):
            tg_send(uid, "Ты не админ.")
            return
        parts = text.split()
        if len(parts) >= 2 and parts[1] == "add" and len(parts) >= 3:
            arg = parts[2]
            target, n = (arg.split(":") + ["100"])[:2] if ":" in arg else (arg, "100")
            try:
                u2 = add_gens(target, int(n))
                tg_send(uid, f"Зачислено {n} генераций для {target}. Баланс: {u2['gens']}")
            except Exception as e:
                tg_send(uid, f"Ошибка: {e}")
        elif len(parts) >= 2 and parts[1] == "stats":
            d = db()
            us = d["users"]
            tg_send(uid, f"Юзеров: {len(us)}\nОплачено генераций: {sum(x.get('paid', 0) for x in us.values())}\n"
                         f"Потрачено генераций: {sum(x.get('spent', 0) for x in us.values())}")
        elif len(parts) >= 2 and parts[1] == "admins":
            tg_send(uid, "Админы:\n" + "\n".join(ADMINS))
        else:
            tg_send(uid, "Команды:\n/admin add &lt;uid&gt;:&lt;кол-во&gt;\n/admin stats\n/admin admins")
        return

    tg_send(uid, "Открой студию кнопкой ниже и впиши промпт там.", webapp_kb(uid))

def send_buy(uid):
    try:
        inv = make_invoice(uid)
        url = inv.get("bot_invoice_url") or inv.get("pay_url") or inv.get("mini_app_invoice_url")
        kb = {"inline_keyboard": [[{"text": f"Оплатить {PACK_USD} USDT", "url": url}],
                                  [{"text": "Проверить оплату", "callback_data": "check"}]]}
        tg_send(uid, f"Пакет: <b>{PACK_GENS}</b> генераций за <b>{PACK_USD}</b> USDT (CryptoBot).\n"
                     "После оплаты жми «Проверить оплату».", kb)
    except Exception as e:
        tg_send(uid, f"Ошибка оплаты: {e}")

def poll_loop():
    offset = 0
    while True:
        try:
            r = requests.get(f"{TG_API}/getUpdates",
                             params={"offset": offset, "timeout": 30}, timeout=45).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception as e:
                    print("UPD ERR", e)
        except Exception as e:
            print("POLL ERR", e)
            time.sleep(3)

# ==================== ВЕБ-СТУДИЯ ====================
app = Flask(__name__)

INDEX_HTML = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>PayGenBot1 · Студия</title>
<style>
:root{--bg:#0d0f14;--card:#171b25;--line:#252b3a;--txt:#e9ecf4;--dim:#8b93a7;--acc:#5b7cff;--acc2:#8b5bff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding-bottom:90px}
header{position:sticky;top:0;z-index:5;background:rgba(13,15,20,.92);backdrop-filter:blur(10px);padding:14px 16px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center}
header h1{font-size:17px;margin:0;font-weight:700}
.bal{background:linear-gradient(135deg,var(--acc),var(--acc2));padding:6px 12px;border-radius:999px;font-size:13px;font-weight:600}
main{padding:14px}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-bottom:14px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 12px;text-align:left;cursor:pointer;color:var(--txt)}
.tile .ic{font-size:22px}
.tile .t{font-size:14px;font-weight:600;margin-top:6px}
.tile .s{font-size:11px;color:var(--dim);margin-top:2px}
.tile.on{border-color:var(--acc);box-shadow:0 0 0 1px var(--acc) inset}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-bottom:12px}
label{font-size:12px;color:var(--dim);display:block;margin:8px 0 4px}
textarea{width:100%;min-height:110px;background:#0f131c;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:12px;font-size:15px;resize:vertical}
select,input[type=number],input[type=file]{width:100%;background:#0f131c;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:14px}
.row{display:flex;gap:8px}
.row>div{flex:1}
.gen{width:100%;margin-top:14px;background:linear-gradient(135deg,var(--acc),var(--acc2));color:#fff;border:0;border-radius:14px;padding:16px;font-size:16px;font-weight:700;cursor:pointer}
.gen:disabled{opacity:.5}
video,img.out{width:100%;border-radius:14px;margin-top:12px;background:#000}
.hint{font-size:12px;color:var(--dim);margin-top:8px}
.status{font-size:13px;color:var(--dim);margin-top:10px;text-align:center}
.err{color:#ff6b6b}
nav{position:fixed;left:0;right:0;bottom:0;background:rgba(13,15,20,.95);backdrop-filter:blur(10px);border-top:1px solid var(--line);padding:8px 10px;display:flex;gap:8px}
nav button{flex:1;background:#171b25;border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:11px;font-size:13px;font-weight:600}
nav button.pay{background:linear-gradient(135deg,var(--acc),var(--acc2));border:0;color:#fff}
</style></head><body>
<header><h1>PayGenBot1 · Студия</h1><div class="bal" id="bal">…</div></header>
<main>
  <div class="tiles" id="tiles"></div>
  <div class="card">
    <label>Промпт — опиши сцену подробно</label>
    <textarea id="prompt" placeholder="Например: девушка у окна в утреннем свете, медленный наезд камеры, 4k, кинематографично"></textarea>
    <div class="row">
      <div><label>Кадров (120–345)</label><input id="frames" type="number" value="124" min="120" max="345"></div>
      <div><label>Разрешение</label><select id="res">
        <option value="960x544">960×544 · 16:9</option>
        <option value="544x960">544×960 · 9:16</option>
        <option value="768x768">768×768 · 1:1</option>
        <option value="1280x720">1280×720 · HD</option>
      </select></div>
    </div>
    <div class="row">
      <div><label>Сила LoRA</label><input id="scale" type="number" value="1.0" step="0.1" min="-4" max="4"></div>
      <div><label>Шагов</label><input id="steps" type="number" value="20" min="1" max="50"></div>
    </div>
    <label>Первый кадр (необязательно)</label>
    <input id="image" type="file" accept="image/*">
    <button class="gen" id="go">🎬 Сгенерировать видео</button>
    <div class="status" id="status"></div>
    <div id="out"></div>
  </div>
</main>
<nav>
  <button onclick="document.getElementById('prompt').focus()">✍️ Промпт</button>
  <button onclick="load()">🔄 Баланс</button>
  <button class="pay" id="buy">💳 Пополнить · 100 генераций</button>
</nav>
<script>
const uid = new URLSearchParams(location.search).get('uid') || '0';
const TILES = [
  {id:'video', ic:'🎬', t:'Видео', s:'H3 + NSFW LoRA', p:'кинематографичная сцена, детальная, 4k, плавное движение камеры'},
  {id:'undress', ic:'👗', t:'Раздеть', s:'из фото — в видео', p:'постепенно снимает одежду, мягкий свет, реалистичная кожа'},
  {id:'shorts', ic:'🔥', t:'Горячие шортс', s:'9:16 вертикально', p:'вертикальное видео 9:16, крупный план, живая мимика, естественный свет'},
  {id:'face', ic:'🙂', t:'Замена лица', s:'первый кадр', p:'тот же человек, точное сходство лица, лёгкая улыбка, движение головы'},
  {id:'pose', ic:'🤸', t:'Поза', s:'ракурс и пластика', p:'поворачивается, меняет позу, тёплый контровой свет, плавный ход'},
  {id:'costume', ic:'🎭', t:'Костюм', s:'смена образа', p:'в новом костюме, ткань движется, студийный свет, детализация'},
  {id:'prompt', ic:'⌨️', t:'Свой промпт', s:'без шаблона', p:''}
];
const tilesEl = document.getElementById('tiles');
TILES.forEach(x=>{const b=document.createElement('button');b.className='tile';
 b.innerHTML=`<div class="ic">${x.ic}</div><div class="t">${x.t}</div><div class="s">${x.s}</div>`;
 b.onclick=()=>{document.querySelectorAll('.tile').forEach(e=>e.classList.remove('on'));b.classList.add('on');
  const ta=document.getElementById('prompt'); if(x.p) ta.value=x.p; ta.focus();
  if(x.id==='shorts') document.getElementById('res').value='544x960';
  if(x.id==='undress'||x.id==='face') document.getElementById('image').click();};
 tilesEl.appendChild(b);});

async function load(){
  try{const r=await fetch('/api/balance?uid='+uid);const j=await r.json();
    document.getElementById('bal').textContent = j.admin ? '∞ · админ' : j.gens+' генераций';}catch(e){}
}
document.getElementById('buy').onclick=async()=>{
  const r=await fetch('/api/pay',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid})});
  const j=await r.json();
  if(j.url){ window.open(j.url,'_blank'); document.getElementById('status').textContent='Открой оплату и вернись.'; setTimeout(()=>check(j.invoice_id),4000); }
  else alert(j.error||'Оплата недоступна');
};
async function check(id){
  const r=await fetch('/api/pay/check',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({uid, invoice_id:id})});
  const j=await r.json();
  if(j.paid){ load(); document.getElementById('status').textContent='Оплачено, генерации зачислены.'; }
  else document.getElementById('status').textContent='Ожидаю оплату…';
}
function fileToDataURL(f){return new Promise(res=>{const rd=new FileReader();rd.onload=()=>res(rd.result);rd.readAsDataURL(f);});}
document.getElementById('go').onclick=async()=>{
  const prompt=document.getElementById('prompt').value.trim();
  if(!prompt){document.getElementById('status').innerHTML='<span class="err">Впиши промпт</span>';return;}
  const [w,h]=document.getElementById('res').value.split('x').map(Number);
  let image=null; const f=document.getElementById('image').files[0];
  if(f) image=await fileToDataURL(f);
  const btn=document.getElementById('go'), st=document.getElementById('status'), out=document.getElementById('out');
  btn.disabled=true; st.textContent='Генерирую… 1–3 минуты'; out.innerHTML='';
  try{
    const r=await fetch('/api/gen',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({uid, prompt, frames:+document.getElementById('frames').value, w, h,
        scale:+document.getElementById('scale').value, steps:+document.getElementById('steps').value, image})});
    const j=await r.json();
    if(j.url){
      const ext=(j.url.split('.').pop()||'').split('?')[0].toLowerCase();
      out.innerHTML=(ext==='png'||ext==='jpg'||ext==='jpeg'||ext==='webp')
        ? `<img class="out" src="${j.url}"><p class="hint"><a style="color:#8ab4ff" href="${j.url}" target="_blank">Скачать</a></p>`
        : `<video controls autoplay playsinline src="${j.url}"></video><p class="hint"><a style="color:#8ab4ff" href="${j.url}" target="_blank">Скачать</a></p>`;
      st.textContent='Готово'; load();
    } else st.innerHTML='<span class="err">'+(j.error||'Ошибка')+'</span>';
  }catch(e){ st.innerHTML='<span class="err">'+e+'</span>'; }
  btn.disabled=false;
};
if(window.Telegram && window.Telegram.WebApp){ window.Telegram.WebApp.ready(); window.Telegram.WebApp.expand(); }
load();
</script></body></html>"""

@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html; charset=utf-8")

@app.get("/api/balance")
def api_balance():
    uid = request.args.get("uid", "0")
    u = user(uid)
    return jsonify({"gens": u["gens"], "paid": u["paid"], "spent": u["spent"], "admin": is_admin(uid)})

@app.post("/api/gen")
def api_gen():
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", "0"))
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "пустой промпт"})
    if not take_gen(uid):
        return jsonify({"error": "Нет генераций. Нажми «Пополнить · 100 генераций»."})
    try:
        url = run_replicate(prompt, body.get("image"), body.get("frames", 124),
                            body.get("w", 960), body.get("h", 544),
                            body.get("scale", LORA_SCALE), body.get("steps", STEPS), body.get("seed"))
        return jsonify({"url": url})
    except Exception as e:
        refund_gen(uid)
        return jsonify({"error": str(e)})

@app.post("/api/pay")
def api_pay():
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", "0"))
    try:
        inv = make_invoice(uid)
        url = inv.get("bot_invoice_url") or inv.get("pay_url") or inv.get("mini_app_invoice_url")
        return jsonify({"url": url, "invoice_id": inv.get("invoice_id")})
    except Exception as e:
        return jsonify({"error": str(e)})

@app.post("/api/pay/check")
def api_pay_check():
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", "0"))
    iid = str(body.get("invoice_id", ""))
    try:
        if invoice_check(iid):
            got, st = confirm_invoice(iid)
            return jsonify({"paid": True, "status": st, "gens": user(uid)["gens"]})
        return jsonify({"paid": False})
    except Exception as e:
        return jsonify({"paid": False, "error": str(e)})

@app.post("/cryptobot/webhook")
def cb_webhook():
    secret = request.headers.get("crypto-pay-api-secret", "")
    if CRYPTOBOT_SECRET and secret != CRYPTOBOT_SECRET:
        return jsonify({"ok": False}), 401
    upd = request.get_json(silent=True) or {}
    if upd.get("update_type") == "invoice_paid":
        iid = (upd.get("payload") or {}).get("invoice_id")
        uid, st = confirm_invoice(iid)
        if uid and st == "ok":
            tg_send(uid, f"Оплачено ✅ Зачислено <b>{PACK_GENS}</b> генераций.", webapp_kb(uid))
    return jsonify({"ok": True})

if __name__ == "__main__":
        print("token:", (REPLICATE_TOKEN[:3] + "…" + REPLICATE_TOKEN[-4:]) if REPLICATE_TOKEN else "ПУСТО", flush=True)
    try:
        tg("deleteWebhook", drop_pending_updates=False)
    except Exception as e:
        print("webhook cleanup:", e)
    threading.Thread(target=poll_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
