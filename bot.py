import os, json, time, threading, uuid

import requests
from flask import Flask, request, jsonify, Response

# ==================== КЛЮЧИ И НАСТРОЙКИ (всё из Variables) ====================
BOT_TOKEN        = os.environ.get("BOT_TOKEN", "")
REPLICATE_TOKEN  = os.environ.get("REPLICATE_TOKEN", "")
CRYPTOBOT_TOKEN  = os.environ.get("CRYPTOBOT_TOKEN", "")
CRYPTOBOT_SECRET = os.environ.get("CRYPTOBOT_SECRET", "")
PUBLIC_URL       = "https://paygenbot1-production.up.railway.app"
PORT             = int(os.environ.get("PORT", "8080"))
ADMINS           = [x.strip() for x in os.environ.get("ADMINS", "9058978435").split(",") if x.strip()]

# --- MiniMax H3 + NSFW LoRA ---
MODEL_OWNER      = "bghira"
MODEL_NAME       = "minimax-h3-lora-test"
MODEL_VERSIONS = [
    "10f925efb0fc8fe56d26e0de4204f0c93c05b31b3efe8ba56e406e0c313c2fdf",
    "0051fd6cdb71ac35cb7c8fee9e7b94cf440f71b9856e6d75b847b434f78c13ea",
]
LORA_URL         = "https://huggingface.co/Sentinel7/h3/resolve/main/2834417/3446189/HMNSFW-Extreme-Realism.safetensors"
LORA_REPO        = "Sentinel7/h3"
LORA_FILE        = "2834417/3446189/HMNSFW-Extreme-Realism.safetensors"

# наборы параметров LoRA: имя -> поля
LORA_VARIANTS = [
    ("url",          {"lora": LORA_URL}),
    ("repo_file",    {"lora": LORA_REPO, "lora_file": LORA_FILE}),
    ("repo_colon",   {"lora": LORA_REPO + ":" + LORA_FILE}),
    ("repo",         {"lora": LORA_REPO}),
    ("url_trigger",  {"lora": LORA_URL, "lora_trigger": "hmnsfw"}),
]

# NSFW-дублёры (SDXL/Pony-класс) — используются, если LoRA к H3 не пристегнулась
NSFW_IMAGE_MODELS = [
    ("lucataco/realvisxl-v3-multi-controlnet-lora", None),
    ("stability-ai/stable-diffusion-xl", None),
    ("asiryan/realistic-vision-v5", None),
    ("lucataco/realistic-vision-v5.1", None),
]

LORA_SCALE       = 1.0
STEPS            = 20

FREE_GENS        = 3
PACK_GENS        = 100
PACK_USD         = 1.0

TG_API = "https://api.telegram.org/bot" + BOT_TOKEN
R8_API = "https://api.replicate.com/v1"
CB_API = "https://pay.crypt.bot/api"
DB_PATH = os.environ.get("DB_PATH", "/data/db.json")
_lock = threading.Lock()
JOBS = {}
_CHOSEN = {"lora": None, "nsfw": None}

# ==================== БАЗА ====================
def _db_load():
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"users": {}, "invoices": {}}

def _db_save(d):
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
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
        return requests.post(TG_API + "/" + method, json=data, timeout=40).json()
    except Exception as e:
        print("TG ERR", method, e, flush=True)
        return {}

def tg_send(chat_id, text, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if kb:
        p["reply_markup"] = kb
    return tg("sendMessage", **p)

def webapp_kb(uid):
    return {"inline_keyboard": [[
        {"text": "Открыть студию", "web_app": {"url": PUBLIC_URL + "/?uid=" + str(uid)}},
        {"text": "Пополнить 100 генераций", "callback_data": "buy"}
    ]]}

# ==================== REPLICATE ====================
def r8_headers():
    return {"Authorization": "Bearer " + REPLICATE_TOKEN,
            "Content-Type": "application/json"}

def snap_frames(n):
    n = int(n or 124)
    n = max(120, min(345, n))
    k = round((n - 5) / 17)
    return max(120, min(345, 17 * k + 5))

def snap_dim(v, d):
    try:
        v = int(v)
    except Exception:
        return d
    v = max(256, min(1536, v))
    return v // 32 * 32 or d

def _post_raw(payload):
    return requests.post(R8_API + "/predictions", headers=r8_headers(),
                         json=payload, timeout=60)

def _wait(pred):
    pid = pred["id"]
    t0 = time.time()
    while pred.get("status") not in ("succeeded", "failed", "canceled"):
        if time.time() - t0 > 900:
            raise RuntimeError("timeout")
        time.sleep(2)
        pred = requests.get(R8_API + "/predictions/" + pid, headers=r8_headers(), timeout=40).json()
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

def _try_lora_chain(inp_base, image):
    """Перебирает варианты LoRA и версии. Возвращает предсказание или None."""
    cur = _CHOSEN["lora"]
    order = ([cur] if cur else []) + [n for n, _ in LORA_VARIANTS if n != cur]
    names = dict(LORA_VARIANTS)

    for lname in order:
        base = dict(inp_base)
        base.update(names[lname])
        if name_is := (lname == "url_trigger"):
            base["trigger_word"] = "hmnsfw"
        if image:
            base.setdefault("image", image)

        # варианты параметров входного кадра
        for img_key in ([None, "image", "init_image", "image_url"] if image else [None]):
            b = dict(base)
            if img_key:
                b.pop("image", None)
                b[img_key] = image
            for ver in MODEL_VERSIONS:
                r = _post_raw({"version": ver, "input": b})
                if r.status_code == 422 and "disabled" in r.text.lower():
                    print("version disabled: " + ver[:8], flush=True)
                    continue
                # авто-фикс полей по тексту ошибки
                if r.status_code == 422:
                    low = r.text.lower()
                    b2 = dict(b)
                    if "resolution" in low or "aspect_ratio" in low:
                        b2.pop("width", None); b2.pop("height", None)
                        b2["aspect_ratio"] = "9:16"
                        b2["resolution"] = "720p"
                        r = _post_raw({"version": ver, "input": b2})
                if r.status_code == 422 and "lora_scale" in r.text.lower():
                    b2 = dict(b); b2.pop("lora_scale", None)
                    r = _post_raw({"version": ver, "input": b2})
                if r.status_code < 400:
                    _CHOSEN["lora"] = lname
                    print("LORA OK: " + lname + " / " + ver[:8] + (" / " + img_key if img_key else ""), flush=True)
                    return r.json()
                print("fail " + lname + " " + ver[:8] + ": " + r.text[:160], flush=True)

    # последний шанс: по имени модели, но всё равно с LoRA
    for lname in order:
        b = dict(inp_base)
        b.update(names[lname])
        r = requests.post(R8_API + "/models/" + MODEL_OWNER + "/" + MODEL_NAME + "/predictions",
                          headers=r8_headers(), json={"input": b}, timeout=60)
        if r.status_code < 400:
            _CHOSEN["lora"] = lname + "/model_name"
            print("LORA OK: " + _CHOSEN["lora"], flush=True)
            return r.json()
        print("fail model_name " + lname + ": " + r.text[:160], flush=True)
    return None

def _try_nsfw_fallback(prompt, image, w, h):
    """NSFW-модели-дублёры (SDXL/Pony). Возвращает url или None."""
    cur = _CHOSEN["nsfw"]
    cands = ([cur] if cur else []) + [(m, v) for m, v in NSFW_IMAGE_MODELS if m != cur]
    for model, ver in cands:
        payload = {
            "prompt": prompt + ", nsfw, realistic skin, detailed, masterpiece",
            "width": 768, "height": 1024, "num_inference_steps": 30,
            "guidance_scale": 7.0, "negative_prompt": "worst quality, blurry, text, watermark",
        }
        if image:
            payload["image"] = image
            payload["init_image"] = image
        try:
            if ver:
                r = requests.post(R8_API + "/predictions", headers=r8_headers(),
                                  json={"version": ver, "input": payload}, timeout=60)
            else:
                r = requests.post(R8_API + "/models/" + model + "/predictions",
                                  headers=r8_headers(), json={"input": payload}, timeout=60)
            if r.status_code >= 400:
                print("nsfw model fail " + model + ": " + r.text[:160], flush=True)
                continue
            url = _wait(r.json())
            _CHOSEN["nsfw"] = model
            print("NSFW FALLBACK: " + model, flush=True)
            return url
        except Exception as e:
            print("nsfw model err " + model + ": " + str(e)[:160], flush=True)
    return None

def run_replicate(prompt, image=None, frames=124, w=544, h=960, scale=LORA_SCALE, steps=STEPS, seed=None):
    inp = {
        "prompt": prompt,
        "lora_scale": float(scale),
        "width": snap_dim(w, 544),
        "height": snap_dim(h, 960),
        "num_frames": snap_frames(frames),
        "num_inference_steps": int(steps),
    }
    if seed is not None:
        inp["seed"] = int(seed)

    pred = _try_lora_chain(inp, image)
    if pred is not None:
        return _wait(pred)

    # LoRA не пристегнулась — идём на NSFW-дублёры
    url = _try_nsfw_fallback(prompt, image, w, h)
    if url:
        return url
    raise RuntimeError("no NSFW path worked: see logs for LORA OK / NSFW FALLBACK lines")

def gen_worker(job_id, uid, prompt, image, frames, w, h, scale, steps):
    try:
        url = run_replicate(prompt, image, frames, w, h, scale, steps)
        JOBS[job_id] = {"url": url}
    except Exception as e:
        refund_gen(uid)
        JOBS[job_id] = {"error": str(e)}

# ==================== CRYPTOBOT ====================
def cb(method, **data):
    try:
        return requests.post(CB_API + "/" + method,
                             headers={"Crypto-Pay-API-Token": CRYPTOBOT_TOKEN,
                                      "Content-Type": "application/json"},
                             json=data, timeout=30).json()
    except Exception as e:
        print("CB ERR", method, e, flush=True)
        return {}

def make_invoice(uid):
    res = cb("createInvoice", asset="USDT", amount=str(PACK_USD),
             description=str(PACK_GENS) + " generations (MiniMax H3)",
             payload=json.dumps({"uid": str(uid), "ts": int(time.time())}),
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

# ==================== АПДЕЙТЫ ====================
def handle_update(upd):
    cbq = upd.get("callback_query")
    msg = upd.get("message")
    if cbq:
        uid = cbq["from"]["id"]
        tg("answerCallbackQuery", callback_query_id=cbq["id"])
        data = cbq.get("data")
        if data == "buy":
            send_buy(uid)
        elif data == "check":
            d = db()
            u = d["users"].get(str(uid), {})
            tg_send(uid, "Balance: " + ("INF" if is_admin(uid) else str(u.get("gens", 0))), webapp_kb(uid))
        return
    if not msg:
        return
    uid = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        u = user(uid)
        tag = " [ADMIN]" if is_admin(uid) else ""
        bal = "INF" if is_admin(uid) else str(u["gens"])
        tg_send(uid, "GenBot" + tag + "\nMiniMax H3 + NSFW LoRA\n\nBalance: " + bal
                + "\n\nOpen the studio and type a prompt.", webapp_kb(uid))
        return

    if text.startswith("/balance"):
        u = user(uid)
        bal = "INF" if is_admin(uid) else str(u["gens"])
        tg_send(uid, "Balance: " + bal, webapp_kb(uid))
        return

    if text.startswith("/buy"):
        send_buy(uid)
        return

    if text.startswith("/studio"):
        tg_send(uid, "Studio:", webapp_kb(uid))
        return

    if text.startswith("/admin"):
        if not is_admin(uid):
            tg_send(uid, "Not admin.")
            return
        p = text.split()
        if len(p) >= 3 and p[1] == "add":
            arg = p[2]
            if ":" in arg:
                target, n = arg.split(":")[0], arg.split(":")[1]
            else:
                target, n = arg, "100"
            try:
                u2 = add_gens(target, int(n))
                tg_send(uid, "Added " + n + " for " + target + ". Balance: " + str(u2["gens"]))
            except Exception as e:
                tg_send(uid, "Error: " + str(e))
        elif len(p) >= 2 and p[1] == "stats":
            d = db()
            us = d["users"]
            tg_send(uid, "Users: " + str(len(us))
                    + "\nPaid: " + str(sum(x.get("paid", 0) for x in us.values()))
                    + "\nSpent: " + str(sum(x.get("spent", 0) for x in us.values())))
        else:
            tg_send(uid, "Commands:\n/admin add <uid>:<n>\n/admin stats")
        return

    tg_send(uid, "Open the studio with the button below.", webapp_kb(uid))

def send_buy(uid):
    try:
        inv = make_invoice(uid)
        url = inv.get("bot_invoice_url") or inv.get("pay_url") or inv.get("mini_app_invoice_url")
        kb = {"inline_keyboard": [[{"text": "Pay " + str(PACK_USD) + " USDT", "url": url}],
                                  [{"text": "Check payment", "callback_data": "check"}]]}
        tg_send(uid, "Pack: " + str(PACK_GENS) + " generations for " + str(PACK_USD) + " USDT.", kb)
    except Exception as e:
        tg_send(uid, "Pay error: " + str(e))

def poll_loop():
    offset = 0
    while True:
        try:
            r = requests.get(TG_API + "/getUpdates",
                             params={"offset": offset, "timeout": 30}, timeout=45).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception as e:
                    print("UPD ERR", e, flush=True)
        except Exception as e:
            print("POLL ERR", e, flush=True)
            time.sleep(3)

# ==================== СТУДИЯ ====================
app = Flask(__name__)

INDEX_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>GenBot</title>
<style>
body{margin:0;background:#0d0f14;color:#e9ecf4;font-family:-apple-system,Roboto,sans-serif;padding:14px 14px 90px}
h1{font-size:17px;margin:0 0 10px}
.bal{display:inline-block;background:#5b7cff;border-radius:999px;padding:6px 12px;font-size:13px;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(2,1fr);gap:10px;margin-top:12px}
.tile{background:#171b25;border:1px solid #252b3a;border-radius:14px;padding:14px 12px;text-align:left;color:#e9ecf4;font-size:14px;font-weight:600}
.tile small{display:block;font-weight:400;font-size:11px;color:#8b93a7;margin-top:3px}
.tile.on{border-color:#5b7cff}
.card{background:#171b25;border:1px solid #252b3a;border-radius:16px;padding:14px;margin-top:14px}
label{font-size:12px;color:#8b93a7;display:block;margin:8px 0 4px}
textarea{width:100%;min-height:110px;background:#0f131c;color:#e9ecf4;border:1px solid #252b3a;border-radius:12px;padding:12px;font-size:15px;box-sizing:border-box;resize:vertical}
select,input[type=number],input[type=file]{width:100%;box-sizing:border-box;background:#0f131c;color:#e9ecf4;border:1px solid #252b3a;border-radius:10px;padding:10px;font-size:14px}
.row{display:flex;gap:8px}
.row>div{flex:1}
.gen{width:100%;margin-top:14px;background:#5b7cff;color:#fff;border:0;border-radius:14px;padding:16px;font-size:16px;font-weight:700}
.gen:disabled{opacity:.5}
video{width:100%;border-radius:14px;margin-top:12px;background:#000}
img.out{width:100%;border-radius:14px;margin-top:12px}
.status{font-size:13px;color:#8b93a7;margin-top:10px;text-align:center}
.err{color:#ff6b6b}
nav{position:fixed;left:0;right:0;bottom:0;background:#0d0f14;border-top:1px solid #252b3a;padding:8px 10px;display:flex;gap:8px}
nav button{flex:1;background:#171b25;border:1px solid #252b3a;color:#e9ecf4;border-radius:12px;padding:11px;font-size:13px;font-weight:600}
nav button.pay{background:#5b7cff;border:0;color:#fff}
</style></head><body>
<h1>GenBot &middot; <span class="bal" id="bal">...</span></h1>
<div class="tiles" id="tiles"></div>
<div class="card">
  <label>Prompt</label>
  <textarea id="prompt" placeholder="cinematic scene, realistic skin, slow camera move"></textarea>
  <div class="row">
    <div><label>Frames 120-345</label><input id="frames" type="number" value="124" min="120" max="345"></div>
    <div><label>Resolution</label><select id="res">
      <option value="544x960">544x960 9:16</option>
      <option value="960x544">960x544 16:9</option>
      <option value="768x768">768x768 1:1</option>
    </select></div>
  </div>
  <div class="row">
    <div><label>LoRA scale</label><input id="scale" type="number" value="1.0" step="0.1" min="-4" max="4"></div>
    <div><label>Steps</label><input id="steps" type="number" value="20" min="1" max="50"></div>
  </div>
  <label>Photo (first frame)</label>
  <input id="image" type="file" accept="image/*">
  <button class="gen" id="go">Generate video</button>
  <div class="status" id="status"></div>
  <div id="out"></div>
</div>
<nav>
  <button onclick="document.getElementById('prompt').focus()">Prompt</button>
  <button id="balance">Balance</button>
  <button class="pay" id="buy">Top up 100</button>
</nav>
<script>
var uid = new URLSearchParams(location.search).get('uid') || '0';
var pr = document.getElementById('prompt');
var TILES = [
 {t:'Undress', s:'photo to video', p:'slowly takes off clothes, fabric sliding down, realistic skin texture, soft light, same face, slow push-in, natural motion', need:true, v:true},
 {t:'Video', s:'text to video', p:'cinematic scene, detailed, 4k, slow camera move', need:false, v:false},
 {t:'Shorts', s:'9:16 vertical', p:'vertical 9:16, close-up, alive facial expression, natural light', need:false, v:true},
 {t:'Face', s:'first frame', p:'same person, exact face match, slight smile, head movement', need:true, v:false},
 {t:'Pose', s:'new angle', p:'turns, changes pose, warm rim light, smooth move', need:false, v:false},
 {t:'Costume', s:'new outfit', p:'new outfit, fabric moving, studio light, high detail', need:false, v:false}
];
TILES.forEach(function(x){
  var b = document.createElement('button');
  b.className = 'tile';
  b.innerHTML = x.t + '<small>' + x.s + '</small>';
  b.onclick = function(){
    document.querySelectorAll('.tile').forEach(function(e){ e.classList.remove('on'); });
    b.classList.add('on');
    pr.value = x.p;
    if (x.v) document.getElementById('res').value = '544x960';
    if (x.need) document.getElementById('image').click();
    else document.getElementById('status').textContent = 'Photo will be used as first frame.';
  };
  document.getElementById('tiles').appendChild(b);
});
document.getElementById('image').onchange = function(){
  var f = this.files[0];
  if (f) document.getElementById('status').textContent = 'Photo attached: ' + f.name;
};
function load(){
  return fetch('/api/balance?uid=' + uid).then(function(r){ return r.json(); }).then(function(j){
    document.getElementById('bal').textContent = j.admin ? 'unlimited' : j.gens + ' left';
    return j;
  }).catch(function(){});
}
document.getElementById('buy').onclick = function(){
  fetch('/api/pay', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({uid: uid})})
  .then(function(r){ return r.json(); }).then(function(j){
    if (j.url) { window.open(j.url, '_blank'); document.getElementById('status').textContent = 'Pay and come back.'; }
    else { document.getElementById('status').textContent = j.error || 'Pay unavailable'; }
  });
};
function toDataURL(f){
  return new Promise(function(res){ var rd = new FileReader(); rd.onload = function(){ res(rd.result); }; rd.readAsDataURL(f); });
}
document.getElementById('go').onclick = function(){
  var prompt = pr.value.trim();
  var st = document.getElementById('status'), out = document.getElementById('out'), btn = document.getElementById('go');
  if (!prompt) { st.innerHTML = '<span class="err">Type a prompt</span>'; return; }
  var wh = document.getElementById('res').value.split('x');
  var f = document.getElementById('image').files[0];
  var prep = f ? toDataURL(f) : Promise.resolve(null);
  prep.then(function(image){
    btn.disabled = true; st.textContent = 'Starting...'; out.innerHTML = '';
    return fetch('/api/gen/start', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({uid: uid, prompt: prompt, frames: +document.getElementById('frames').value,
        w: +wh[0], h: +wh[1], scale: +document.getElementById('scale').value,
        steps: +document.getElementById('steps').value, image: image})});
  }).then(function(r){ return r.json(); }).then(function(j){
    if (j.error) { st.innerHTML = '<span class="err">' + j.error + '</span>'; btn.disabled = false; return; }
    st.textContent = 'Generating... 1-3 min';
    var t = setInterval(function(){
      fetch('/api/gen/status?job_id=' + j.job_id).then(function(r){ return r.json(); }).then(function(s){
        if (s.url) {
          clearInterval(t);
          var isImg = /\.(png|jpg|jpeg|webp)/i.test(s.url);
          out.innerHTML = isImg
            ? '<img class="out" src="' + s.url + '">'
            : '<video controls autoplay playsinline src="' + s.url + '"></video>';
          st.textContent = 'Done'; load(); btn.disabled = false;
        } else if (s.error) {
          clearInterval(t);
          st.innerHTML = '<span class="err">' + s.error + '</span>'; btn.disabled = false;
        }
      });
    }, 3000);
  }).catch(function(e){ st.innerHTML = '<span class="err">' + e + '</span>'; btn.disabled = false; });
};
document.getElementById('balance').onclick = function(){
  load().then(function(j){
    document.getElementById('status').textContent = 'Balance: ' + (j && j.admin ? 'unlimited' : (j ? j.gens + ' left' : '?'));
  });
};
load();
</script></body></html>"""

@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html; charset=utf-8")

@app.get("/api/balance")
def api_balance():
    uid = request.args.get("uid", "0")
    u = user(uid)
    return jsonify({"gens": u["gens"], "admin": is_admin(uid)})

@app.post("/api/gen/start")
def api_gen_start():
    body = request.get_json(silent=True) or {}
    uid = str(body.get("uid", "0"))
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "empty prompt"})
    if not take_gen(uid):
        return jsonify({"error": "No generations left"})
    jid = uuid.uuid4().hex
    JOBS[jid] = {"pending": True}
    threading.Thread(target=gen_worker, daemon=True, args=(
        jid, uid, prompt, body.get("image"), body.get("frames", 124),
        body.get("w", 544), body.get("h", 960),
        body.get("scale", LORA_SCALE), body.get("steps", STEPS))).start()
    return jsonify({"job_id": jid})

@app.get("/api/gen/status")
def api_gen_status():
    jid = request.args.get("job_id", "")
    return jsonify(JOBS.get(jid, {"pending": True}))

@app.post("/api/pay")
def api_pay():
    body = request.get_json(silent=True) or {}
    try:
        inv = make_invoice(str(body.get("uid", "0")))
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
            confirm_invoice(iid)
            return jsonify({"paid": True, "gens": user(uid)["gens"]})
        return jsonify({"paid": False})
    except Exception as e:
        return jsonify({"paid": False, "error": str(e)})

@app.post("/cryptobot/webhook")
def cb_webhook():
    if CRYPTOBOT_SECRET and request.headers.get("crypto-pay-api-secret", "") != CRYPTOBOT_SECRET:
        return jsonify({"ok": False}), 401
    upd = request.get_json(silent=True) or {}
    if upd.get("update_type") == "invoice_paid":
        iid = (upd.get("payload") or {}).get("invoice_id")
        uid, st = confirm_invoice(iid)
        if uid and st == "ok":
            tg_send(uid, "Paid. Added " + str(PACK_GENS) + " generations.", webapp_kb(uid))
    return jsonify({"ok": True})

if __name__ == "__main__":
    print("GenBot start, port " + str(PORT), flush=True)
    print("versions: " + ",".join(v[:8] for v in MODEL_VERSIONS), flush=True)
    print("token: " + (REPLICATE_TOKEN[:4] + "..." + REPLICATE_TOKEN[-4:] if REPLICATE_TOKEN else "EMPTY"), flush=True)
    print("bot token len: " + str(len(BOT_TOKEN)), flush=True)
    print("admins: " + str(ADMINS), flush=True)
    try:
        acc = requests.get(R8_API + "/account", headers=r8_headers(), timeout=20).json()
        print("replicate account: " + str(acc.get("username") or acc), flush=True)
    except Exception as e:
        print("account check failed: " + str(e), flush=True)
    try:
        tg("deleteWebhook", drop_pending_updates=False)
    except Exception as e:
        print("webhook cleanup: ", e, flush=True)
    threading.Thread(target=poll_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)
