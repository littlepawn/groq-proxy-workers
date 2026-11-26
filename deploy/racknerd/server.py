#!/usr/bin/env python3
"""Groq 反代（RackNerd 自建，零第三方依赖，Python 3.9 标准库）

入站：cloudflared Tunnel -> http://127.0.0.1:18790
出站：api.groq.com（本机美国 IP，Groq 来源校验通过）

路由：
  GET  /health                     池状态（不含完整 key）
  GET  /admin                      号池后台（未登录=登录页，已登录=管理台）
  POST /admin/login                表单登录（密码 = env.PROXY_TOKEN）
  POST /admin/logout               退出
  GET  /admin/api/state            池状态（含 id 与掩码）
  POST /admin/api/test             逐 key 探活
  POST /admin/api/keys/add         加 key（body {"keys": "gsk_a,gsk_b"}）
  POST /admin/api/keys/delete      删 key（body {"id": "..."}）
  ANY  /openai/v1/*                -> https://api.groq.com/openai/v1/*
  ANY  /v1/*                       -> https://api.groq.com/openai/v1/*

鉴权（API）：Authorization: Bearer <PROXY_TOKEN>，或 x-proxy-token 头，或 ?token=。
鉴权（后台）：登录后 cookie，或 Authorization: Bearer <PROXY_TOKEN>。
      未设置 PROXY_TOKEN 时 API 不做鉴权（不建议），后台整体关闭。

key 池：优先 RELAY_KEYS_FILE（后台增删后的持久化结果），不存在时回退 env.GROQ_KEYS。
轮换：429 / 401 / 403 / 5xx 时换下一把 key 重试，最多 len(keys) 次。
流式：SSE 逐块透传并 flush。
"""

import hashlib
import hmac
import html
import http.client
import json
import math
import os
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = "api.groq.com"
PORT = int(os.environ.get("PORT", "18790"))
BIND = os.environ.get("BIND", "127.0.0.1")
PROXY_TOKEN = os.environ.get("PROXY_TOKEN", "").strip()
# ProtectSystem=full 下 /etc 只读，因此后台的持久化落 /opt（可写）
KEYS_FILE = os.environ.get("RELAY_KEYS_FILE", "/opt/groq-relay/keys.json")
SESSION_SALT = "groq-relay-admin-v1"
SESSION_COOKIE = "gr_admin"
SESSION_TTL = 7 * 86400
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(32 * 1024 * 1024)))
MEM_RETRY_LIMIT = int(os.environ.get("MEM_RETRY_LIMIT", str(8 * 1024 * 1024)))
UPSTREAM_CONNECT_TIMEOUT = int(os.environ.get("UPSTREAM_CONNECT_TIMEOUT", "30"))
UPSTREAM_READ_TIMEOUT = int(os.environ.get("UPSTREAM_READ_TIMEOUT", "300"))
MAX_TRANSIENT_RETRIES = 2
COOLDOWN_401 = 600
COOLDOWN_403 = 300
COOLDOWN_429_DEFAULT = 30
COOLDOWN_429_MAX = 3600
ERR_SNIPPET_MAX = 4096
SSL_CTX = ssl.create_default_context()
RETRY_STATUS = {401, 403, 408, 409, 429, 500, 502, 503, 504}
HOP_HEADERS = {
    "host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "authorization", "x-proxy-token", "cf-connecting-ip", "cf-ray", "cf-ipcountry",
    "cf-visitor", "cdn-loop", "x-forwarded-for", "x-forwarded-proto", "x-real-ip",
    # 不透传 Accept-Encoding：本反代逐块透传原始字节、且在响应侧剥掉 Content-Encoding，
    # 若让上游压缩，客户端会拿到压缩体却看不到头（实测导致 json 解析报 UnicodeDecodeError）。
    "accept-encoding",
}

_lock = threading.Lock()
_rr = [0]
_usage = {}  # key_id -> {"ok": n, "err": n, "last": ts, "last_err": str}
_cooldown = {}  # (key_id, scope) -> {"until": float_ts, "reason": str}


class _PayloadTooLarge(Exception):
    pass


def kid(k):
    """key 的稳定短 id（只在本机出现，不泄露 key 本身）"""
    return hashlib.sha256(k.encode()).hexdigest()[:12]


def _clean_keys(items):
    out, seen = [], set()
    for k in items:
        k = (k or "").strip()
        if not k.startswith("gsk_") or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


def load_keys():
    """优先持久化文件，回退 env.GROQ_KEYS"""
    try:
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        keys = _clean_keys(saved.get("keys", []))
        if keys:
            return keys
    except FileNotFoundError:
        pass
    except Exception as e:
        sys.stderr.write("WARN: 读取 %s 失败：%r\n" % (KEYS_FILE, e))
    raw = os.environ.get("GROQ_KEYS", "")
    return _clean_keys(re.split(r"[,\n\s]+", raw))


KEYS = load_keys()


def persist():
    """把当前池原子写入 KEYS_FILE（600）"""
    payload = json.dumps({"keys": list(KEYS), "updated": int(time.time())}, ensure_ascii=False)
    tmp = KEYS_FILE + ".tmp"
    d = os.path.dirname(KEYS_FILE)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, KEYS_FILE)


def mask(k):
    # 仅 ASCII：该值会写进 HTTP 头，非 latin-1 字符会让 send_header 抛异常
    return f"{k[:7]}...{k[-4:]}" if len(k) > 14 else "gsk_..."


def _parse_duration(val):
    """解析纯数字秒数或 Go duration（如 1m30s / 500ms）"""
    if not val:
        return None
    s = str(val).strip().lower()
    try:
        return float(s)
    except ValueError:
        pass
    matches = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", s)
    if not matches:
        return None
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    total = sum(float(num) * scale[unit] for num, unit in matches)
    return total if total > 0 else None


def _cooldown_429(resp):
    """从 429 响应头提取冷却秒数，钳位到 [1, COOLDOWN_429_MAX]"""
    ra = _parse_duration(resp.getheader("Retry-After"))
    if ra and ra > 0:
        return min(max(ra, 1.0), float(COOLDOWN_429_MAX))

    req_reset = _parse_duration(resp.getheader("x-ratelimit-reset-requests"))
    tok_reset = _parse_duration(resp.getheader("x-ratelimit-reset-tokens"))
    req_rem = resp.getheader("x-ratelimit-remaining-requests")
    tok_rem = resp.getheader("x-ratelimit-remaining-tokens")

    chosen = None
    if req_rem is not None and req_rem.strip() == "0" and req_reset and req_reset > 0:
        chosen = req_reset
    elif tok_rem is not None and tok_rem.strip() == "0" and tok_reset and tok_reset > 0:
        chosen = tok_reset
    else:
        cands = [x for x in (req_reset, tok_reset) if x and x > 0]
        if cands:
            chosen = max(cands)

    if chosen is None:
        chosen = float(COOLDOWN_429_DEFAULT)
    return min(max(chosen, 1.0), float(COOLDOWN_429_MAX))


def set_cooldown(key, scope, seconds, reason):
    until = time.time() + max(float(seconds), 1.0)
    k_id = kid(key)
    with _lock:
        prev = _cooldown.get((k_id, scope))
        if prev and prev["until"] > until:
            until = prev["until"]
        _cooldown[(k_id, scope)] = {"until": until, "reason": reason}


def clear_cooldown(key, scope=None):
    k_id = kid(key)
    with _lock:
        if scope is None:
            for item in [k for k in _cooldown if k[0] == k_id]:
                _cooldown.pop(item, None)
        else:
            _cooldown.pop((k_id, scope), None)
            _cooldown.pop((k_id, "*"), None)


def _key_cooldown_until(k_id, model, now):
    """在 _lock 内调用：清理过期冷却并返回仍在生效的最大截止时间戳"""
    scopes = ["*"] + ([model] if model else [])
    max_until = 0.0
    for sc in scopes:
        entry = _cooldown.get((k_id, sc))
        if not entry:
            continue
        if entry["until"] <= now:
            _cooldown.pop((k_id, sc), None)
        elif entry["until"] > max_until:
            max_until = entry["until"]
    return max_until


def _cooldown_summary(k_id, now):
    """在 _lock 内调用：返回某把 key 当前有效冷却的简短描述"""
    active = []
    for (item_id, sc), entry in list(_cooldown.items()):
        if item_id != k_id:
            continue
        if entry["until"] <= now:
            _cooldown.pop((item_id, sc), None)
            continue
        rem = int(math.ceil(entry["until"] - now))
        label = entry["reason"] if sc == "*" else f"{entry['reason']}({sc})"
        active.append(f"{label}: {rem}s")
    return ", ".join(active)


def _extract_model(content_type, body, is_file):
    ct = (content_type or "").lower()
    if "application/json" in ct and not is_file and body:
        try:
            obj = json.loads(bytes(body).decode("utf-8", "replace"))
            m = obj.get("model")
            return m.strip() if isinstance(m, str) else ""
        except Exception:
            return ""
    if "multipart/form-data" in ct and body:
        try:
            if is_file:
                body.seek(0)
                head = body.read(8192)
                body.seek(0, os.SEEK_END)
                size = body.tell()
                tail = b""
                if size > 8192:
                    body.seek(max(0, size - 4096))
                    tail = body.read(4096)
                body.seek(0)
                sample = head + b"\n" + tail
            else:
                raw = bytes(body)
                sample = raw[:8192] + (b"\n" + raw[-4096:] if len(raw) > 8192 else b"")
            m = re.search(rb'name="model"\r?\n\r?\n([^\r\n]+)', sample)
            if m:
                return m.group(1).decode("utf-8", "replace").strip()
        except Exception:
            if is_file:
                try:
                    body.seek(0)
                except Exception:
                    pass
    return ""


def pick(model=""):
    """在锁内按轮转顺序返回可用 key 快照及全池冷却时的最短等待秒数"""
    with _lock:
        if not KEYS:
            return [], 0.0
        n = len(KEYS)
        start = _rr[0] % n
        _rr[0] = (_rr[0] + 1) % n
        ordered = [KEYS[(start + i) % n] for i in range(n)]
        now = time.time()
        ready = []
        min_wait = None
        for k in ordered:
            until = _key_cooldown_until(kid(k), model, now)
            if until > now:
                wait = until - now
                if min_wait is None or wait < min_wait:
                    min_wait = wait
            else:
                ready.append(k)
        return ready, (min_wait or 0.0)


def note(key, ok, err_msg=""):
    with _lock:
        s = _usage.setdefault(kid(key), {"ok": 0, "err": 0, "last": 0, "last_err": ""})
        s["ok" if ok else "err"] += 1
        s["last"] = int(time.time())
        s["last_err"] = "" if ok else err_msg


def map_path(path):
    """把入站路径映射成上游路径"""
    p = path.split("?")[0]
    q = ("?" + path.split("?", 1)[1]) if "?" in path else ""
    if p == "/openai/v1" or p.startswith("/openai/v1/"):
        return p + q
    if p == "/v1" or p.startswith("/v1/"):
        return "/openai" + p + q
    return p + q


def session_value():
    return hashlib.sha256((SESSION_SALT + ":" + PROXY_TOKEN).encode()).hexdigest()


LOGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>groq-relay · 登录</title><style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e1116;
color:#e6edf3;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
.box{width:min(92vw,340px)}
h1{font-size:18px;font-weight:600;margin:0 0 4px}
.sub{color:#8b949e;font-size:13px;margin:0 0 22px}
input{width:100%;padding:11px 12px;border-radius:8px;border:1px solid #30363d;background:#161b22;
color:#e6edf3;font-size:15px;outline:none}
input:focus{border-color:#388bfd;box-shadow:0 0 0 3px rgba(56,139,253,.15)}
button{margin-top:12px;width:100%;padding:11px;border:0;border-radius:8px;background:#238636;
color:#fff;font-size:15px;font-weight:600;cursor:pointer}
button:hover{background:#2ea043}
.err{margin-top:12px;color:#f85149;font-size:13px}
</style></head><body><form class="box" method="post" action="/admin/login">
<h1>groq-relay</h1><p class="sub">号池管理后台</p>
<input type="password" name="pwd" placeholder="管理密码" autofocus autocomplete="current-password">
<button type="submit">登录</button>
__ERR__
</form></body></html>"""

ADMIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>groq-relay · 号池</title><style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0e1116;color:#e6edf3;
font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
main{max-width:940px;margin:0 auto;padding:26px 20px 60px}
header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:20px}
h1{font-size:19px;margin:0;font-weight:650}
h1 small{color:#8b949e;font-weight:400;font-size:13px;margin-left:8px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin-bottom:22px}
.card{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:12px 14px}
.card b{display:block;font-size:22px;font-weight:650;letter-spacing:-.5px}
.card span{color:#8b949e;font-size:12px}
section{background:#161b22;border:1px solid #30363d;border-radius:10px;margin-bottom:16px;overflow:hidden}
h2{font-size:13px;font-weight:600;color:#8b949e;margin:0;padding:11px 16px;border-bottom:1px solid #30363d;
text-transform:uppercase;letter-spacing:.4px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:10px 16px;border-bottom:1px solid #21262d;font-size:13px}
th{color:#8b949e;font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;color:#79c0ff}
.ok{color:#3fb950}.err{color:#f85149}.muted{color:#6e7681}
td button{background:transparent;border:1px solid #30363d;color:#f85149;border-radius:6px;
padding:4px 10px;font-size:12px;cursor:pointer}
td button:hover{background:#3d1418;border-color:#f85149}
textarea{width:100%;min-height:76px;background:#0d1117;border:0;border-top:1px solid #30363d;
color:#e6edf3;padding:12px 16px;font:12.5px/1.6 ui-monospace,Menlo,monospace;resize:vertical;outline:none}
.actions{display:flex;gap:8px;padding:12px 16px;border-top:1px solid #30363d;flex-wrap:wrap}
.actions button{border:0;border-radius:7px;padding:8px 14px;font-size:13px;font-weight:600;cursor:pointer;
background:#238636;color:#fff}
.actions button.ghost{background:#21262d;color:#c9d1d9}
.actions button:hover{filter:brightness(1.12)}
#msg{padding:0 16px 12px;font-size:13px;min-height:18px}
footer{color:#6e7681;font-size:12px;margin-top:18px}
</style></head><body><main>
<header><h1>groq-relay<small>号池后台</small></h1>
<button class="ghost" id="out" style="background:#21262d;color:#c9d1d9;border:0;border-radius:7px;
padding:7px 13px;font-size:13px;cursor:pointer">退出</button></header>
<div class="cards">
<div class="card"><b id="n">-</b><span>池内 key</span></div>
<div class="card"><b id="authn">-</b><span>API 鉴权</span></div>
<div class="card"><b id="up">-</b><span>上游</span></div>
</div>
<section><h2>Key 池</h2>
<table><thead><tr><th>Key</th><th>成功</th><th>失败</th><th>状态</th><th>最近</th><th></th></tr></thead>
<tbody id="rows"><tr><td colspan="6" class="muted">加载中…</td></tr></tbody></table>
<div class="actions"><button class="ghost" id="test">逐 key 探活</button>
<button class="ghost" id="reload">刷新</button></div><div id="msg"></div></section>
<section><h2>添加 Key</h2>
<textarea id="inp" placeholder="粘贴 gsk_ 开头的 key，逗号或换行分隔，可一次多个"></textarea>
<div class="actions"><button id="add">添加</button></div></section>
<footer>持久化：__KEYS_FILE__ · 只显示掩码，完整 key 不离开服务器</footer>
</main><script>
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function say(t,cls){const m=$('msg');m.textContent=t||'';m.className=cls||'';}
async function load(){
  const r=await fetch('/admin/api/state');
  if(r.status===401){location.href='/admin';return;}
  const d=await r.json();
  $('n').textContent=d.pool_size; $('authn').textContent=d.auth_required?'开':'关';
  $('up').textContent=d.upstream;
  if(!d.keys.length){$('rows').innerHTML='<tr><td colspan="6" class="muted">池是空的，先添加 key</td></tr>';return;}
  $('rows').innerHTML=d.keys.map((k,i)=>{
    const u=d.usage[k.id]||{};
    const last=u.last?new Date(u.last*1000).toLocaleString('zh-CN',{hour12:false}):'—';
    const st=u.cooldown?('<span class="err">冷却 '+esc(u.cooldown)+'</span>'):(u.last_err?('<span class="muted">'+esc(u.last_err)+'</span>'):'<span class="ok">正常</span>');
    return '<tr><td><code>'+esc(k.mask)+'</code></td>'+
      '<td class="ok">'+(u.ok||0)+'</td><td class="err">'+(u.err||0)+'</td>'+
      '<td>'+st+'</td><td class="muted">'+esc(last)+'</td>'+
      '<td><button data-id="'+esc(k.id)+'">删除</button></td></tr>';
  }).join('');
  $('rows').querySelectorAll('button[data-id]').forEach(b=>b.onclick=()=>del(b.dataset.id));
}
async function del(id){
  if(!confirm('从池里移除这把 key？'))return;
  const r=await fetch('/admin/api/keys/delete',{method:'POST',headers:{'content-type':'application/json'},
    body:JSON.stringify({id})});
  if(r.ok){say('已删除','ok')}else{say('删除失败：'+(await r.text()),'err')}
  load();
}
$('add').onclick=async()=>{
  const raw=$('inp').value.trim(); if(!raw){say('先粘贴 key','err');return;}
  const r=await fetch('/admin/api/keys/add',{method:'POST',headers:{'content-type':'application/json'},
    body:JSON.stringify({keys:raw})});
  const d=await r.json().catch(()=>({}));
  if(r.ok){say('添加 '+(d.added||0)+' 把，当前 '+d.pool_size+' 把','ok');$('inp').value=''}
  else{say('失败：'+(d.error?.message||r.status),'err')}
  load();
};
$('test').onclick=async()=>{
  say('探活中，可能需要十几秒…');
  const r=await fetch('/admin/api/test',{method:'POST'});
  const d=await r.json().catch(()=>({}));
  if(!r.ok){say('探活失败','err');return;}
  say(d.results.map(x=>x.mask+' → '+x.status).join('　'),'');
  load();
};
$('reload').onclick=()=>{say('');load()};
$('out').onclick=async()=>{await fetch('/admin/logout',{method:'POST'});location.href='/admin'};
load();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "groq-relay"
    sys_version = ""

    def log_message(self, fmt, *args):  # 只记方法/路径/状态，不记头
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def _read_small_bytes(self):
        if (self.headers.get("Transfer-Encoding", "") or "").lower() == "chunked":
            buf = bytearray()
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline(65536)
                    break
                buf += self.rfile.read(size)
                self.rfile.readline(65536)
            return bytes(buf)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _read_body(self):
        """分块读取请求体：<= MEM_RETRY_LIMIT 存内存，超出转临时文件，超过 MAX_BODY_BYTES 抛 _PayloadTooLarge"""
        is_chunked = (self.headers.get("Transfer-Encoding", "") or "").lower() == "chunked"
        if not is_chunked:
            cl = int(self.headers.get("Content-Length") or 0)
            if cl > MAX_BODY_BYTES:
                raise _PayloadTooLarge()
        buf = bytearray()
        tmp = None
        total = 0

        def append_chunk(chunk):
            nonlocal tmp, total
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                if tmp is not None:
                    tmp.close()
                raise _PayloadTooLarge()
            if tmp is None:
                if len(buf) + len(chunk) <= MEM_RETRY_LIMIT:
                    buf.extend(chunk)
                else:
                    tmp = tempfile.TemporaryFile()
                    if buf:
                        tmp.write(buf)
                        buf.clear()
                    tmp.write(chunk)
            else:
                tmp.write(chunk)

        try:
            if is_chunked:
                while True:
                    line = self.rfile.readline(65536).strip()
                    if not line:
                        break
                    size = int(line.split(b";")[0], 16)
                    if size == 0:
                        self.rfile.readline(65536)
                        break
                    rem = size
                    while rem > 0:
                        part = self.rfile.read(min(rem, 65536))
                        if not part:
                            break
                        append_chunk(part)
                        rem -= len(part)
                    self.rfile.readline(65536)
            else:
                rem = int(self.headers.get("Content-Length") or 0)
                while rem > 0:
                    part = self.rfile.read(min(rem, 65536))
                    if not part:
                        break
                    append_chunk(part)
                    rem -= len(part)
        except Exception:
            if tmp is not None:
                tmp.close()
            raise

        if tmp is not None:
            tmp.seek(0)
            return tmp, total, True
        return bytes(buf), total, False

    def _authorized(self):
        if not PROXY_TOKEN:
            return True
        h = self.headers.get("Authorization", "")
        tok = ""
        if h.lower().startswith("bearer "):
            tok = h[7:].strip()
        if not tok:
            tok = (self.headers.get("x-proxy-token") or "").strip()
        if not tok:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tok = (qs.get("token") or [""])[0]
        return hmac.compare_digest(tok, PROXY_TOKEN)

    def _admin_ok(self):
        """后台会话：cookie 或 Bearer token；未配置 PROXY_TOKEN 时后台关闭"""
        if not PROXY_TOKEN:
            return False
        want = session_value()
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            name, val = part.split("=", 1)
            if name == SESSION_COOKIE:
                if hmac.compare_digest(val, want):
                    return True
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip(), PROXY_TOKEN):
            return True
        return False

    def _html(self, code, body, extra=None):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _json(self, code, obj, extra=None):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def _state(self, admin=False):
        """admin=True 给后台（带 id，便于按 id 删除）；否则保持 /health 的历史形状（只有掩码）"""
        now = time.time()
        with _lock:
            if admin:
                keys = [{"id": kid(k), "mask": mask(k)} for k in KEYS]
                usage = {}
                for k in KEYS:
                    k_id = kid(k)
                    u = dict(_usage.get(k_id, {"ok": 0, "err": 0, "last": 0, "last_err": ""}))
                    u.setdefault("last_err", "")
                    u["cooldown"] = _cooldown_summary(k_id, now)
                    usage[k_id] = u
            else:
                keys = [mask(k) for k in KEYS]
                usage = {}
                for k in KEYS:
                    u = dict(_usage.get(kid(k), {"ok": 0, "err": 0, "last": 0}))
                    usage[mask(k)] = {"ok": u.get("ok", 0), "err": u.get("err", 0), "last": u.get("last", 0)}
        return {
            "ok": True,
            "pool_size": len(KEYS),
            "keys": keys,
            "usage": usage,
            "auth_required": bool(PROXY_TOKEN),
            "upstream": UPSTREAM,
        }

    # ---------- /admin ----------

    def _admin_get(self, p):
        if p == "/admin" or p == "/admin/":
            if self._admin_ok():
                return self._html(200, ADMIN_HTML.replace("__KEYS_FILE__", html.escape(KEYS_FILE)))
            return self._html(200, LOGIN_HTML.replace("__ERR__", ""))
        if p == "/admin/api/state":
            if not self._admin_ok():
                return self._json(401, {"error": {"message": "not signed in", "type": "auth"}})
            return self._json(200, self._state(admin=True))
        return self._json(404, {"error": {"message": "not found", "type": "admin"}})

    def _admin_post(self, p):
        if p == "/admin/login":
            return self._login()
        if not self._admin_ok():
            return self._json(401, {"error": {"message": "not signed in", "type": "auth"}})
        if p == "/admin/logout":
            return self._redirect(302, "/admin", [(
                "Set-Cookie", "%s=; Path=/admin; Max-Age=0; HttpOnly; Secure; "
                              "SameSite=Lax" % SESSION_COOKIE)])
        if p == "/admin/api/keys/add":
            return self._keys_add()
        if p == "/admin/api/keys/delete":
            return self._keys_delete()
        if p == "/admin/api/test":
            return self._keys_test()
        return self._json(404, {"error": {"message": "not found", "type": "admin"}})

    def _login(self):
        if not PROXY_TOKEN:
            return self._html(503, LOGIN_HTML.replace(
                "__ERR__", '<p class="err">未配置 PROXY_TOKEN，后台已关闭</p>'))
        raw = self._read_small_bytes().decode("utf-8", "replace")
        pwd = (urllib.parse.parse_qs(raw).get("pwd") or [""])[0].strip()
        if not pwd or not hmac.compare_digest(pwd, PROXY_TOKEN):
            return self._html(401, LOGIN_HTML.replace(
                "__ERR__", '<p class="err">密码不对，重试一次</p>'))
        cookie = "%s=%s; Path=/admin; Max-Age=%d; HttpOnly; Secure; SameSite=Lax" % (
            SESSION_COOKIE, session_value(), SESSION_TTL)
        return self._redirect(302, "/admin", [("Set-Cookie", cookie)])

    def _redirect(self, code, location, extra=None):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()

    def _json_body(self):
        try:
            return json.loads(self._read_small_bytes().decode("utf-8", "replace") or "{}")
        except Exception:
            return {}

    def _keys_add(self):
        data = self._json_body()
        raw = data.get("keys") or ""
        if isinstance(raw, list):
            raw = "\n".join(str(x) for x in raw)
        incoming = _clean_keys(re.split(r"[,\n\s]+", str(raw)))
        if not incoming:
            return self._json(400, {"error": {"message": "没有可用的 gsk_ key", "type": "input"}})
        added = 0
        with _lock:
            for k in incoming:
                if k not in KEYS:
                    KEYS.append(k)
                    added += 1
            persist()
            n = len(KEYS)
        return self._json(200, {"ok": True, "added": added, "pool_size": n})

    def _keys_delete(self):
        data = self._json_body()
        target = str(data.get("id") or "").strip()
        if not target:
            return self._json(400, {"error": {"message": "缺少 id", "type": "input"}})
        with _lock:
            keep = [k for k in KEYS if kid(k) != target]
            removed = len(KEYS) - len(keep)
            if not removed:
                return self._json(404, {"error": {"message": "没有这把 key", "type": "input"}})
            KEYS[:] = keep
            _usage.pop(target, None)
            for ck in [c for c in _cooldown if c[0] == target]:
                _cooldown.pop(ck, None)
            persist()
            n = len(KEYS)
        return self._json(200, {"ok": True, "removed": removed, "pool_size": n})

    def _keys_test(self):
        with _lock:
            snapshot = [(kid(k), mask(k), k) for k in KEYS]
        results = []

        def probe(item):
            iid, mk, key = item
            code, note_txt = 0, ""
            conn = http.client.HTTPSConnection(UPSTREAM, 443, timeout=20, context=SSL_CTX)
            try:
                conn.request("GET", "/openai/v1/models", headers={
                    "Authorization": "Bearer " + key, "Host": UPSTREAM, "User-Agent": "groq-relay"})
                resp = conn.getresponse()
                code = resp.status
                resp.read(200)
            except Exception as e:
                code = 0
                note_txt = str(e)[:120]
            finally:
                conn.close()
            ok = 200 <= code < 300
            if ok:
                clear_cooldown(key)
                note(key, True)
            else:
                if code == 401:
                    set_cooldown(key, "*", COOLDOWN_401, "401")
                elif code == 403:
                    set_cooldown(key, "*", COOLDOWN_403, "403")
                note(key, False, str(code or note_txt or "error"))
            results.append({"id": iid, "mask": mk, "status": code or note_txt or "error"})
            return results[-1]

        threads = [threading.Thread(target=probe, args=(it,)) for it in snapshot]
        for t in threads:
            t.start()
        for t in threads:
            t.join(25)
        order = {iid: i for i, (iid, _, _) in enumerate(snapshot)}
        results.sort(key=lambda r: order.get(r["id"], 999))
        return self._json(200, {"ok": True, "results": results})

    # ---------- /health 与代理 ----------

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/health", "/"):
            if not self._authorized():
                return self._json(401, {"error": {"message": "invalid proxy token", "type": "auth"}})
            return self._json(200, self._state())
        if p == "/admin" or p.startswith("/admin/"):
            return self._admin_get(p)
        self._relay("GET")

    def do_POST(self):
        p = self.path.split("?")[0]
        if p.startswith("/admin/"):
            return self._admin_post(p)
        self._relay("POST")

    def do_PUT(self):
        self._relay("PUT")

    def do_DELETE(self):
        self._relay("DELETE")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _relay(self, method):
        if not self._authorized():
            return self._json(401, {"error": {"message": "invalid proxy token", "type": "auth"}})
        if not KEYS:
            return self._json(500, {"error": {"message": "no groq key configured", "type": "config"}})

        try:
            body, body_len, is_file = self._read_body()
        except _PayloadTooLarge:
            return self._json(413, {"error": {"message": f"request body exceeds {MAX_BODY_BYTES} bytes", "type": "invalid_request_error"}})

        try:
            model = _extract_model(self.headers.get("Content-Type", ""), body, is_file)
            ready, min_wait = pick(model)
            if not ready:
                if not KEYS:
                    return self._json(500, {"error": {"message": "no groq key configured", "type": "config"}})
                wait_sec = max(1, int(math.ceil(min_wait)))
                return self._json(
                    429,
                    {"error": {"message": f"all keys cooling down, retry after {wait_sec}s", "type": "rate_limit_error"}},
                    extra=[("Retry-After", str(wait_sec))],
                )

            path = map_path(self.path)
            last = None
            transient_err = 0

            for attempt, key in enumerate(ready):
                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
                headers["Authorization"] = f"Bearer {key}"
                headers["Host"] = UPSTREAM
                if body_len:
                    headers["Content-Length"] = str(body_len)
                if is_file:
                    body.seek(0)

                conn = http.client.HTTPSConnection(UPSTREAM, 443, timeout=UPSTREAM_CONNECT_TIMEOUT, context=SSL_CTX)
                try:
                    req_body = body if body_len else None
                    conn.request(method, path, body=req_body, headers=headers)
                    resp = conn.getresponse()
                except Exception as e:
                    conn.close()
                    note(key, False, "network")
                    last = (502, {"error": {"message": f"upstream error: {e}", "type": "network"}}, None)
                    transient_err += 1
                    if transient_err > MAX_TRANSIENT_RETRIES:
                        break
                    continue

                if resp.status in RETRY_STATUS and attempt < len(ready) - 1:
                    snippet = resp.read(ERR_SNIPPET_MAX)
                    ra_hdr = resp.getheader("Retry-After")
                    status = resp.status
                    if status == 429:
                        wait = _cooldown_429(resp)
                        resp.close()
                        conn.close()
                        set_cooldown(key, model or "*", wait, "429")
                        note(key, False, f"429({model})" if model else "429")
                        last = (status, snippet, ra_hdr)
                        continue
                    resp.close()
                    conn.close()
                    if status in (401, 403):
                        set_cooldown(key, "*", COOLDOWN_401 if status == 401 else COOLDOWN_403, str(status))
                        note(key, False, str(status))
                        last = (status, snippet, ra_hdr)
                        continue
                    note(key, False, str(status))
                    last = (status, snippet, ra_hdr)
                    transient_err += 1
                    if transient_err > MAX_TRANSIENT_RETRIES:
                        break
                    continue

                # 走到这里：非重试状态（2xx / 400 / 404 等），或最后一把 key 也返回了重试状态
                if resp.status == 429:
                    wait = _cooldown_429(resp)
                    set_cooldown(key, model or "*", wait, "429")
                    note(key, False, f"429({model})" if model else "429")
                elif resp.status in (401, 403):
                    set_cooldown(key, "*", COOLDOWN_401 if resp.status == 401 else COOLDOWN_403, str(resp.status))
                    note(key, False, str(resp.status))
                elif resp.status in RETRY_STATUS:
                    note(key, False, str(resp.status))
                else:
                    if 200 <= resp.status < 300:
                        clear_cooldown(key, model or None)
                    note(key, True)

                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.settimeout(UPSTREAM_READ_TIMEOUT)
                    except Exception:
                        pass

                # 逐块透传（SSE 需要即时 flush）
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() in ("transfer-encoding", "connection", "content-length",
                                     "content-encoding", "keep-alive"):
                        continue
                    self.send_header(k, v)
                self.send_header("X-Relay-Key", mask(key))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    while True:
                        chunk = resp.read(2048)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    resp.close()
                    conn.close()
                return

            # 全部尝试都失败
            if isinstance(last, tuple):
                code, payload, ra_hdr = last
                extra = [("Retry-After", ra_hdr)] if ra_hdr else None
                try:
                    obj = json.loads(payload) if isinstance(payload, (bytes, bytearray)) else payload
                except Exception:
                    msg = payload.decode(errors="replace") if isinstance(payload, (bytes, bytearray)) else str(payload)
                    obj = {"error": {"message": msg, "type": "upstream"}}
                return self._json(code, obj, extra=extra)
            return self._json(502, {"error": {"message": "all keys failed", "type": "upstream"}})
        finally:
            if is_file:
                try:
                    body.close()
                except Exception:
                    pass


def main():
    if not KEYS:
        sys.stderr.write("WARN: key 池为空（keys.json 与 GROQ_KEYS 都没有），请求将返回 500\n")
    if not PROXY_TOKEN:
        sys.stderr.write("WARN: PROXY_TOKEN 未设置，/admin 已关闭\n")
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f"groq-relay listening on {BIND}:{PORT}, keys={len(KEYS)}, "
                     f"auth={'on' if PROXY_TOKEN else 'off'}, admin={'on' if PROXY_TOKEN else 'off'}\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()
