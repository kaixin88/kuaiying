const $=id=>document.getElementById(id);
const PAN={quark:{name:'夸克',short:'夸'},guangya:{name:'光鸭',short:'光'},baidu:{name:'百度',short:'度'}};
const STATUS={queued:'排队中',transferring:'转存中',downloading:'下载中',cleaning:'清理中',completed:'已完成',error:'失败'};
let KEY=new URLSearchParams(location.search).get('key')||localStorage.getItem('kuaiying_key')||'';
if(new URLSearchParams(location.search).get('key')){localStorage.setItem('kuaiying_key',KEY);history.replaceState({},'',location.pathname+location.hash)}
let appState={config:{},auth:{},jobs:[],shares:[],subscriptions:[],activity:[]};
let searchResults=[],lastSearch='',panFilter='all',taskFilter='all',activeTab='search',authPan='quark',authMethod='qr',qrTimer=null,fsTarget=null,fsPath='',toastTimer=null;
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toast(message,error=false){clearTimeout(toastTimer);$('toast').textContent=message;$('toast').className='toast'+(error?' error':'');toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),error?6500:3500)}
async function api(path,options={}){
  const headers={...(options.headers||{}),Authorization:'Bearer '+KEY};
  if(options.body&&typeof options.body!=='string'){headers['Content-Type']='application/json';options.body=JSON.stringify(options.body)}
  const response=await fetch(path,{...options,headers});
  let data={};try{data=await response.json()}catch(e){}
  if(response.status===401){$('login').classList.remove('hidden');throw new Error(data.error||'需要访问密钥')}
  if(!response.ok||data.error)throw new Error(data.error||('请求失败 '+response.status));
  return data;
}
function bytes(n){n=Number(n||0);if(!n)return'';const units=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i>1?1:0)+' '+units[i]}
function timeText(value){if(!value)return'';const d=new Date(String(value).replace(' ','T')+'Z');return isNaN(d)?value:d.toLocaleString()}
async function copyText(text){try{await navigator.clipboard.writeText(text)}catch(e){const t=document.createElement('textarea');t.value=text;document.body.appendChild(t);t.select();document.execCommand('copy');t.remove()}toast('已复制')}
function switchTab(tab){activeTab=tab;document.querySelectorAll('.page').forEach(x=>x.classList.toggle('active',x.id==='page-'+tab));document.querySelectorAll('.nav-item').forEach(x=>x.classList.toggle('active',x.dataset.tab===tab));location.hash=tab;if(tab==='tasks')refreshJobs();if(tab==='duanju'){renderDuanju();if(!(appState.duanju||[]).length)loadDuanju()}window.scrollTo({top:0,behavior:'smooth'})}
async function loadDuanju(){try{const data=await api('/api/duanju?limit=60');appState.duanju=data.items||[];renderDuanju()}catch(e){toast(e.message,true)}}
document.querySelectorAll('.nav-item').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
function authorized(pan){return !!appState.auth?.[pan]?.ok}
function renderSetup(){
  const hint=$('setupHint'),cfg=appState.config||{};
  if(!cfg.search_services?.length&&cfg.aipan_enabled===false){hint.innerHTML='还没有可用的来源：先开启爱盼成品源，或添加一个聚合搜索服务。<button class="soft" id="hintSettings">去设置</button>';hint.classList.remove('hidden');$('hintSettings').onclick=()=>switchTab('settings');return}
  if(cfg.target_drive&&!authorized(cfg.target_drive)){hint.innerHTML=`来源已就绪。要转存或下载，还需授权${PAN[cfg.target_drive]?.name||'接收'}网盘。<button class="soft" id="hintAuth">去授权</button>`;hint.classList.remove('hidden');$('hintAuth').onclick=()=>openAuth(cfg.target_drive);return}
  hint.classList.add('hidden');
}
function renderSettings(){
  const c=appState.config||{};
  $('settingSearchServices').value=(c.search_services||[]).join('\n');
  document.querySelectorAll('[name=source]').forEach(x=>x.checked=(c.source_drives||[]).includes(x.value));
  document.querySelectorAll('[name=quality]').forEach(x=>x.checked=(c.qualities||[]).includes(x.value));
  $('settingTarget').value=c.target_drive||'quark';$('settingSaveRoot').value=c.save_root||'/快影自动追剧';
  $('settingDownloadRoot').value=c.download_root||'downloads';$('resolvedDownloadRoot').textContent='实际保存到：'+(appState.resolved_download_root||'');
  $('settingCleanup').checked=!!c.cleanup_after_download;$('settingInterval').value=c.interval_minutes||60;$('settingVerify').value=c.verify_sample||40;
  $('settingAipan').checked=c.aipan_enabled!==false;$('settingAipanPages').value=c.aipan_pages||40;
  $('settingDuanju').checked=c.duanju_enabled!==false;$('settingDuanjuHour').value=c.duanju_hour??3;$('settingDuanjuMinute').value=c.duanju_minute??10;
  const idx=appState.aipan||{};$('aipanStatus').textContent=`爱盼索引 ${idx.count||0} 条${idx.updated_at?' · 更新于 '+idx.updated_at:''}`;
}
function renderAuth(){
  $('authList').innerHTML=Object.keys(PAN).map(pan=>{
    const ok=authorized(pan),methods=pan==='baidu'?'扫码、密码或 Cookie':pan==='quark'?'扫码或 Cookie':'官方 App 扫码授权';
    return `<article class="auth-card"><div class="auth-card-head"><span class="pan-logo ${pan}">${PAN[pan].short}</span><h3>${PAN[pan].name}网盘</h3></div><div class="auth-state ${ok?'ok':''}"><i></i>${ok?'已授权，可以使用':'尚未授权'}</div><p>${methods}。${pan==='guangya'?'登录状态为本机访问令牌。':''}</p><button class="soft full" data-auth="${pan}">${ok?'重新授权 / 检查':'立即授权'}</button></article>`}).join('');
  document.querySelectorAll('[data-auth]').forEach(b=>b.onclick=()=>openAuth(b.dataset.auth));
}
function renderActivity(){$('activity').innerHTML=appState.activity?.length?appState.activity.map(x=>`<div class="activity-row"><time>${esc(timeText(x.created_at))}</time>${esc(x.message)}</div>`).join(''):'<div class="empty">还没有运行记录</div>'}
function renderAll(){renderSetup();renderSettings();renderAuth();renderSubs();renderJobs();renderShares();renderDuanju();renderActivity()}
async function loadState(){const data=await api('/api/state');appState=data;$('login').classList.add('hidden');renderAll();bootTab()}
function bootTab(){const h=(location.hash||'').replace('#','')||new URLSearchParams(location.search).get('tab')||'';if(h&&document.getElementById('page-'+h))switchTab(h)}
window.addEventListener('hashchange',bootTab);
$('loginForm').onsubmit=async e=>{e.preventDefault();KEY=$('loginKey').value.trim();localStorage.setItem('kuaiying_key',KEY);$('loginError').textContent='';try{await loadState()}catch(err){$('loginError').textContent=err.message}};

$('searchForm').onsubmit=async e=>{
  e.preventDefault();const title=$('q').value.trim();if(!title)return;
  lastSearch=title;$('welcome').classList.add('hidden');$('resultArea').classList.add('hidden');$('searchLoading').classList.remove('hidden');$('loadingText').textContent='正在搜索「'+title+'」';$('searchBtn').disabled=true;
  try{const data=await api('/api/search',{method:'POST',body:{title}});searchResults=data.results||[];panFilter='all';buildFilters();renderResults();$('resultArea').classList.remove('hidden');$('resultTitle').textContent='「'+title+'」的搜索结果';if(!searchResults.length)$('results').innerHTML='<div class="empty"><b>暂时没有匹配结果</b><p>可以换个关键词，或在设置里增加搜索服务、来源和清晰度。</p></div>'}
  catch(err){toast(err.message,true);$('welcome').classList.remove('hidden')}
  finally{$('searchLoading').classList.add('hidden');$('searchBtn').disabled=false}
};
function buildFilters(){
  const pans=[...new Set(searchResults.map(x=>x.pan))];$('panFilters').innerHTML='<button class="active" data-pan="all">全部来源</button>'+pans.map(p=>`<button data-pan="${p}">${PAN[p]?.name||p}</button>`).join('');
  $('panFilters').querySelectorAll('button').forEach(b=>b.onclick=()=>{panFilter=b.dataset.pan;$('panFilters').querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));renderResults()});
  const qualities=[...new Set(searchResults.map(x=>x.quality).filter(Boolean))];$('filterQuality').innerHTML='<option value="all">全部清晰度</option>'+qualities.map(q=>`<option value="${esc(q)}">${esc(q)}</option>`).join('');$('filterQuality').value='all';
}
$('filterQuality').onchange=renderResults;
const QL={remux:'原盘',p2160:'4K',p1080:'1080P',p720:'720P',p480:'标清','2160p':'4K','1080p':'1080P','720p':'720P','480p':'标清'};
function renderResults(){
  const quality=$('filterQuality').value||'all',items=searchResults.filter(x=>(panFilter==='all'||x.pan===panFilter)&&(quality==='all'||x.quality===quality));
  $('resultCount').textContent=`找到 ${searchResults.length} 条，当前显示 ${items.length} 条`;
  $('results').innerHTML=items.map(x=>{
    const copy=x.share_url+(x.passcode?' 提取码：'+x.passcode:'');
    const tags=[`<span class="tag">${PAN[x.pan]?.name||esc(x.pan)}</span>`,
      `<span class="tag quality">${esc(QL[x.quality]||x.quality||'清晰度未知')}</span>`];
    if(x.coverage)tags.push(`<span class="tag coverage">${esc(x.coverage)}</span>`);
    if(x.size_text)tags.push(`<span class="tag">${esc(x.size_text)}</span>`);
    if(x.provider)tags.push(`<span class="tag provider">${esc(x.provider)}</span>`);
    if(x.passcode)tags.push('<span class="tag">有提取码</span>');
    return `<article class="result-card"><span class="pan-logo ${esc(x.pan)}">${PAN[x.pan]?.short||'盘'}</span>
      <div class="result-info"><h3 title="${esc(x.raw_title||x.title)}">${esc(x.raw_title||x.title)}</h3><div class="tags">${tags.join('')}</div></div>
      <div class="result-ops"><a class="mini pri" href="${esc(x.share_url)}" target="_blank" rel="noopener noreferrer">点击访问</a><button class="mini" data-copy="${esc(copy)}">复制</button></div>
      <div class="result-actions"><button class="soft" data-id="${x.id}" data-action="transfer">转存</button><button class="primary" data-id="${x.id}" data-action="download">下载到 NAS</button></div></article>`;
  }).join('');
  $('noFiltered').classList.toggle('hidden',items.length>0||!searchResults.length);
  $('results').querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>openAction(b.dataset.id,b.dataset.action));
  $('results').querySelectorAll('[data-copy]').forEach(b=>b.onclick=()=>copyText(b.dataset.copy));
}
let duanjuBoard='all';
function renderDuanju(){
  const items=(appState.duanju||[]).filter(x=>duanjuBoard==='all'||x.board===duanjuBoard);
  const meta=appState.duanju?.length?`${appState.duanju[0].snapshot_date} 快照 · 共 ${appState.duanju.length} 条`:'还没有采集记录，点右侧「立即采集」或等凌晨自动跑';
  $('duanjuMeta').textContent=meta;
  $('duanjuList').innerHTML=items.length?items.map(x=>`<article class="duanju-card"><span class="rank">${x.rank}</span>
    <div class="duanju-info"><b>${esc(x.title)}</b><small>${esc(x.board_label||x.board)}${x.episodes?` · ${x.episodes}集`:''}${x.extra?' · '+esc(x.extra):''}</small></div>
    <div class="result-ops">${x.quark_url?`<a class="mini pri" href="${esc(x.quark_url)}" target="_blank" rel="noopener noreferrer">点击访问</a><button class="mini" data-copy="${esc(x.quark_url)}">复制</button>`:`<a class="mini" href="${esc(x.drama_url)}" target="_blank" rel="noopener noreferrer">详情</a>`}</div></article>`).join(''):'<div class="empty"><b>暂无榜单数据</b><p>每天凌晨会自动采集；也可以现在点「立即采集」。</p></div>';
  $('duanjuList').querySelectorAll('[data-copy]').forEach(b=>b.onclick=()=>copyText(b.dataset.copy));
}
$('duanjuFilters').querySelectorAll('button').forEach(b=>b.onclick=()=>{duanjuBoard=b.dataset.board;$('duanjuFilters').querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));renderDuanju()});
$('refreshDuanju').onclick=async()=>{const btn=$('refreshDuanju');btn.disabled=true;btn.textContent='采集中…';try{const data=await api('/api/duanju/collect',{method:'POST',body:{links:true}});appState.duanju=data.items||[];renderDuanju();toast('已采集 '+Object.values(data.stats||{}).reduce((a,b)=>a+b,0)+' 条')}catch(e){toast(e.message,true)}finally{btn.disabled=false;btn.textContent='立即采集'}};
$('subscribeSearch').onclick=async()=>{if(!lastSearch)return;try{await api('/api/subscriptions',{method:'POST',body:{title:lastSearch}});toast('已加入追剧');await loadState()}catch(e){toast(e.message,true)}};
function updateCleanupAvailability(){const gy=$('actionDrive').value==='guangya';$('actionCleanup').disabled=gy;if(gy)$('actionCleanup').checked=false;$('cleanupHint').textContent=gy?'光鸭当前不支持自动清理普通转存文件，下载后需自行整理。':'本地文件完整核验后才会执行清理；失败时会保留网盘文件。'}
function openAction(id,action){
  const item=searchResults.find(x=>x.id===id);if(!item)return;
  $('actionId').value=id;$('actionKind').value=action;$('actionTitle').textContent=item.raw_title||item.title;$('actionMeta').textContent=`${PAN[item.pan]?.name||item.pan} · ${item.quality||'清晰度未知'}`;
  $('actionKindLabel').textContent=action==='download'?'下载到 NAS':'转存到网盘';$('actionDrive').value=appState.config.target_drive||'quark';
  $('downloadFields').classList.toggle('hidden',action!=='download');$('actionDownloadRoot').value=appState.resolved_download_root||appState.config.download_root||'downloads';
  $('actionCleanup').checked=!!appState.config.cleanup_after_download;updateCleanupAvailability();$('actionSubmit').textContent=action==='download'?'开始下载':'开始转存';$('actionDialog').showModal();
}
$('actionDrive').onchange=updateCleanupAvailability;$('actionBrowse').onclick=()=>openFs($('actionDownloadRoot'));
$('actionForm').onsubmit=async e=>{
  e.preventDefault();const action=$('actionKind').value;$('actionSubmit').disabled=true;
  try{await api('/api/jobs',{method:'POST',body:{id:$('actionId').value,title:lastSearch,action,drive:$('actionDrive').value,cleanup:action==='download'&&$('actionCleanup').checked,download_root:$('actionDownloadRoot').value}});$('actionDialog').close();toast(action==='download'?'下载任务已创建':'转存任务已创建');switchTab('tasks');await refreshJobs()}
  catch(err){toast(err.message,true)}finally{$('actionSubmit').disabled=false}
};
function renderJobs(){
  const jobs=appState.jobs||[],active=jobs.filter(x=>['queued','transferring','downloading','cleaning'].includes(x.status));
  $('activeBadge').textContent=active.length;$('activeBadge').classList.toggle('hidden',!active.length);
  const items=jobs.filter(x=>taskFilter==='all'||(taskFilter==='active'?active.includes(x):x.status===taskFilter));
  $('jobs').innerHTML=items.length?items.map(j=>{
    const running=['queued','transferring','downloading','cleaning'].includes(j.status),progress=Math.max(0,Math.min(100,j.progress||0));
    return `<article class="job-card"><div class="job-top"><div><h3>${esc(j.title)}</h3><div class="job-meta">${esc(j.quality||'清晰度未知')} · ${PAN[j.source_pan]?.name||esc(j.source_pan)} → ${PAN[j.target_drive]?.name||esc(j.target_drive)} · ${j.action==='download'?'下载到 NAS':'转存到网盘'} · ${esc(timeText(j.created_at))}</div></div><span class="status ${running?'active':j.status}">${STATUS[j.status]||esc(j.status)}</span></div><div class="progress-track"><i style="width:${progress}%"></i></div><div class="job-message">${esc(j.message||'等待处理')}${j.total_bytes?` · ${bytes(j.downloaded_bytes)} / ${bytes(j.total_bytes)}`:''}</div>${j.error?`<div class="job-error">${esc(j.error)}</div>`:''}<div class="job-bottom"><div class="job-path">${j.local_path?'本地位置：'+esc(j.local_path):j.remote_folder?'网盘目录：'+esc(j.remote_folder):''}</div><div class="job-actions">${j.own_url&&j.cleanup_status!=='done'?`<button class="text-btn" data-copy="${esc(j.own_url)}">复制分享</button><a class="text-btn" href="${esc(j.own_url)}" target="_blank" rel="noopener noreferrer">打开分享</a>`:''}${j.cleanup_status==='failed'?`<button class="text-btn" data-retry-cleanup="${j.id}">重试清理</button>`:''}</div></div></article>`}).join(''):'<div class="empty"><b>这里还没有任务</b><p>去首页搜索资源，选择转存或下载后就能看到进度。</p></div>';
  $('jobs').querySelectorAll('[data-copy]').forEach(b=>b.onclick=()=>copyText(b.dataset.copy));
  $('jobs').querySelectorAll('[data-retry-cleanup]').forEach(b=>b.onclick=async()=>{try{await api(`/api/jobs/${b.dataset.retryCleanup}/cleanup`,{method:'POST',body:{}});toast('已开始重试清理');refreshJobs()}catch(e){toast(e.message,true)}});
}
async function refreshJobs(){try{const d=await api('/api/jobs');appState.jobs=d.jobs||[];renderJobs()}catch(e){}}
$('refreshJobs').onclick=refreshJobs;
$('taskFilters').querySelectorAll('button').forEach(b=>b.onclick=()=>{taskFilter=b.dataset.status;$('taskFilters').querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));renderJobs()});
function renderShares(){
  const items=appState.shares||[];$('shares').innerHTML=items.length?items.map(s=>`<article class="share-item"><span class="pan-logo ${esc(s.drive)}">${PAN[s.drive]?.short||'盘'}</span><div><b>${esc(s.title)}</b><small>${esc(s.quality||'')} · ${PAN[s.drive]?.name||esc(s.drive)}${s.passcode?' · 提取码 '+esc(s.passcode):''}</small></div><button class="text-btn" data-share-copy="${esc(s.share_url+(s.passcode?' 提取码：'+s.passcode:''))}">复制</button><a href="${esc(s.share_url)}" target="_blank" rel="noopener noreferrer">打开</a></article>`).join(''):'<div class="empty"><b>还没有自有分享</b><p>转存成功后会出现在这里。</p></div>';
  $('shares').querySelectorAll('[data-share-copy]').forEach(b=>b.onclick=()=>copyText(b.dataset.shareCopy));
}
$('subForm').onsubmit=async e=>{e.preventDefault();try{await api('/api/subscriptions',{method:'POST',body:{title:$('subTitle').value.trim()}});$('subTitle').value='';await loadState();toast('已添加追剧')}catch(err){toast(err.message,true)}};
function renderSubs(){$('subs').innerHTML=appState.subscriptions?.length?appState.subscriptions.map(s=>`<article class="subscription-card"><h3>${esc(s.title)}</h3><p>添加于 ${esc(timeText(s.created_at))}</p><p>上次检查：${esc(timeText(s.last_run_at)||'尚未检查')}</p><button class="text-btn" data-remove-sub="${s.id}">移除追剧</button></article>`).join(''):'<div class="empty"><b>还没有添加追剧</b><p>添加后，后台会按你的来源和清晰度设置持续查找。</p></div>';$('subs').querySelectorAll('[data-remove-sub]').forEach(b=>b.onclick=async()=>{try{await api('/api/subscriptions',{method:'POST',body:{action:'remove',id:b.dataset.removeSub}});await loadState();toast('已移除')}catch(e){toast(e.message,true)}})}
$('settingsForm').onsubmit=async e=>{
  e.preventDefault();$('saveSettingsBtn').disabled=true;
  const body={search_services:$('settingSearchServices').value,source_drives:[...document.querySelectorAll('[name=source]:checked')].map(x=>x.value),qualities:[...document.querySelectorAll('[name=quality]:checked')].map(x=>x.value),target_drive:$('settingTarget').value,save_root:$('settingSaveRoot').value,download_root:$('settingDownloadRoot').value,cleanup_after_download:$('settingCleanup').checked,interval_minutes:$('settingInterval').value,verify_sample:$('settingVerify').value,aipan_enabled:$('settingAipan').checked,aipan_pages:$('settingAipanPages').value,duanju_enabled:$('settingDuanju').checked,duanju_hour:$('settingDuanjuHour').value,duanju_minute:$('settingDuanjuMinute').value};
  try{await api('/api/settings',{method:'POST',body});$('settingsSaved').textContent='设置已保存';setTimeout(()=>$('settingsSaved').textContent='',3000);await loadState();toast('设置已保存')}catch(err){toast(err.message,true)}finally{$('saveSettingsBtn').disabled=false}
};
$('browseDownloadBtn').onclick=()=>openFs($('settingDownloadRoot'));
$('refreshAipan').onclick=async()=>{
  const btn=$('refreshAipan');btn.disabled=true;btn.textContent='刷新中…';
  try{const data=await api('/api/aipan/refresh',{method:'POST',body:{pages:$('settingAipanPages').value}});
    appState.aipan=data.index||{};$('aipanStatus').textContent=`爱盼索引 ${data.index?.count||0} 条 · 更新于 ${data.index?.updated_at||'-'}`;toast('索引已更新 '+data.count+' 条')}
  catch(e){toast(e.message,true)}finally{btn.disabled=false;btn.textContent='刷新索引'}
};
function openAuth(pan){
  authPan=pan;authMethod='qr';$('authTitle').textContent=PAN[pan].name+'网盘授权';
  const methods=pan==='baidu'?[['qr','扫码'],['password','账号密码'],['cookie','Cookie']]:pan==='quark'?[['qr','扫码'],['cookie','Cookie']]:[['qr','官方扫码']];
  $('authMethods').innerHTML=methods.map(([m,n])=>`<button type="button" data-method="${m}">${n}</button>`).join('');$('authMethods').querySelectorAll('button').forEach(b=>b.onclick=()=>selectAuthMethod(b.dataset.method));
  $('authDialog').showModal();selectAuthMethod(methods[0][0]);
}
function selectAuthMethod(method){authMethod=method;$('authMethods').querySelectorAll('button').forEach(b=>b.classList.toggle('active',b.dataset.method===method));$('qrArea').classList.toggle('hidden',method!=='qr');$('cookieArea').classList.toggle('hidden',method!=='cookie');$('passwordArea').classList.toggle('hidden',method!=='password');clearTimeout(qrTimer);if(method==='qr')startQr()}
async function startQr(){
  clearTimeout(qrTimer);$('qrMessage').textContent='正在获取二维码…';$('qrImage').removeAttribute('src');
  try{const data=await api('/api/auth/qr/start',{method:'POST',body:{pan:authPan}});if(authMethod!=='qr')return;pollQr(data.session_id)}catch(e){$('qrMessage').textContent=e.message}
}
async function pollQr(sessionId){
  if(authMethod!=='qr'||!sessionId)return;
  try{const data=await api('/api/auth/qr/check',{method:'POST',body:{session_id:sessionId}});if(data.qr)$('qrImage').src=data.qr;$('qrMessage').textContent=data.message||'等待扫码…';if(data.ok){$('authDialog').close();await loadState();toast(PAN[authPan].name+'网盘授权成功');return}if(data.state==='error')return}catch(e){$('qrMessage').textContent=e.message}
  if($('authDialog').open&&authMethod==='qr')qrTimer=setTimeout(()=>pollQr(sessionId),1500);
}
$('refreshQr').onclick=startQr;
$('saveCookie').onclick=async()=>{try{await api('/api/auth/cookie',{method:'POST',body:{pan:authPan,cookie:$('cookieInput').value}});$('cookieInput').value='';$('authDialog').close();await loadState();toast('Cookie 已保存')}catch(e){toast(e.message,true)}};
$('passwordLogin').onclick=async()=>{const b=$('passwordLogin');b.disabled=true;b.textContent='正在登录…';try{const data=await api('/api/auth/baidu/password',{method:'POST',body:{username:$('baiduUser').value,password:$('baiduPassword').value}});if(data.ok){$('baiduPassword').value='';$('authDialog').close();await loadState();toast('百度网盘授权成功')}}catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='登录百度网盘'}};
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>{const d=$(b.dataset.close);d.close();if(d.id==='authDialog')clearTimeout(qrTimer)});
async function openFs(target){fsTarget=target;$('fsDialog').showModal();await loadFs(target.value||'')}
async function loadFs(path){try{const data=await api('/api/fs'+(path?'?path='+encodeURIComponent(path):''));fsPath=data.path;$('fsCurrent').textContent=fsPath;$('fsUp').disabled=!data.parent;$('fsUp').dataset.parent=data.parent||'';$('fsDirs').innerHTML=data.directories.length?data.directories.map(d=>`<button type="button" class="fs-entry" data-path="${esc(d.path)}"><span>▰</span>${esc(d.name)}</button>`).join(''):'<div class="empty">当前目录没有子文件夹</div>';$('fsDirs').querySelectorAll('[data-path]').forEach(b=>b.onclick=()=>loadFs(b.dataset.path))}catch(e){toast(e.message,true);if(path)loadFs('')}}
$('fsUp').onclick=()=>loadFs($('fsUp').dataset.parent);$('fsSelect').onclick=()=>{if(fsTarget)fsTarget.value=fsPath;$('fsDialog').close()};$('fsMkdir').onclick=async()=>{const name=$('fsNewName').value.trim();if(!name)return;try{await api('/api/fs/mkdir',{method:'POST',body:{parent:fsPath,name}});$('fsNewName').value='';await loadFs(fsPath)}catch(e){toast(e.message,true)}};
setInterval(()=>{if(KEY&&(activeTab==='tasks'||(appState.jobs||[]).some(x=>['queued','transferring','downloading','cleaning'].includes(x.status))))refreshJobs()},2000);
setInterval(()=>{if(KEY&&!document.querySelector('dialog[open]'))loadState().catch(()=>{})},20000);
activeTab=location.hash.slice(1);if(!['search','tasks','subscriptions','settings'].includes(activeTab))activeTab='search';switchTab(activeTab);
if(KEY)loadState().catch(e=>{$('loginError').textContent=e.message});else $('login').classList.remove('hidden');
