#!/usr/bin/env python3
"""快影自动追剧本机设置页。仅用于配置、授权和查看本机运行记录。"""
from __future__ import annotations

import json
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import auth
from core import (DRIVES, DRIVE_NAMES, add_subscription, init_config, list_subscriptions,
                  load_config, recent_activity, remove_subscription, run_once, save_config,
                  list_shares)

TOKEN_FILE = Path(__file__).resolve().parent / "data" / "ui-token.txt"
RUN_LOCK = threading.Lock()

PAGE = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>快影自动追剧</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--text:#20242b;--muted:#737b87;--blue:#356df3;--line:#e7eaf0;--green:#15803d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.6 system-ui,-apple-system,"Microsoft YaHei",sans-serif}
main{max-width:1050px;margin:auto;padding:28px 18px 60px}h1{font-size:28px;margin:0}h2{font-size:18px;margin:0 0 16px}.sub{color:var(--muted);margin:4px 0 24px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px;margin-bottom:16px;box-shadow:0 3px 14px #16213a05}
.drive{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}.drive b{font-size:18px}.tag{font-size:12px;color:var(--muted);background:#f2f4f7;padding:2px 9px;border-radius:20px}.tag.on{color:var(--green);background:#eaf8ef}
button{border:0;border-radius:9px;background:var(--blue);color:white;padding:9px 13px;cursor:pointer;margin:3px 4px 3px 0}button.secondary{background:#eef1f6;color:#333}button:disabled{opacity:.55}input,textarea,select{border:1px solid #d8dde6;border-radius:9px;padding:9px 11px;font:inherit;background:white}input,select{width:100%;margin:4px 0 10px}textarea{width:100%;min-height:92px;resize:vertical}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.row>*{flex:1}.checks label{margin-right:16px;white-space:nowrap}.checks input{width:auto;margin-right:5px}.muted{color:var(--muted);font-size:13px}.item{display:flex;align-items:center;gap:12px;border-top:1px solid var(--line);padding:11px 0}.item .grow{flex:1}.badge{background:#eef3ff;color:#356df3;border-radius:6px;padding:2px 7px;font-size:12px}.log{white-space:pre-wrap;background:#171b23;color:#d5dce8;border-radius:10px;padding:15px;max-height:290px;overflow:auto;font-size:13px}.notice{padding:10px 12px;border-radius:9px;background:#fff7df;color:#855b00;margin:10px 0;display:none;position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:20;max-width:90%;box-shadow:0 5px 25px #0002}dialog{border:0;border-radius:16px;padding:24px;max-width:420px;width:90%;box-shadow:0 20px 70px #0004}dialog::backdrop{background:#1118}#qrImg{display:block;max-width:280px;width:100%;margin:12px auto}#qrMsg{text-align:center}.danger{color:#b42318}@media(max-width:760px){.grid{grid-template-columns:1fr}.row{display:block}main{padding-top:20px}}
</style></head><body><main>
<h1>快影自动追剧</h1><div class="sub">在你自己的 NAS 上找片、校验并转存到自己的网盘。所有配置和授权仅保存在本机。</div>
<div class="card"><h2>1. 网盘授权</h2><div class="grid" id="drives"></div>
<div class="muted">推荐扫码。百度也提供账号密码登录；夸克和光鸭遇到二次验证时请扫码。光鸭官方账号登录采用手机号验证码，不是账号密码。</div></div>
<div class="card"><h2>2. 使用偏好</h2><form id="settings">
<div class="row"><div>接收转存的网盘<select name="target"><option value="quark">夸克</option><option value="guangya">光鸭</option><option value="baidu">百度</option></select></div>
<div>网盘保存目录<input name="root" placeholder="/快影自动追剧"></div><div>巡检间隔（分钟）<input name="interval" type="number" min="5" value="60"></div></div>
<div class="checks"><b>允许搜索的来源：</b><label><input type="checkbox" name="source" value="quark">夸克</label><label><input type="checkbox" name="source" value="guangya">光鸭</label><label><input type="checkbox" name="source" value="baidu">百度</label></div><br>
<div class="checks"><b>要保存的清晰度：</b><label><input type="checkbox" name="quality" value="2160p">2160p / 4K</label><label><input type="checkbox" name="quality" value="1080p">1080p</label><label><input type="checkbox" name="quality" value="720p">720p</label><label><input type="checkbox" name="quality" value="remux">Remux</label></div><br>
聚合搜索服务地址（每行一个，兼容 PanSou <span class="muted">/api/search</span>）<textarea name="services" placeholder="http://192.168.1.10:8888"></textarea>
<div class="muted">按顺序查询；缺少结果或所选清晰度时自动尝试下一家。需填写你自己可使用的聚合搜索服务。</div><br>
<label><input type="checkbox" name="verify" checked style="width:auto"> 转存前校验分享是否有效</label><br><button>保存设置</button></form></div>
<div class="card"><h2>3. 添加追剧</h2><div class="row"><input id="title" placeholder="输入电影、剧集或综艺名称"><button id="add" style="flex:0 0 110px">添加</button><button id="run" class="secondary" style="flex:0 0 130px">立即运行一轮</button></div><div id="subs"></div></div>
<div class="card"><h2>我的自有分享</h2><div id="shares"></div></div>
<div class="card"><h2>本机运行记录</h2><div class="log" id="logs">暂无记录</div></div>
</main><dialog id="qrDialog"><h2 id="qrTitle">扫码授权</h2><img id="qrImg" alt="登录二维码"><div id="qrMsg"></div><div class="muted" id="qrExtra"></div><div style="text-align:right;margin-top:16px"><button class="secondary" onclick="qrDialog.close()">关闭</button></div></dialog>
<dialog id="pwDialog"><h2>百度账号密码登录</h2><form id="pwForm"><input name="username" autocomplete="username" placeholder="百度账号" required><input name="password" type="password" autocomplete="current-password" placeholder="百度密码" required><div class="muted">密码只用于本次官方登录，不会保存。若百度要求二次验证，请改用扫码。</div><div style="text-align:right;margin-top:14px"><button type="button" class="secondary" onclick="pwDialog.close()">取消</button><button type="submit">登录</button></div></form></dialog>
<div class="notice" id="notice"></div>
<script>
const key=new URLSearchParams(location.search).get('key')||'';let qrTimer=null;const $=id=>document.getElementById(id);
async function api(path,body){let opt={headers:{'X-Setup-Key':key}};if(body){opt.method='POST';opt.headers['Content-Type']='application/json';opt.body=JSON.stringify(body)}let r=await fetch(path,opt),j=await r.json();if(!r.ok)throw Error(j.error||'操作失败');return j}
function toast(s,bad=false){$('notice').textContent=s;$('notice').style.display='block';$('notice').style.background=bad?'#feecec':'#eaf8ef';$('notice').style.color=bad?'#a22015':'#176b35';setTimeout(()=>$('notice').style.display='none',4500)}
const names={quark:'夸克网盘',guangya:'光鸭网盘',baidu:'百度网盘'};
async function refresh(){try{let s=await api('/api/state');$('drives').innerHTML=DRIVE_HTML(s);let c=s.config,f=$('settings');f.target.value=c.target_drive;f.root.value=c.save_root;f.interval.value=c.interval_minutes;f.services.value=(c.search_services||[]).map(x=>typeof x==='string'?x:x.url).join('\n');f.verify.checked=!!c.verify_links;document.querySelectorAll('[name=source]').forEach(x=>x.checked=c.source_drives.includes(x.value));document.querySelectorAll('[name=quality]').forEach(x=>x.checked=c.qualities.includes(x.value));$('subs').innerHTML=s.subscriptions.length?s.subscriptions.map(x=>`<div class="item"><div class="grow"><b>${esc(x.title)}</b> <span class="badge">${x.resources} 条片源 · ${x.own_shares} 条自有分享</span><div class="muted">最近运行：${x.last_run_at||'尚未运行'}</div></div><button class="secondary" onclick="delSub(${x.id})">移除</button></div>`).join(''):'<div class="muted">还没有追剧，先添加一个名称。</div>';$('shares').innerHTML=s.shares.length?s.shares.map(x=>`<div class="item"><div class="grow"><b>${esc(x.title)} ${esc(x.quality||'')}</b><div class="muted">${names[x.drive]} · ${esc(x.created_at)}</div><a href="${esc(x.share_url)}" target="_blank" rel="noopener noreferrer">${esc(x.share_url)}</a></div><span class="badge">${x.passcode?'提取码 '+esc(x.passcode):'无提取码'}</span></div>`).join(''):'<div class="muted">转存成功后，自己的分享链接会显示在这里。</div>';$('logs').textContent=s.activity.length?s.activity.map(x=>`${x.created_at}  ${x.message}`).join('\n'):'暂无记录'}catch(e){toast(e.message,true)}}
function DRIVE_HTML(s){return Object.keys(names).map(d=>{let configured=s.auth[d],cookie=d!=='guangya',password=d==='baidu';return `<div class="card" style="margin:0"><div class="drive"><b>${names[d]}</b><span class="tag ${configured?'on':''}" id="tag-${d}">${configured?'已有本机凭据':'未授权'}</span></div><button onclick="startQR('${d}')">扫码登录</button>${cookie?`<button class="secondary" onclick="showCookie('${d}')">Cookie 登录</button>`:''}${password?`<button class="secondary" onclick="showPassword()">账号密码</button>`:''}${d==='guangya'?'<button class="secondary" onclick="smsGY()">手机号验证码</button>':''}<button class="secondary" onclick="probe('${d}')">检测</button><div class="muted" id="status-${d}"></div></div>`}).join('')}
function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function startQR(d){try{let r=await api('/api/auth/qr',{drive:d});$('qrTitle').textContent=names[d]+'扫码授权';$('qrImg').removeAttribute('src');$('qrMsg').textContent='正在申请二维码';$('qrExtra').textContent='';$('qrDialog').showModal();clearInterval(qrTimer);qrTimer=setInterval(async()=>{let q=await api('/api/auth/qr?id='+r.id);$('qrMsg').textContent=q.message||'';if(q.qr)$('qrImg').src=q.qr;if(q.agreement)$('qrExtra').innerHTML=`登录即表示授权本机管理光鸭网盘，并已阅读 <a href="${esc(q.agreement)}" target="_blank" rel="noopener">用户协议</a> 和 <a href="${esc(q.privacy)}" target="_blank" rel="noopener">隐私政策</a>`;if(q.state==='success'||q.state==='error'){clearInterval(qrTimer);if(q.state==='success'){toast(q.message);setTimeout(()=>$('qrDialog').close(),1000);refresh()}}},1600)}catch(e){toast(e.message,true)}}
function showCookie(d){let c=prompt(`粘贴${names[d]} Cookie${d==='baidu'?'（至少包含 BDUSS）':''}`);if(c)api('/api/auth/cookie',{drive:d,cookie:c}).then(()=>{toast('Cookie 已保存');refresh()}).catch(e=>toast(e.message,true))}
function showPassword(){$('pwForm').reset();$('pwDialog').showModal()}
$('pwForm').onsubmit=async e=>{e.preventDefault();let f=e.target,u=f.username.value,p=f.password.value;f.password.value='';$('pwDialog').close();toast('正在登录，请稍候');try{let r=await api('/api/auth/password',{username:u,password:p});toast(r.message);refresh()}catch(x){toast(x.message,true)}};
function smsGY(){toast('正在调用光鸭官方登录页；无 NAS 桌面时请改用扫码');api('/api/auth/sms').then(r=>toast(r.message)).catch(e=>toast(e.message,true))}
async function probe(d){$('status-'+d).textContent='正在检测…';try{let r=await api('/api/auth/probe',{drive:d});$('status-'+d).textContent=r.result.ok?'授权可用':'检测失败：'+(r.result.error||'请重新登录')}catch(e){$('status-'+d).textContent=e.message}}
$('settings').onsubmit=async e=>{e.preventDefault();let f=e.target;try{await api('/api/config',{target_drive:f.target.value,save_root:f.root.value,interval_minutes:+f.interval.value,search_services:f.services.value.split('\n').map(x=>x.trim()).filter(Boolean),verify_links:f.verify.checked,source_drives:[...document.querySelectorAll('[name=source]:checked')].map(x=>x.value),qualities:[...document.querySelectorAll('[name=quality]:checked')].map(x=>x.value)});toast('设置已保存')}catch(x){toast(x.message,true)}};
$('add').onclick=async()=>{try{await api('/api/subscription',{title:$('title').value});$('title').value='';toast('已添加');refresh()}catch(e){toast(e.message,true)}};
async function delSub(id){if(confirm('只移除本机追剧记录，不删除网盘文件。继续？')){await api('/api/subscription/delete',{id});refresh()}}
$('run').onclick=async()=>{$('run').disabled=true;try{await api('/api/run');toast('已开始运行，记录会自动刷新');setTimeout(refresh,5000)}catch(e){toast(e.message,true)}finally{$('run').disabled=false}};
refresh();setInterval(refresh,15000);
</script></main></body></html>'''


def ui_token() -> str:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(24), encoding="utf-8")
        try:
            TOKEN_FILE.chmod(0o600)
        except OSError:
            pass
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def background_run() -> None:
    if not RUN_LOCK.acquire(blocking=False):
        raise RuntimeError("已有一轮任务在运行")
    def worker():
        try:
            run_once()
        finally:
            RUN_LOCK.release()
    threading.Thread(target=worker, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def authorized(self, body=False) -> bool:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        supplied = self.headers.get("X-Setup-Key", "") if body else (query.get("key") or [""])[0]
        return secrets.compare_digest(supplied, ui_token())

    def send(self, value, status=200, html=False):
        raw = value.encode() if isinstance(value, str) else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.authorized():
            self.send({"error": "请使用终端输出的完整设置页网址"}, 403)
            return
        if path == "/":
            self.send(PAGE, html=True)
            return
        if path == "/api/state":
            cfg = load_config()
            self.send({"config": cfg, "subscriptions": list_subscriptions(), "activity": recent_activity(),
                       "shares": list_shares(),
                       "auth": {d: auth.configured(d) for d in DRIVES}})
            return
        if path == "/api/auth/qr":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            session = auth.get_session((query.get("id") or [""])[0])
            session.pop("payload", None)
            self.send(session)
            return
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        if not self.authorized(body=True):
            self.send({"error": "设置页密钥不正确"}, 403)
            return
        try:
            length = min(int(self.headers.get("Content-Length", 0)), 1024 * 1024)
            data = json.loads(self.rfile.read(length) or b"{}")
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/config":
                cfg = load_config()
                for key in ("target_drive", "save_root", "interval_minutes", "search_services",
                            "verify_links", "source_drives", "qualities"):
                    if key in data:
                        cfg[key] = data[key]
                if not cfg["source_drives"] or not cfg["qualities"]:
                    raise ValueError("至少选择一个来源和一种清晰度")
                save_config(cfg)
                self.send({"ok": True})
            elif path == "/api/subscription":
                sub_id = add_subscription(data.get("title") or "")
                self.send({"ok": True, "id": sub_id})
            elif path == "/api/subscription/delete":
                remove_subscription(int(data["id"]))
                self.send({"ok": True})
            elif path == "/api/auth/qr":
                self.send({"id": auth.start_qr(data["drive"])})
            elif path == "/api/auth/cookie":
                auth.cookie_login(data["drive"], data.get("cookie") or "")
                self.send({"ok": True})
            elif path == "/api/auth/password":
                auth.password_login("baidu", data.get("username"), data.get("password"), interactive=False)
                self.send({"ok": True, "message": "百度账号登录成功，密码未保存"})
            elif path == "/api/auth/sms":
                result = auth.gy_share.run_command("login", device_login=False, timeout=90)
                self.send({"ok": True, "message": "已调用光鸭官方登录页，请在 NAS 桌面选择手机号验证码登录",
                           "state": (result.get("data") or {}).get("state")})
            elif path == "/api/auth/probe":
                self.send({"result": auth.probe(data["drive"])})
            elif path == "/api/run":
                background_run()
                self.send({"ok": True})
            else:
                self.send({"error": "not found"}, 404)
        except Exception as exc:
            self.send({"error": str(exc)}, 400)


def serve(host="0.0.0.0", port=8765):
    init_config()
    address = "127.0.0.1" if host == "127.0.0.1" else "<NAS地址>"
    print(f"设置页：http://{address}:{port}/?key={ui_token()}")
    print("请保存完整网址；其中 key 是本机设置页密钥。Ctrl+C 停止。")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
