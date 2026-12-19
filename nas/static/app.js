const $=id=>document.getElementById(id);
const PAN={quark:{name:'夸克',short:'夸'},guangya:{name:'光鸭',short:'光'},baidu:{name:'百度',short:'度'}};
const STATUS={queued:'排队中',transferring:'转存中',downloading:'下载中',cleaning:'清理中',completed:'已完成',error:'失败'};
let KEY=new URLSearchParams(location.search).get('key')||localStorage.getItem('kuaiying_key')||'';
if(new URLSearchParams(location.search).get('key')){localStorage.setItem('kuaiying_key',KEY);history.replaceState({},'',location.pathname+location.hash)}
let appState={config:{},auth:{},jobs:[],subscriptions:[],activity:[],patrol_running:false};
let doubanResults=[],doubanDone=false,doubanErrorNote='',searchResults=[],searchDrives=[],searchTitle='',searchCleanMeta={},
    resourceSearchState='idle',resourceNote='',panFilter='all',taskFilter='all',activeTab='search',searchSeq=0,
    resultPage=1,resultTotal=0,resultHasMore=false,loadMoreBusy=false,allMode=false,
    authPan='quark',authMethod='qr',qrTimer=null,fsTarget=null,fsPath='',toastTimer=null,storageInfo=null,
    settingsTab=localStorage.getItem('kuaiying_settings_tab')||'auth';
if(!['basic','follow','ai','aiControl','cleanup','auth'].includes(settingsTab))settingsTab='auth';
let settingsDirty=false,authPrompted=false,authWasEmpty=false;
// 进入应用后一个网盘都没授权：直接带到「设置 → 网盘授权」，只提示一次。
function promptAuthorizeIfNeeded(){
  const authed=Object.keys(PAN).filter(authorized);
  if(authed.length||authPrompted)return;
  authPrompted=true;
  switchTab('settings');switchSettingsTab('auth');
  toast('还没有授权网盘，先授权一个网盘才能搜索和转存资源',true);
}
// 首次引导完成且网盘已授权跳到搜索界面时，弹出上线初期测试与 GitHub 反馈说明（仅一次）。
function showBetaNoticeOnce(){
  const dialog=$('betaDialog');
  if(!dialog||localStorage.getItem('kuaiying_beta_notice_done')||dialog.open)return;
  if(!Object.keys(PAN).some(authorized)||activeTab!=='search')return;
  if($('guideDialog')?.open)return;
  dialog.showModal();
}
// 第一次授权成功后直接回到搜剧页，并衔接首次引导与上线初期测试提示弹窗。
function afterAuthSuccess(){
  const wasFirst=authPrompted||authWasEmpty;
  authPrompted=true;authWasEmpty=false;
  if(wasFirst){
    switchTab('search');
    showGuideOnce();
    showBetaNoticeOnce();
  }
}
// 用户正在设置页填写时，后台轮询不能把没保存的内容冲掉。
document.querySelectorAll('#settingsForm input,#settingsForm textarea,#settingsForm select').forEach(el=>{
  el.addEventListener('input',()=>{settingsDirty=true});
  el.addEventListener('change',()=>{settingsDirty=true});
});
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toast(message,error=false){clearTimeout(toastTimer);$('toast').textContent=message;$('toast').className='toast'+(error?' error':'');toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),error?6500:3500)}
const API_BASE=(location.pathname.match(/^\/app\/[^/]+/)||[''])[0];
const GATEWAY=API_BASE!=='';
async function api(path,options={}){
  const headers={...(options.headers||{}),Authorization:'Bearer '+KEY};
  if(options.body&&typeof options.body!=='string'){headers['Content-Type']='application/json';options.body=JSON.stringify(options.body)}
  const response=await fetch(API_BASE+path,{...options,headers});
  let data={};try{data=await response.json()}catch(e){}
  if(response.status===401){$('login').classList.remove('hidden');throw new Error(data.error||'需要访问密钥')}
  if(!response.ok||data.error)throw new Error(data.error||('请求失败 '+response.status));
  return data;
}
function bytes(n){n=Number(n||0);if(!n)return'';const units=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i>1?1:0)+' '+units[i]}
function timeText(value){if(!value)return'';const d=new Date(String(value).replace(' ','T')+'Z');return isNaN(d)?value:d.toLocaleString()}
function switchTab(tab){activeTab=tab;document.querySelectorAll('.page').forEach(x=>x.classList.toggle('active',x.id==='page-'+tab));document.querySelectorAll('.nav-item').forEach(x=>x.classList.toggle('active',x.dataset.tab===tab));location.hash=tab;if(tab==='settings')switchSettingsTab(settingsTab);if(tab==='tasks')refreshJobs();window.scrollTo({top:0,behavior:'smooth'})}
document.querySelectorAll('.nav-item').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
function switchSettingsTab(tab){
  if(!['basic','follow','ai','aiControl','cleanup','auth'].includes(tab))tab='basic';
  settingsTab=tab;localStorage.setItem('kuaiying_settings_tab',tab);
  document.querySelectorAll('[data-settings-tab]').forEach(x=>x.classList.toggle('active',x.dataset.settingsTab===tab));
  document.querySelectorAll('[data-settings-pane]').forEach(x=>x.classList.toggle('active',x.dataset.settingsPane===tab));
  $('settingsForm').classList.toggle('hidden',tab==='auth');
}
document.querySelectorAll('[data-settings-tab]').forEach(b=>b.onclick=()=>switchSettingsTab(b.dataset.settingsTab));
function authorized(pan){return !!appState.auth?.[pan]?.ok}
function updateFollowTip(cfg){
  const tip=$('followTip');if(!tip)return;
  const mins=Math.max(1,Number(cfg.interval_minutes||60));
  const freq=mins%1440===0?`${mins/1440} 天`:mins%60===0?`${mins/60} 小时`:`${mins} 分钟`;
  const saveMode=cfg.subscription_save_mode||'cloud';
  const action=saveMode==='local'?'有新集就更新并下载到 NAS':'有新集就转存到网盘；选「NAS 本地」会自动下载';
  const rmOn=cfg.random_minute_enabled!==false;
  const minute=Number(cfg.random_minute);
  let when=`每 ${freq}`;
  if(rmOn){
    if(Number.isInteger(minute)&&minute>=0&&minute<=59){
      when=mins===60?`每小时第 ${String(minute).padStart(2,'0')} 分`:`每 ${freq}（落在每小时第 ${String(minute).padStart(2,'0')} 分）`;
    }else{
      when=`每 ${freq}（随机分钟，首次巡检前自动抽取）`;
    }
  }
  const qs=Number(cfg.quiet_hours_start??0),qe=Number(cfg.quiet_hours_end??7);
  const quiet=(cfg.quiet_hours_enabled!==false&&qs!==qe)?`；${qs}–${qe} 点不自动巡检`:``;
  tip.textContent=`点击「＋追剧」后，后台会${when}巡检一次${quiet}，${action}。频率、免打扰与随机分钟可在「设置 → 自动追剧」调整。`;
}
function renderSetup(){
  const hint=$('setupHint'),cfg=appState.config||{};
  updateFollowTip(cfg);
  if(appState.download_root_error){hint.textContent='下载目录需要修正：'+appState.download_root_error;hint.classList.remove('hidden');return}
  if(cfg.search_ready===false){hint.innerHTML='NAS 本机搜索服务未就绪，暂时只能搜豆瓣影片，请重启应用后再试。';hint.classList.remove('hidden');return}
  const authed=Object.keys(PAN).filter(authorized);
  if(!authed.length){hint.innerHTML='豆瓣影片可以搜，但还没有授权任何网盘，资源搜索不会返回结果。<button class="soft" id="hintAuth">去授权</button>';hint.classList.remove('hidden');$('hintAuth').onclick=()=>{switchTab('settings');switchSettingsTab('auth')};return}
  if(cfg.target_drive&&!authorized(cfg.target_drive)){hint.innerHTML=`资源搜索会用已授权的${authed.map(p=>PAN[p].name).join('、')}，但接收转存的${PAN[cfg.target_drive]?.name||'网盘'}还没授权。<button class="soft" id="hintAuth">去授权</button>`;hint.classList.remove('hidden');$('hintAuth').onclick=()=>{switchTab('settings');switchSettingsTab('auth');openAuth(cfg.target_drive)};return}
  hint.classList.add('hidden');
}
function renderSettings(){
  const c=appState.config||{};
  document.querySelectorAll('[name=quality]').forEach(x=>x.checked=(c.qualities||[]).includes(x.value));
  const saveMode=c.subscription_save_mode||'cloud';
  document.querySelectorAll('[name=submode]').forEach(x=>x.checked=x.value===saveMode);
  $('settingTarget').value=c.target_drive||'quark';$('settingSaveRoot').value=c.save_root||'/快影自动追剧';
  $('settingDownloadRoot').value=c.download_root||'downloads';$('resolvedDownloadRoot').textContent='实际保存到：'+(appState.resolved_download_root||'');
  renderDownloadRootState();
  $('settingThreads').value=String(c.download_threads||4);
  $('settingCleanup').checked=!!c.cleanup_after_download;$('settingInterval').value=c.interval_minutes||60;$('settingVerify').value=c.verify_sample||40;
  $('settingQuiet').checked=c.quiet_hours_enabled!==false;$('settingQuietStart').value=c.quiet_hours_start??0;$('settingQuietEnd').value=c.quiet_hours_end??7;
  $('settingRandomMinute').checked=c.random_minute_enabled!==false;
  $('settingMinute').value=(Number.isInteger(Number(c.random_minute))&&Number(c.random_minute)>=0&&Number(c.random_minute)<=59)?Number(c.random_minute):'';
  $('settingMinute').placeholder=(c.random_minute_enabled!==false&&$('settingMinute').value==='')?'自动抽取（保存后固定）':'0–59，留空自动抽取';
  if($('settingQuarkHuman'))$('settingQuarkHuman').checked=c.quark_human_sim!==false;
  if($('settingQuarkDwellMin'))$('settingQuarkDwellMin').value=c.quark_dwell_min??30;
  if($('settingQuarkDwellMax'))$('settingQuarkDwellMax').value=c.quark_dwell_max??60;
  $('settingAutoClean').checked=c.auto_clean_partials!==false;$('settingPartialAge').value=c.partial_min_age_hours||24;
  $('settingAiEnabled').checked=!!c.ai_clean_enabled;$('settingAiBase').value=c.ai_base_url||'';$('settingAiModel').value=c.ai_model||'';
  $('settingAiKey').value='';$('settingAiKey').placeholder=c.ai_api_key_set?'已保存，留空不修改':'未保存';
  $('aiKeyState').textContent=c.ai_api_key_set?(c.ai_ready?`已启用，模型 ${c.ai_model||''}；Key 保存在本机，留空保存不会覆盖。`:'Key 已保存但 AI 清洗未启用；留空保存不会覆盖。'):'还没有保存 API Key。';
  $('aiTestMsg').textContent='';
  if(storageInfo)renderStorage();
}
function storageCommand(path){
  const info=storageInfo||{},uid=info.uid||1000,gid=info.gid||1000;
  const target=String(path||'').trim()||'/vol2/影视/快影下载';
  const quoted="'"+target.replace(/'/g,"'\\''")+"'";
  const allow=info.allow_file||'';
  const lines=[
    '# 把下面第一行 TARGET 改成你想要的目录（目录不存在会自动创建；重复执行没影响）',
    `TARGET=${quoted}`,
    'sudo mkdir -p "$TARGET"',
    `sudo chown -R ${uid}:${gid} "$TARGET"`,
    'sudo chmod -R u+rwX,g+rwX "$TARGET"'
  ];
  if(allow){
    const qa="'"+allow.replace(/'/g,"'\\''")+"'";
    lines.push(`sudo mkdir -p "$(dirname ${qa})"`);
    lines.push(`grep -qxF "$TARGET" ${qa} 2>/dev/null || echo "$TARGET" | sudo tee -a ${qa} >/dev/null`);
  }
  lines.push('echo "已授权：$TARGET（回到快影设置页，点「检测当前可用目录」即可看到它，选中后保存）"');
  return lines.join('\n');
}
function renderDownloadRootState(){
  const box=$('downloadRootState');if(!box)return;
  const err=appState.download_root_error||'',probe=appState.download_root_probe||{},root=appState.resolved_download_root||'';
  if(err){
    box.className='root-state bad';box.classList.remove('hidden');
    box.innerHTML=`<b>✗ 下载目录不可用：</b>${esc(err)}<br><span>按下方的「授权命令」或第 2/3 步处理后，再回到这里保存。</span>`;
    return;
  }
  if(probe.writable){
    box.className='root-state ok';box.classList.remove('hidden');
    box.innerHTML=`<b>✓ 下载目录可用</b>：${esc(root)}（应用可以写入）`;
    return;
  }
  box.className='root-state bad';box.classList.remove('hidden');
  box.innerHTML=`<b>✗ 下载目录现在写不进去：</b>${esc(probe.error||'没有写入权限')}（${esc(root)}）<br><span>请复制下方的「授权命令」执行，或改选一个「可写」目录。</span>`;
}
function renderStorage(){
  if(!storageInfo)return;
  const info=storageInfo,roots=info.roots||[],target=$('settingDownloadRoot').value.trim()||appState.resolved_download_root||'';
  $('storageRoots').innerHTML=roots.length?roots.map(r=>`<button type="button" class="storage-root ${r.writable?'writable':'readonly'}" data-storage-path="${esc(r.path)}"><span>${esc(r.path)}</span><small>${r.writable?'可写 · 点击填入':'无写权限'}</small></button>`).join(''):'<div class="field-help">没有发现可列出的目录。</div>';
  $('storageRoots').classList.remove('hidden');
  const isDocker=!!info.docker,isFnos=!!info.fnos;
  let hint='';
  if(isDocker){
    hint='当前是 Docker：容器只能看到 /data 和 /downloads。要保存到别的盘，请在宿主机把目标目录挂到 /downloads，例如把 compose.yaml 的 "./downloads:/downloads" 改成 "/vol2/影视:/downloads"，再重启容器。';
  }else{
    hint=`当前以 UID ${info.uid} / GID ${info.gid} 运行。`;
    if(isFnos){
      hint+='飞牛应用版默认只能写自己的共享目录「'+((info.share_paths||[])[0]||info.current_root||'')+'」；要写到别的文件夹，先在「应用中心 → 快影自动追剧 → 应用设置 → 授权目录」添加（或执行下面的授权命令），授权后建议重启一次应用。';
    }else{
      hint+='下载目录必须在允许的范围内且该账号有写权限；原生部署可在环境变量里加 KUAIYING_ALLOWED_DOWNLOAD_BASES 声明挂载盘根路径。';
    }
    if(info.unauthorized_mounts?.length)hint+=` 尚未授权给本应用的挂载盘：${info.unauthorized_mounts.join('、')}。只授权要用的目录，不要 chmod 777 整块盘。`;
  }
  $('storageHint').textContent=hint;
  $('storageCommand').textContent=storageCommand(target);
  $('storageCommandBox').classList.remove('hidden');
  $('storageRoots').querySelectorAll('[data-storage-path]').forEach(b=>b.onclick=()=>{
    $('settingDownloadRoot').value=b.dataset.storagePath;
    settingsDirty=true;
    $('storageCommand').textContent=storageCommand(b.dataset.storagePath);
    $('resolvedDownloadRoot').textContent='实际保存到：'+b.dataset.storagePath;
    toast('已填入目录，保存设置后生效');
  });
}
async function detectStorage(){
  const b=$('detectStorageBtn');if(!b)return;b.disabled=true;b.textContent='检测中…';
  try{storageInfo=await api('/api/storage');renderStorage();toast('已列出当前可见目录')}
  catch(err){toast(err.message,true)}
  finally{b.disabled=false;b.textContent='检测可用磁盘'}
}
async function generateMcp(){
  const b=$('genMcpBtn');b.disabled=true;b.textContent='生成中…';
  try{
    const d=await api('/api/mcp/config');
    $('mcpMeta').textContent=`${d.install} · 地址 ${d.base_url} · 密钥 ${d.key}`;
    $('mcpPrompt').value=d.prompt;$('mcpConfig').value=d.config;
    $('mcpResult').classList.remove('hidden');
    toast('已生成 AI 接入提示词');
  }catch(err){toast(err.message,true)}
  finally{b.disabled=false;b.textContent='启用 AI 操控 / 生成提示词'}
}
async function copyText(value,okText){
  try{await navigator.clipboard.writeText(value||'');toast(okText)}
  catch(err){toast('复制失败，请手动选中文本',true)}
}
function renderAuth(){
  $('authNotice').classList.toggle('hidden',Object.keys(PAN).some(authorized));
  $('authList').innerHTML=Object.keys(PAN).map(pan=>{
    const ok=authorized(pan),profile=appState.auth?.[pan]?.profile||{},methods=pan==='guangya'?'官方 App 扫码授权':'扫码或 Cookie';
    const name=profile.name||'',avatar=profile.avatar?`<img src="${esc(profile.avatar)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">`:'';
    const account=ok?`<div class="auth-account"><span class="auth-avatar ${pan}">${PAN[pan].short}${avatar}</span><div><b>${esc(name||'账号已连接')}</b><small>${esc(name?'已绑定账号':'账号资料暂不可用')}</small></div></div>`:'';
    return `<article class="auth-card"><div class="auth-card-head"><span class="pan-logo ${pan}">${PAN[pan].short}</span><h3>${PAN[pan].name}网盘</h3></div>${account}<div class="auth-state ${ok?'ok':''}"><i></i>${ok?'已授权，可以使用':'尚未授权'}</div><p>${methods}。${pan==='guangya'?'登录状态为本机访问令牌，官方接口暂不返回昵称和头像。':''}</p><div class="auth-actions"><button class="soft full" data-auth="${pan}">${ok?'重新授权 / 检查':'立即授权'}</button>${ok?`<div class="auth-link-row"><button class="text-btn" data-switch="${pan}">更换账号</button><button class="text-btn danger" data-unlink="${pan}">解除绑定</button></div>`:''}</div></article>`}).join('');
  document.querySelectorAll('[data-auth]').forEach(b=>b.onclick=()=>openAuth(b.dataset.auth));
  document.querySelectorAll('[data-switch]').forEach(b=>b.onclick=()=>changeAccount(b.dataset.switch));
  document.querySelectorAll('[data-unlink]').forEach(b=>b.onclick=()=>unlinkAccount(b.dataset.unlink));
}
async function changeAccount(pan){
  if(!authorized(pan)){openAuth(pan);return}
  if(!confirm(`扫码成功后会用新账号覆盖快影当前${PAN[pan].name}授权；取消扫码不会改变现有账号。继续？`))return;
  openAuth(pan);
}
async function unlinkAccount(pan){
  if(!confirm(`只清除快影在这台 NAS 上保存的${PAN[pan].name}授权，不会影响其他项目。清除后需要重新授权才能使用。继续？`))return;
  try{
    await api('/api/auth/logout',{method:'POST',body:{pan,confirm:true}});
    await loadState();
    toast('已解除快影本机授权');
  }catch(err){toast(err.message,true)}
}
function renderActivity(){$('activity').innerHTML=appState.activity?.length?appState.activity.map(x=>`<div class="activity-row"><time>${esc(timeText(x.created_at))}</time>${esc(x.message)}</div>`).join(''):'<div class="empty">还没有运行记录</div>'}
function renderAll(){
  if(appState.version&&$('appVersion'))$('appVersion').textContent='v'+appState.version;
  if(appState.issues_url){
    if($('betaGithubLink'))$('betaGithubLink').href=appState.issues_url;
    if($('footerFeedback'))$('footerFeedback').href=appState.issues_url;
  }
  renderSetup();if(!settingsDirty)renderSettings();renderAuth();renderSubs();renderJobs();renderPatrol();renderActivity();renderDouban();renderResults();
}
// 首次使用引导弹窗：只弹一次。未授权时页面本身已带到授权页，不再叠加弹窗。
function showGuideOnce(){
  const dialog=$('guideDialog');
  if(localStorage.getItem('kuaiying_guide_done')||dialog.open)return;
  if(!Object.keys(PAN).some(authorized))return;
  $('guideAuth').classList.add('hidden');
  dialog.showModal();
}
$('guideDialog').addEventListener('close',()=>{
  localStorage.setItem('kuaiying_guide_done','1');
  if(activeTab!=='search')switchTab('search');
  showBetaNoticeOnce();
});
$('guideDone').onclick=()=>$('guideDialog').close();
if($('betaDialog'))$('betaDialog').addEventListener('close',()=>localStorage.setItem('kuaiying_beta_notice_done','1'));
if($('betaDone'))$('betaDone').onclick=()=>$('betaDialog').close();
let stateRequest=null;
async function loadState(){if(stateRequest)return stateRequest;stateRequest=(async()=>{const data=await api('/api/state');appState=data;$('login').classList.add('hidden');renderAll();promptAuthorizeIfNeeded();showGuideOnce();showBetaNoticeOnce()})();try{return await stateRequest}finally{stateRequest=null}}
$('loginForm').onsubmit=async e=>{e.preventDefault();KEY=$('loginKey').value.trim();localStorage.setItem('kuaiying_key',KEY);$('loginError').textContent='';try{await loadState()}catch(err){$('loginError').textContent=err.message}};

let searchPhaseText='',searchStartedAt=0,searchTicker=null,verifyRequestBusy=false;
function loadingLine(){
  const seconds=searchStartedAt?Math.max(1,Math.round((Date.now()-searchStartedAt)/1000)):0;
  return `${searchPhaseText}（已用 ${seconds} 秒）`;
}
function setLoading(text){
  searchPhaseText=text;
  const line=loadingLine();
  // 豆瓣回来前显示整屏加载；回来后豆瓣列表直接可用，进度显示在右侧资源栏。
  $('loadingText').textContent=line;
  if(!$('resultArea').classList.contains('hidden'))$('resultCount').textContent=line;
}
async function pollVerifyProgress(){
  if(!searchTitle||!searchTicker||verifyRequestBusy)return;
  verifyRequestBusy=true;const seq=searchSeq;
  try{
    const data=await api('/api/search/progress?title='+encodeURIComponent(searchTitle));
    if(seq!==searchSeq)return;
    const p=data.progress,line=(p&&p.total>0&&!p.done)?`${searchPhaseText}（已校验 ${p.checked} / ${p.total} 条）`:loadingLine();
    $('loadingText').textContent=line;
    if(!$('resultArea').classList.contains('hidden'))$('resultCount').textContent=line;
  }catch(e){}finally{verifyRequestBusy=false}
}
let bgSearching=false;
$('searchForm').onsubmit=async e=>{
  e.preventDefault();if($('searchBtn').disabled)return;
  const title=$('q').value.trim();if(!title)return;
  const seq=++searchSeq;
  searchTitle=title;doubanResults=[];doubanDone=false;doubanErrorNote='';
  searchResults=[];searchDrives=[];searchCleanMeta={};panFilter='all';
  resourceSearchState='searching';resourceNote='';
  resultPage=1;resultTotal=0;resultHasMore=false;loadMoreBusy=false;allMode=false;bgSearching=false;
  $('welcome').classList.add('hidden');$('resultArea').classList.add('hidden');$('searchLoading').classList.remove('hidden');$('searchBtn').disabled=true;
  searchStartedAt=Date.now();setLoading('正在搜索豆瓣…');
  clearInterval(searchTicker);searchTicker=setInterval(pollVerifyProgress,1000);
  try{
    const data=await api('/api/search',{method:'POST',body:{title}});
    if(seq!==searchSeq)return;
    doubanResults=data.douban||[];searchDrives=data.drives||[];
    doubanDone=true;doubanErrorNote=data.douban_error||'';
    // 豆瓣已出：立刻显示左右两栏，左侧可以直接追剧，右侧原位显示校验进度。
    $('searchLoading').classList.add('hidden');$('resultArea').classList.remove('hidden');
    renderDouban();
    if(!searchDrives.length){
      clearInterval(searchTicker);searchTicker=null;
      resourceSearchState='no_auth';
      resourceNote=data.resource_error||'还没有授权任何网盘，尚未开始搜索片源';
      buildFilters();renderResults();
      $('searchBtn').disabled=false;
      return;
    }
    setLoading('豆瓣已返回，正在查找并校验片源…');
    renderResourceLoading(loadingLine());
    let fullDone=false;
    const fastReq=api('/api/search/resources/fast',{method:'POST',body:{title}}).then(quick=>{
      if(seq!==searchSeq)return;
      if(quick.drives)searchDrives=quick.drives;
      if((quick.results||[]).length){
        searchResults=mergeResourceResults(quick.results,searchResults);
        if(!fullDone){
          resourceSearchState='partial_searching';
          setLoading(`已先找到 ${quick.results.length} 条片源，正在继续检索更多渠道…`);
        }
        buildFilters();renderResults();
      }
    }).catch(()=>{
      if(seq!==searchSeq)return;
      if(!fullDone)setLoading('正在查找并校验更多片源…');
    });
    const fullReq=api('/api/search/resources',{method:'POST',body:{title}}).then(res=>{
      if(seq!==searchSeq)return;
      fullDone=true;searchDrives=res.drives||searchDrives;searchCleanMeta=res.clean_meta||{};
      if(res.searching){
        bgSearching=true;
        resourceSearchState=searchResults.length?'partial_searching':'searching';
        resourceNote=res.resource_error||'片源仍在后台查询，出来会自动显示…';
        pollSearchStatus(seq,title);
        return;
      }
      resultPage=res.page||1;resultTotal=res.total||0;resultHasMore=!!res.has_more;
      if((res.results||[]).length){
        searchResults=mergeResourceResults(searchResults,res.results);
        resourceSearchState='done';
        resourceNote=res.resource_error||'';
      }else if(searchResults.length){
        resourceSearchState='done';
        resourceNote=res.resource_error||'';
      }else{
        resourceSearchState=res.search_state||'done';
        resourceNote=res.resource_error||'';
      }
    }).catch(err=>{
      if(seq!==searchSeq)return;
      fullDone=true;resultHasMore=false;
      if(searchResults.length){
        resourceSearchState='done';
        resourceNote='部分搜索源响应较慢，已先展示当前找到的片源';
      }else{
        resourceSearchState='service_error';
        resourceNote=err.message||'搜片服务响应超时，尚未完成搜索';
      }
    });
    await Promise.allSettled([fastReq,fullReq]);
    if(seq!==searchSeq)return;
    if(!bgSearching){
      clearInterval(searchTicker);searchTicker=null;
    }
    $('searchLoading').classList.add('hidden');
    $('resultArea').classList.remove('hidden');
    renderDouban();
    buildFilters();renderResults();
    $('searchBtn').disabled=false;
  }catch(err){
    if(seq!==searchSeq)return;
    clearInterval(searchTicker);searchTicker=null;
    resourceSearchState='idle';
    toast(err.message,true);$('searchLoading').classList.add('hidden');$('welcome').classList.remove('hidden');$('searchBtn').disabled=false;
  }
};
async function pollSearchStatus(seq,title){
  for(let i=0;i<40;i++){
    await new Promise(r=>setTimeout(r,3000));
    if(seq!==searchSeq)return;
    try{
      const res=await api('/api/search/resources/status',{method:'POST',body:{title}});
      if(seq!==searchSeq)return;
      if(res.searching){
        resourceSearchState=searchResults.length?'partial_searching':'searching';
        setLoading('片源仍在后台查询，已经找到的会先显示…');
        if(!searchResults.length)renderResourceLoading(loadingLine());
        else renderResults();
        continue;
      }
      bgSearching=false;
      clearInterval(searchTicker);searchTicker=null;
      if(res.drives)searchDrives=res.drives;
      if(res.clean_meta)searchCleanMeta=res.clean_meta;
      if((res.results||[]).length)searchResults=mergeResourceResults(searchResults,res.results);
      resultPage=res.page||1;resultTotal=res.total||0;resultHasMore=!!res.has_more;
      resourceSearchState=searchResults.length?'done':(res.search_state||'done');
      resourceNote=res.resource_error||'';
      buildFilters();
      renderResults();
      return;
    }catch(e){}
  }
  if(seq===searchSeq){
    bgSearching=false;
    clearInterval(searchTicker);searchTicker=null;
    resourceSearchState=searchResults.length?'done':'service_error';
    resourceNote=searchResults.length?'':'后台查询耗时较长尚未结束，稍后重新搜索同一片名即可取结果';
    renderResults();
  }
}
function renderResourceLoading(message='豆瓣结果已返回，正在查找网盘资源…'){
  $('resultCount').textContent=message;
  $('results').innerHTML='<div class="follow-guide"><b>想省事：直接点左边影片的「＋ 追剧」</b><p>后台会自动找片源、秒存到网盘（通常几十秒完成），有新集自动更新，不用在这里等。</p><p class="follow-guide-sub">只有想自己挑片源，才等校验完成后点「转存」或「下载到 NAS」。</p></div><div class="empty resource-loading"><span class="spinner"></span><b>正在查找并校验片源…</b><p>搜索完成前不会判定为无片源，请稍候。</p></div>';
  $('noFiltered').classList.add('hidden');$('resourceEmpty').classList.add('hidden');
}
function mergeResourceResults(){
  const seen=new Set(),out=[];
  const wanted=(appState.config?.qualities?.length)?appState.config.qualities:['1080p'];
  const qRank=q=>{
    if(!q)return wanted.length+1;
    const idx=wanted.indexOf(q);
    if(idx>=0)return idx;
    const fallback={'1080p':10,'720p':11,'2160p':20,'remux':21};
    return fallback[q]??15;
  };
  for(const group of arguments)for(const item of group||[]){
    const key=[item.pan||'',item.share_url||'',item.coverage_label||''].join('|');
    if(seen.has(key))continue;seen.add(key);out.push(item);
  }
  const sizeTier=item=>{
    const size=Number(item.size_bytes||0);if(!size)return 2;
    const eps=Math.max(1,Number(item.file_count||0),(item.coverage||[]).reduce((n,r)=>n+Math.max(0,Number(r.end||0)-Number(r.start||0)+1),0));
    const limit=eps>1?1.5*1024**3*eps:4*1024**3;
    return size<=limit?0:1;
  };
  const preferredDrive=appState.config?.target_drive||'';
  const driveTier=item=>(preferredDrive&&item.pan===preferredDrive)?0:1;
  if(!allMode)out.sort((a,b)=>driveTier(a)-driveTier(b)||sizeTier(a)-sizeTier(b)||qRank(a.quality)-qRank(b.quality)||(a.source==='kuaisou'?0:1)-(b.source==='kuaisou'?0:1));
  return out;
}
function subscriptionOf(d){const subs=appState.subscriptions||[];if(d.id)return subs.find(s=>String(s.douban_id||'')===String(d.id));return subs.find(s=>s.title===d.title)}
function isSubscribed(d){return !!subscriptionOf(d)}
function sameTitleSubscribed(d){return !subscriptionOf(d)&&(appState.subscriptions||[]).some(s=>s.title===d.title)}
function titleKey(value){return String(value??'').toLowerCase().replace(/[\s·:：\-—_（）()【】\[\]《》]/g,'')}
function doubanReliableMatch(title,list){
  const key=titleKey(title);
  return (list||[]).some(d=>titleKey(d.title)===key&&(String(d.rating||'').trim()||Number(d.rating_count||0)>0));
}
function keywordFollowed(title){return (appState.subscriptions||[]).some(s=>s.title===title)}
function renderDouban(error){
  if(error!==undefined)doubanErrorNote=error;
  if(!searchTitle||!doubanDone){
    $('doubanEmpty').classList.add('hidden');
    return;
  }
  const matched=doubanReliableMatch(searchTitle,doubanResults);
  const keyword=searchTitle&&!matched;
  const followed=keyword&&keywordFollowed(searchTitle);
  const keywordCard=keyword?`<article class="douban-card keyword-card">
    <span class="douban-poster placeholder keyword">词</span>
    <div class="douban-info"><h3>${esc(searchTitle)}</h3><p class="douban-meta">按关键词直接搜片源</p><p class="keyword-note">豆瓣无该剧</p></div>
    <div class="keyword-actions"><button class="soft follow-btn ${followed?'followed':''}" data-keyword-follow="1" ${followed?'disabled':''}>${followed?'已追剧':'＋ 追剧'}</button><button class="text-btn" data-keyword-resources="1">看片源 ↓</button></div>
  </article>`:'';
  $('doubanCount').textContent=doubanResults.length?`${doubanResults.length} 部`:'';
  $('doubanList').innerHTML=keywordCard+doubanResults.map((d,i)=>{
    const followed=isSubscribed(d),sameTitle=sameTitleSubscribed(d),meta=[d.year,d.region,d.genre].filter(Boolean).join(' · ')||d.subtitle||'';
    const cover=d.cover?`<img class="douban-poster" src="${esc(d.cover)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.classList.add('broken')">`:'<span class="douban-poster placeholder">影</span>';
    return `<article class="douban-card">${cover}<div class="douban-info"><h3>${esc(d.title)}</h3><p class="douban-meta">${esc(meta)}</p><p class="douban-rating">${d.rating?`★ ${esc(d.rating)}`:'暂无评分'}${d.rating_count?` <span class="muted">${Number(d.rating_count).toLocaleString()} 人</span>`:''}</p></div><button class="soft follow-btn ${followed?'followed':''}" data-follow="${i}" ${followed||sameTitle?'disabled':''}>${followed?'已追剧':sameTitle?'同名剧已追':'＋ 追剧'}</button></article>`}).join('');
  $('doubanEmpty').classList.toggle('hidden',!!doubanResults.length||keyword);
  if(!doubanResults.length&&!keyword)$('doubanEmpty').innerHTML=`<b>豆瓣没有匹配的影片</b><p>${esc(doubanErrorNote||'换个片名试试，或检查 NAS 是否能访问豆瓣。')}</p>`;
  $('doubanList').querySelectorAll('[data-follow]').forEach(b=>b.onclick=()=>followDouban(Number(b.dataset.follow),b));
  const kf=$('doubanList').querySelector('[data-keyword-follow]');
  if(kf)kf.onclick=()=>followKeyword(kf);
  const kr=$('doubanList').querySelector('[data-keyword-resources]');
  if(kr)kr.onclick=()=>$('resourcePanel').scrollIntoView({behavior:'smooth',block:'start'});
}
async function followKeyword(button){
  const title=searchTitle;if(!title)return;button.disabled=true;button.textContent='正在添加…';
  try{const res=await api('/api/subscriptions',{method:'POST',body:{title,meta:'豆瓣无该剧，按关键词追剧'}});toast(res.run_now?'已加入追剧，正在后台搜索并转存片源':'已加入追剧，后台会自动找片源');await loadState()}
  catch(err){toast(err.message,true);button.disabled=false;button.textContent='＋ 追剧'}
}
async function followDouban(index,button){
  const d=doubanResults[index];if(!d)return;button.disabled=true;button.textContent='正在添加…';
  try{const res=await api('/api/subscriptions',{method:'POST',body:{title:d.title,douban_id:d.id,cover:d.cover,meta:d.subtitle,media_type:d.kind||''}});toast(res.run_now?'已加入追剧，正在后台搜索并转存片源':'已加入追剧，后台会自动找片源');await loadState()}
  catch(err){toast(err.message,true);button.disabled=false;button.textContent='＋ 追剧'}
}
function buildFilters(){
  const pans=[...new Set(searchResults.map(x=>x.pan))].filter(p=>Object.hasOwn(PAN,p));$('panFilters').innerHTML='<button class="active" data-pan="all">全部来源</button>'+pans.map(p=>`<button data-pan="${esc(p)}">${esc(PAN[p].name)}</button>`).join('');
  $('panFilters').querySelectorAll('button').forEach(b=>b.onclick=()=>{panFilter=b.dataset.pan;$('panFilters').querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));renderResults()});
  const qualities=[...new Set(searchResults.map(x=>x.quality).filter(Boolean))];$('filterQuality').innerHTML='<option value="all">全部清晰度</option>'+qualities.map(q=>`<option value="${esc(q)}">${esc(q)}</option>`).join('');$('filterQuality').value='all';
}
$('filterQuality').onchange=()=>renderResults();
function renderResults(note){
  if(note!==undefined)resourceNote=note;
  // 尚未发起任何搜索时绝不预填“没有片源”空态，防止首次进入或后台轮询闪出误导提示。
  if(!searchTitle||resourceSearchState==='idle'){
    $('resultCount').textContent='';
    $('results').innerHTML='';
    $('noFiltered').classList.add('hidden');
    $('resourceEmpty').classList.add('hidden');
    return;
  }
  const stillSearching=!!(searchTicker||bgSearching||resourceSearchState==='searching'||resourceSearchState==='partial_searching');
  if(stillSearching&&!searchResults.length){
    renderResourceLoading(resourceNote||loadingLine());
    return;
  }
  const quality=$('filterQuality')?.value||'all';
  const items=searchResults.filter(x=>(panFilter==='all'||x.pan===panFilter)&&(quality==='all'||x.quality===quality));
  const scope=searchDrives.length?`已搜 ${searchDrives.map(p=>PAN[p]?.name||p).join('、')} · `:'';
  const clean=searchCleanMeta||{},bits=[];
  if(clean.filtered_quality&&!allMode)bits.push(`已过滤高码率/4K ${clean.filtered_quality} 条`);
  if(clean.dedupe_removed)bits.push(`本地去重 ${clean.dedupe_removed} 条`);
  if(clean.ai?.used)bits.push(`AI 清洗剔除 ${clean.ai.dropped} 条`);
  else if(clean.ai?.error)bits.push('AI 清洗失败，已用本地规则');
  const cleanText=bits.length?` · ${bits.join(' · ')}`:'';
  const shown=searchResults.length,totalText=resultTotal>shown?`已显示 ${shown} / 候选共 ${resultTotal} 条`:`共 ${shown} 条`;
  const partialSearching=resourceSearchState==='partial_searching'||(bgSearching&&searchResults.length>0);
  if(!searchResults.length){
    $('results').innerHTML='';
    $('noFiltered').classList.add('hidden');
    $('resourceEmpty').classList.remove('hidden');
    if(resourceSearchState==='no_auth'){
      $('resultCount').textContent='尚未授权网盘，暂未开始搜索片源';
      $('resourceEmpty').innerHTML=`<b>还没有授权网盘，尚未开始搜索片源</b><p>${esc(resourceNote||'先到「设置 → 网盘授权」绑定一个网盘，授权后即可搜索并秒存片源。')}</p><button class="primary" data-go-auth="1">去授权网盘</button>`;
      const authBtn=$('resourceEmpty').querySelector('[data-go-auth]');
      if(authBtn)authBtn.onclick=()=>{switchTab('settings');switchSettingsTab('auth')};
      return;
    }
    if(resourceSearchState==='service_error'){
      $('resultCount').textContent='搜索服务暂未完成查询';
      $('resourceEmpty').innerHTML=`<b>搜片服务暂未就绪或响应超时，本次尚未完成搜索</b><p>${esc(resourceNote||'内置搜片服务可能刚启动或网络抖动，稍等几秒再试即可。')}</p><button class="primary" data-retry-search="1">重新搜索</button>`;
      const retryBtn=$('resourceEmpty').querySelector('[data-retry-search]');
      if(retryBtn)retryBtn.onclick=()=>$('searchForm').requestSubmit();
      return;
    }
    if(resourceSearchState==='filtered_empty'){
      $('resultCount').textContent=resourceNote||'已按你的清晰度设置过滤高码率片源';
      $('resourceEmpty').innerHTML=`<b>没有符合所选清晰度的片源</b><p>${esc(resourceNote)}。为避免自动下载慢速 4K 大包已为你隐藏；如确实需要，可到设置开启对应清晰度或展开全部原始结果。</p><button class="soft" data-show-all="1">展开全部清晰度结果</button>`;
      const allBtn=$('resourceEmpty').querySelector('[data-show-all]');
      if(allBtn)allBtn.onclick=()=>showAllResults(allBtn);
      return;
    }
    $('resultCount').textContent=(resourceNote||`${scope}已搜索完成，共 0 条`)+cleanText;
    $('resourceEmpty').innerHTML=`<b>已搜索完成，暂未找到可用片源</b><p>${esc(resourceNote||'失效链接已自动剔除。可以换个简称，或点下方查看未过滤的原始命中。')}</p><button class="soft" data-show-all="1">展开全部原始结果</button><p class="follow-guide-sub">会跳过片名匹配、清晰度过滤和链接验活，把搜索源里的原始命中全列出来，自己挑。</p>`;
    const allBtn=$('resourceEmpty').querySelector('[data-show-all]');
    if(allBtn)allBtn.onclick=()=>showAllResults(allBtn);
    return;
  }
  $('resourceEmpty').classList.add('hidden');
  $('resultCount').textContent=(partialSearching?`已先展示 ${shown} 条片源，正在继续检索更多渠道…`:(resourceNote||`${scope}${totalText}`))+cleanText;
  const inlineBanner=partialSearching?`<div class="inline-searching"><span class="spinner sm"></span><span>正在后台继续搜索并校验更多片源，新结果会自动合并进来…</span></div>`:'';
  let pager='';
  if(items.length){
    const moreBtn=`<button class="soft" data-load-more="1" ${loadMoreBusy?'disabled':''}>${loadMoreBusy?'正在加载…':'加载更多'}</button>`;
    if(resultHasMore){
      pager=`<div class="load-more">${moreBtn}<p class="muted">${totalText}，每页 20 条，点一次多一页，翻到底就全了</p></div>`;
    }else if(allMode){
      pager=`<div class="load-more"><span class="muted">已经到底了，${totalText}</span></div>`;
    }else if(!partialSearching){
      pager=`<div class="load-more"><button class="soft" data-show-all="1">展开全部原始结果</button><p class="muted">${totalText} · 想看其它清晰度（如 4K）或未验活链接，可展开全部原始命中</p></div>`;
    }
  }
  $('results').innerHTML=inlineBanner+items.map(x=>{
    const tags=[`<span class="tag">${PAN[x.pan]?.name||esc(x.pan)}</span>`,`<span class="tag quality">${esc(x.quality||'清晰度未知')}</span>`];
    const srcLabel=(x.source==='kuaisou'||x.source_label==='快搜')?'':x.source_label;
    if(srcLabel)tags.push(`<span class="tag source">${esc(srcLabel)}</span>`);
    if(x.file_count)tags.push(`<span class="tag">${x.file_count} 个文件</span>`);
    if(x.coverage_label)tags.push(`<span class="tag episode">${esc(x.coverage_label)}</span>`);
    if(x.passcode)tags.push('<span class="tag">有提取码</span>');
    if(x.unverified)tags.push('<span class="tag warn">未验活</span>');
    if(x.size_bytes)tags.push(`<span class="tag">${bytes(x.size_bytes)}</span>`);
    const canUse=!searchDrives.length||searchDrives.includes(x.pan);
    const actions=canUse?`<div class="result-actions"><button class="soft" data-id="${x.id}" data-action="transfer">转存</button><button class="primary" data-id="${x.id}" data-action="download">下载到 NAS</button></div>`:`<div class="result-actions"><span class="muted">未授权${PAN[x.pan]?.name||esc(x.pan)}，到设置授权后可转存</span></div>`;
    return `<article class="result-card"><a class="result-main" href="${esc(x.share_url)}" target="_blank" rel="noopener noreferrer" title="打开原分享"><span class="pan-logo ${esc(x.pan)}">${PAN[x.pan]?.short||'盘'}</span><div class="result-info"><h3>${esc(x.raw_title||x.title)}</h3><div class="tags">${tags.join('')}</div></div><span class="open-hint">查看 ↗</span></a>${actions}</article>`}).join('')+pager;
  if(!items.length&&partialSearching){
    $('noFiltered').innerHTML='<b>正在继续搜索符合该筛选条件的片源…</b><p>当前仅返回首批结果，全量搜索完成后会自动刷新。</p>';
  }else{
    $('noFiltered').innerHTML='<b>没有符合筛选条件的资源</b><p>换个来源或清晰度看看。</p>';
  }
  $('noFiltered').classList.toggle('hidden',items.length>0);
  $('results').querySelectorAll('[data-show-all]').forEach(b=>b.onclick=()=>showAllResults(b));
  const moreBtn=$('results').querySelector('[data-load-more]');
  if(moreBtn)moreBtn.onclick=()=>loadMore(moreBtn);
  $('results').querySelectorAll('[data-action]').forEach(b=>b.onclick=()=>quickAction(b.dataset.id,b.dataset.action,b));
}
async function loadMore(button){
  const title=searchTitle;if(!title||loadMoreBusy)return;
  const seq=searchSeq;
  loadMoreBusy=true;button.disabled=true;button.textContent='正在校验下一批…';
  const keepQuality=$('filterQuality')?.value||'all',keepPan=panFilter;
  try{
    const res=await api('/api/search/resources/more',{method:'POST',body:{title,page:resultPage+1,mode:allMode?'all':'full'}});
    if(seq!==searchSeq)return;
    resultPage=res.page||resultPage+1;resultTotal=res.total||resultTotal;resultHasMore=!!res.has_more;
    const rows=res.results||[];
    if(rows.length)searchResults=mergeResourceResults(searchResults,rows);
    loadMoreBusy=false;
    buildFilters();
    if($('filterQuality')&&[...$('filterQuality').options].some(o=>o.value===keepQuality))$('filterQuality').value=keepQuality;
    panFilter=[...$('panFilters').children].some(b=>b.dataset.pan===keepPan)?keepPan:'all';
    $('panFilters').querySelectorAll('button').forEach(b=>b.classList.toggle('active',b.dataset.pan===panFilter));
    renderResults(rows.length?'':`这一页没有新片子，${resultHasMore?'继续加载':'已经到底'}`);
    if(!rows.length&&resultHasMore)toast('这一页都失效了，再点一次加载更多');
  }catch(err){
    if(seq!==searchSeq)return;
    loadMoreBusy=false;toast(err.message,true);
    button.disabled=false;button.textContent='加载更多';
  }
}
async function showAllResults(button){
  const title=searchTitle;if(!title)return;
  const seq=searchSeq;
  const old=button.textContent;button.disabled=true;button.textContent='正在把原始命中全倒出来…';
  const merge=(rows)=>{const before=searchResults.length;searchResults=mergeResourceResults(rows,searchResults);return searchResults.length-before};
  try{
    const res=await api('/api/search/resources/all',{method:'POST',body:{title}});
    if(seq!==searchSeq)return;
    if(res.drives)searchDrives=res.drives;
    allMode=true;
    resourceSearchState='done';
    resultPage=res.page||1;resultTotal=res.total||0;resultHasMore=!!res.has_more;
    let added=merge(res.results||[]);
    // 第一页可能全是被筛掉的重复/失效，往后翻几页再判断到底有没有新东西。
    let guard=0;
    while(!added&&resultHasMore&&guard<3){
      const more=await api('/api/search/resources/more',{method:'POST',body:{title,page:resultPage+1,mode:'all'}});
      if(seq!==searchSeq)return;
      resultPage=more.page||resultPage+1;resultTotal=more.total||resultTotal;resultHasMore=!!more.has_more;
      added=merge(more.results||[]);
      guard++;
    }
    if(!added&&!resultHasMore){
      toast(res.resource_error||'搜索源里也没有更多命中了，换个名字更实在',true);
      button.disabled=false;button.textContent=old;return;
    }
    buildFilters();
    renderResults(`已放出原始结果：${totalTextNow()}，没按片名和清晰度筛选，也没验活，失效的自己跳过`);
    toast('已切到原始结果，底部可以继续加载');
  }catch(err){if(seq!==searchSeq)return;toast(err.message,true);button.disabled=false;button.textContent=old}
}
function totalTextNow(){const shown=searchResults.length;return resultTotal>shown?`已显示 ${shown} / 原始命中 ${resultTotal} 条`:`共 ${shown} 条`}
async function quickAction(id,action,button){
  button.disabled=true;const old=button.textContent;button.textContent='提交中…';
  try{
    const res=await api('/api/jobs',{method:'POST',body:{id,title:searchTitle||undefined,action}});
    if(res.duplicate)toast(action==='download'?'这条资源已有正在进行的下载任务，无需重复提交':'这条资源已有正在进行的转存任务，无需重复提交');
    else toast(action==='download'?'已开始下载，去「我的追剧」看进度':'已开始转存，去「我的追剧」看进度');
    button.textContent='已提交';setTimeout(()=>{button.disabled=false;button.textContent=old},2500);
    await refreshJobs();updateBadge();
  }catch(err){toast(err.message,true);button.disabled=false;button.textContent=old}
}
function updateBadge(){const jobs=appState.jobs||[],active=jobs.filter(x=>['queued','transferring','downloading','cleaning'].includes(x.status));$('activeBadge').textContent=active.length;$('activeBadge').classList.toggle('hidden',!active.length)}
function jobStatusText(j){
  if(j.status_label)return j.status_label;
  if(j.status==='completed')return j.action==='transfer'?'转存完成':'下载完成';
  return STATUS[j.status]||j.status;
}
function renderJobs(){
  const jobs=appState.jobs||[],active=jobs.filter(x=>['queued','transferring','downloading','cleaning'].includes(x.status));
  // “片源过大，已删除转存，继续找下一条”是自动换源的中间态，不是用户需要处理的失败；
  // 默认列表隐藏，运行记录里仍有完整日志；点“失败”筛选仍可查看。
  const autoRetryError=j=>j.status==='error'&&/片源过大/.test(`${j.message||''}${j.error||''}`)&&/(已删除转存|继续找下一条)/.test(`${j.message||''}${j.error||''}`);
  updateBadge();
  const items=jobs.filter(x=>{
    if(taskFilter!=='failed'&&autoRetryError(x))return false;
    if(taskFilter==='all')return true;
    if(taskFilter==='active')return active.includes(x);
    if(taskFilter==='transferred')return !!(x.cloud_done||x.transfer_done)||(x.action==='transfer'&&x.status==='completed');
    return x.status===taskFilter;
  });
  $('jobs').innerHTML=items.length?items.map(j=>{
    const running=['queued','transferring','downloading','cleaning'].includes(j.status),progress=j.status==='completed'?100:Math.max(0,Math.min(100,j.progress||0));
    const toLocal=j.action==='download'||j.action==='fetch';
    const flow=toLocal?`${PAN[j.target_drive]?.name||esc(j.target_drive)} → 本地`:`网盘端 · ${PAN[j.target_drive]?.name||esc(j.target_drive)}`;
    const kind=j.action==='fetch'?'从网盘下载':toLocal?'转存并下载到 NAS':'转存到网盘';
    const jobSrc=(j.source_label&&j.source_label!=='快搜')?j.source_label:'';
    const mergeMeta=(j.merged_subscription&&Number(j.source_count||1)>1)?`合并 ${j.source_count} 个片源`:'';
    const meta=[j.action==='fetch'?null:j.quality,j.episode_label,mergeMeta,jobSrc,flow,kind,timeText(j.status==='completed'?(j.updated_at||j.created_at):j.created_at)].filter(Boolean).join(' · ');
    const cloudDone=!!(j.cloud_done||j.transfer_done);
    const transferChip=cloudDone?`<span class="transfer-chip">${esc(j.cloud_badge||'✓ 云端已完成')}</span>`:'';
    const statusClass=j.action==='transfer'&&j.status==='completed'?'transferred':(running?'active':j.status);
    const summaryHtml=(j.summary_lines&&j.summary_lines.length)?`<div class="job-summary-box">${j.summary_lines.map(line=>`<div class="job-summary-line">${esc(line)}</div>`).join('')}</div>`:'';
    const paths=[];
    if(j.remote_folder&&j.cleanup_status!=='done')paths.push(`<span>☁ 网盘目录：${esc(j.remote_folder)}</span>`);
    if(j.local_path)paths.push(`<span>⬇ 本地位置：${esc(j.local_path)}</span>`);
    return `<article class="job-card" data-job-open="${j.id}"><div class="job-top"><div><div class="job-headline"><h3>${esc(j.title)}</h3><span class="place-badge ${toLocal?'local':'cloud'}">${toLocal?'⬇ 本地':'☁ 云端'}</span></div><div class="job-meta">${esc(meta)}</div></div><div class="job-badges">${transferChip}<span class="status ${statusClass}">${esc(jobStatusText(j))}</span></div></div><div class="progress-track"><i style="width:${progress}%"></i></div><div class="job-message">${esc(j.message||'等待处理')}${j.total_bytes?` · ${bytes(j.downloaded_bytes)} / ${bytes(j.total_bytes)}`:''}</div>${summaryHtml}${j.error?`<div class="job-error">${esc(j.error)}</div>`:''}<div class="job-bottom"><div class="job-paths">${paths.join('')}</div><div class="job-actions">${j.cleanup_status==='failed'&&j.action!=='fetch'?`<button class="text-btn" data-retry-cleanup="${j.id}">重试清理</button>`:''}${running?`<button class="text-btn danger" data-cancel-job="${j.id}" data-merged="${j.merged_subscription?'1':''}" ${j.cancel_requested?'disabled':''}>${j.cancel_requested?'取消中…':'取消任务'}</button>`:'<button class="text-btn danger" data-delete-job="'+j.id+'">删除</button>'}</div></div></article>`}).join(''):'<div class="empty"><b>这里还没有下载或转存任务</b><p>转存通常几十秒完成并在此显示「云端已完成」；同一部追剧的多片源转存与下载会自动归并在一条任务内展示。</p></div>';
  $('jobs').querySelectorAll('[data-job-open]').forEach(el=>el.onclick=e=>{if(e.target.closest('button'))return;openJob(el.dataset.jobOpen)});
  $('jobs').querySelectorAll('[data-job-open]').forEach(el=>{const j=jobs.find(x=>String(x.id)===el.dataset.jobOpen);if(j?.status==='error'){const button=document.createElement('button');button.className='text-btn';button.textContent='重试任务';button.onclick=async e=>{e.stopPropagation();button.disabled=true;try{await api(`/api/jobs/${j.id}/retry`,{method:'POST',body:{merged:!!j.merged_subscription}});toast('已重新提交任务');await refreshJobs()}catch(err){toast(err.message,true)}finally{button.disabled=false}};el.querySelector('.job-actions').prepend(button)}});
  $('jobs').querySelectorAll('[data-retry-cleanup]').forEach(b=>b.onclick=async e=>{e.stopPropagation();try{await api(`/api/jobs/${b.dataset.retryCleanup}/cleanup`,{method:'POST',body:{}});toast('已开始重试清理');refreshJobs()}catch(ex){toast(ex.message,true)}});
  $('jobs').querySelectorAll('[data-cancel-job]').forEach(b=>b.onclick=async e=>{
    e.stopPropagation();
    b.disabled=true;b.textContent='取消中…';
    try{
      await api(`/api/jobs/${b.dataset.cancelJob}/cancel`,{method:'POST',body:{merged:b.dataset.merged==='1'}});
      toast('已取消任务');
      await refreshJobs();await loadState();
    }catch(ex){toast(ex.message,true);b.disabled=false;b.textContent='取消任务'}
  });
  $('jobs').querySelectorAll('[data-delete-job]').forEach(b=>b.onclick=e=>{
    e.stopPropagation();
    const j=(appState.jobs||[]).find(x=>String(x.id)===b.dataset.deleteJob);if(!j)return;
    deleteJobId=j.id;deleteJobMerged=!!j.merged_subscription;
    const targetInfo=[j.remote_folder?`网盘：${j.remote_folder}`:null,j.local_path?`本地：${j.local_path}`:null].filter(Boolean).join(' ｜ ');
    $('deleteJobMeta').textContent=`${j.title} · ${j.action==='download'||j.action==='fetch'?'下载到 NAS':'转存到网盘'}`+(targetInfo?`（${targetInfo}）`:'');
    $('deleteJobNote').textContent=j.subscription_id?'将删除这部追剧任务对应的云端/本地文件与记录。这部剧仍在追剧中，若删除导致缺集，下次巡检会自动补齐；不想补回请先在「我的追剧」移除。':'';
    $('deleteJobDialog').showModal();
  });
}
// 点开任务看详情；已经转存到网盘的，可以直接再下载到 NAS。
let jobDetail=null;
function openJob(id){
  const j=(appState.jobs||[]).find(x=>String(x.id)===String(id));if(!j)return;
  jobDetail=j;
  const kind=j.action==='fetch'?'从网盘下载':(j.action==='download'?'转存并下载到 NAS':'转存到网盘');
  $('jobDialogTitle').textContent=j.title||'任务详情';
  $('jobDialogMeta').textContent=[kind,j.action==='fetch'?'':j.quality,timeText(j.created_at)].filter(Boolean).join(' · ');
  const jobSrc=(j.source_label&&j.source_label!=='快搜')?j.source_label:'';
  const rows=[['状态',jobStatusText(j)],
    (j.cloud_done||j.transfer_done)?['云端状态',`${j.cloud_badge||'✓ 云端已完成'}（网盘端已就绪）`]:null,
    ['网盘',PAN[j.target_drive]?.name||j.target_drive||'-'],
    j.merged_subscription&&j.source_count>1?['片源合并',`共合并处理 ${j.source_count} 个片源`]:null,
    jobSrc?['来源',jobSrc]:null,j.remote_folder&&j.cleanup_status!=='done'?['网盘目录',j.remote_folder]:null,
    j.local_path?['本地位置',j.local_path]:null,
    j.total_bytes?['大小',`${bytes(j.downloaded_bytes)} / ${bytes(j.total_bytes)}`]:null,
    j.message?['情况',j.message]:null,j.error?['错误',j.error]:null].filter(Boolean);
  const subList=(j.sub_tasks&&j.sub_tasks.length>1)?`<div class="job-subtasks"><b>分片源明细（共 ${j.sub_tasks.length} 项）</b>${j.sub_tasks.map((st,idx)=>`<div class="job-subtask-item"><span>#${idx+1} ${esc(st.episode_label||st.raw_title||'片源')}</span><small>${esc(st.status_label)} · ${esc(st.message||'')}</small></div>`).join('')}</div>`:'';
  $('jobDialogBody').innerHTML=rows.map(([k,v])=>`<div class="job-detail-row"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('')+subList;
  const running=['queued','transferring','downloading','cleaning'].includes(j.status);
  $('jobDownloadBtn').classList.toggle('hidden',j.action==='fetch'||!j.remote_folder||j.cleanup_status==='done'||(j.action==='download'&&j.status==='completed'));
  if($('jobCancelBtn')){
    $('jobCancelBtn').classList.toggle('hidden',!running);
    $('jobCancelBtn').disabled=!!j.cancel_requested;
    $('jobCancelBtn').textContent=j.cancel_requested?'取消中…':'取消任务';
  }
  if(!$('jobDialog').open)$('jobDialog').showModal();
}
if($('jobCancelBtn'))$('jobCancelBtn').onclick=async()=>{
  if(!jobDetail)return;
  const btn=$('jobCancelBtn');btn.disabled=true;btn.textContent='取消中…';
  try{
    await api(`/api/jobs/${jobDetail.id}/cancel`,{method:'POST',body:{merged:!!jobDetail.merged_subscription}});
    $('jobDialog').close();
    toast('已取消任务');
    await refreshJobs();await loadState();
  }catch(e){toast(e.message,true);btn.disabled=false;btn.textContent='取消任务'}
};
$('jobDownloadBtn').onclick=async()=>{
  if(!jobDetail)return;
  const btn=$('jobDownloadBtn');btn.disabled=true;btn.textContent='正在提交…';
  try{
    const data=await api(`/api/jobs/${jobDetail.id}/download`,{method:'POST',body:{}});
    $('jobDialog').close();
    toast(data.duplicate?'这个目录已有下载任务在进行中':'已开始下载到 NAS，进度在「下载与转存」');
    await refreshJobs();
  }catch(e){toast(e.message,true)}
  finally{btn.disabled=false;btn.textContent='下载到 NAS'}
};
// 删除范围由用户选；云端和本地都只是「尝试删除」，没有的就跳过。
let deleteJobId=null,deleteJobMerged=false;
document.querySelectorAll('[data-delete-scope]').forEach(b=>b.onclick=async()=>{
  const scope=b.dataset.deleteScope,buttons=[...document.querySelectorAll('[data-delete-scope]')];
  buttons.forEach(x=>x.disabled=true);
  try{
    const data=await api(`/api/jobs/${deleteJobId}/delete`,{method:'POST',body:{scope,confirm:true,merged:deleteJobMerged}});
    const r=data.result||{},parts=[];
    if(scope!=='local')parts.push(r.cloud?`云端 ${r.cloud} 个文件`:'云端没有找到文件');
    if(scope!=='cloud')parts.push(r.local?`本地 ${r.local} 个文件`:'本地没有找到文件');
    const failed=(r.notes||[]).filter(x=>!x.includes('没有找到'));
    $('deleteJobDialog').close();
    toast(((r.cloud||r.local)?'已删除：':'')+parts.join('，')+(failed.length?'；'+failed.join('；'):''),!r.cloud&&!r.local);
    await refreshJobs();await loadState();
  }catch(e){toast(e.message,true)}
  finally{buttons.forEach(x=>x.disabled=false)}
});
let jobsRequestBusy=false;
async function refreshJobs(){if(jobsRequestBusy)return;jobsRequestBusy=true;try{const d=await api('/api/jobs');appState.jobs=d.jobs||[];renderJobs()}catch(e){}finally{jobsRequestBusy=false}}
$('refreshJobs').onclick=refreshJobs;
function renderPatrol(){
  const el=$('patrolSchedule');if(!el)return;
  const next=appState.next_patrol_at,sched=appState.patrol_schedule||'';
  if(appState.patrol_running){el.textContent='正在巡检中…';el.classList.add('running');return}
  el.classList.remove('running');
  el.textContent=(next?`下次自动巡检：${next}`:'下次自动巡检：启动后按排期执行')+(sched?` · ${sched}`:'')+' · 现在也可以点「立即巡检」';
}
if($('runPatrolBtn'))$('runPatrolBtn').onclick=async()=>{
  const b=$('runPatrolBtn');b.disabled=true;const old=b.textContent;b.textContent='已提交…';
  try{const r=await api('/api/patrol/run',{method:'POST',body:{}});toast(r.already_running?'已有一轮在跑，结束后会立刻再补一轮':'已开始巡检，稍后自动刷新进度');await loadState()}
  catch(e){toast(e.message,true)}
  finally{b.disabled=false;b.textContent=old}
};
$('taskFilters').querySelectorAll('button').forEach(b=>b.onclick=()=>{taskFilter=b.dataset.status;$('taskFilters').querySelectorAll('button').forEach(x=>x.classList.toggle('active',x===b));renderJobs()});
let subDetail=null, subFileLocation='all';

function episodeText(file){
  if(!file.episode) return '正片';
  return `第 ${String(file.episode).padStart(2,'0')} 集`;
}

function renderSubs(){
  const subs=appState.subscriptions||[],jobs=appState.jobs||[];
  $('subs').classList.toggle('single',subs.length===1);
  $('subs').innerHTML=subs.length?subs.map(s=>{
    const cover=s.cover?`<img class="sub-cover" src="${esc(s.cover)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.classList.add('broken')">`:'<span class="sub-cover placeholder">影</span>';
    const total=Number(s.episode_total||0),owned=Number(s.episode_owned||0),isMovie=!!s.is_movie;
    const progress=isMovie?(s.episode_full?100:0):(total?Math.min(100,Math.round(owned*100/total)):0);
    const activeJob=jobs.find(j=>Number(j.subscription_id)===Number(s.id)&&['queued','transferring','downloading','cleaning'].includes(j.status));
    const neverChecked=!s.last_run_at&&!owned;
    let statusRaw=s.status_label||'正在准备搜索';
    let pillClass=s.episode_full?'full':'';
    if(activeJob){
      statusRaw=jobStatusText(activeJob);
      pillClass=activeJob.transfer_done?'full':'searching';
    }else if(neverChecked){
      statusRaw='正在搜索片源…';
      pillClass='searching';
    }
    const countsHtml=isMovie
      ?`<strong>${owned?'已入库':(neverChecked?'搜索中':'待更新')}</strong><span> · 电影正片</span>`
      :`<strong>${owned}</strong>${total?`<span>/ ${total} 集</span>`:'<span> 集已入库</span>'}${total&&owned<total&&!neverChecked?`<span class="sub-gap">还差 ${total-owned} 集</span>`:''}`;
    const unit=isMovie?'个':'集';
    const lastLine=activeJob
      ?`当前任务：${activeJob.message||jobStatusText(activeJob)}`
      :(neverChecked?'正在进行首次片源搜索，转存通常几十秒完成…':`上次检查：${timeText(s.last_run_at)||'刚刚'}${s.last_note?` · ${s.last_note}`:''}`);
    return `<article class="sub-card ${s.episode_full?'is-full':''}" data-sub-open="${s.id}">
      ${cover}
      <div class="sub-main">
        <div class="sub-heading"><h3>${esc(s.title)}</h3><span class="status-pill ${pillClass}">${esc(statusRaw)}</span></div>
        <div class="sub-progress"><i style="width:${progress}%"></i></div>
        <div class="sub-counts">${countsHtml}</div>
        <div class="sub-storage"><span class="storage-chip cloud">网盘端 ${Number(s.cloud_count||0)} ${unit}</span><span class="storage-chip local">本地 ${Number(s.local_count||0)} ${unit}</span></div>
        <p class="muted sub-last">${esc(lastLine)}</p>
      </div>
      <div class="sub-actions"><button class="soft" type="button" data-sub-open="${s.id}">查看文件</button><button class="text-btn" type="button" data-sub-search="${esc(s.title)}">找片</button><button class="text-btn danger" type="button" data-remove-sub="${s.id}">移除</button></div>
    </article>`}).join(''):'<div class="empty"><b>还没有追剧</b><p>在「搜剧」的豆瓣影片右侧点「＋ 追剧」，后台会按你的设置持续查找。</p></div>';
  $('subs').querySelectorAll('[data-sub-open]').forEach(el=>el.onclick=e=>{e.stopPropagation();openSub(Number(el.dataset.subOpen))});
  $('subs').querySelectorAll('[data-remove-sub]').forEach(b=>b.onclick=async e=>{e.stopPropagation();try{await api('/api/subscriptions',{method:'POST',body:{action:'remove',id:b.dataset.removeSub}});await loadState();toast('已移除追剧，网盘文件未删除')}catch(err){toast(err.message,true)}});
  $('subs').querySelectorAll('[data-sub-search]').forEach(b=>b.onclick=e=>{e.stopPropagation();switchTab('search');$('q').value=b.dataset.subSearch;$('searchForm').requestSubmit()});
}

async function openSub(id){
  subDetail=null;subFileLocation='all';
  document.querySelectorAll('#subDialog [data-file-location]').forEach(x=>x.classList.toggle('active',x.dataset.fileLocation==='all'));
  $('subDialogTitle').textContent='追剧详情';$('subDialogMeta').textContent='正在读取网盘和本地文件…';
  $('subSummary').innerHTML='';$('subFiles').innerHTML='<div class="empty"><b>正在整理文件</b><p>NAS 正在扫描网盘端和本地目录。</p></div>';
  if(!$('subDialog').open)$('subDialog').showModal();
  try{
    const data=await api(`/api/subscription?id=${id}`);
    subDetail=data;renderSubDetail();
  }catch(err){$('subFiles').innerHTML=`<div class="empty"><b>读取失败</b><p>${esc(err.message)}</p></div>`}
}

function renderSubDetail(){
  if(!subDetail)return;
  const s=subDetail.subscription||{},files=subDetail.files||[];
  const total=Number(s.episode_total||0),owned=Number(s.episode_owned||0),isMovie=!!s.is_movie;
  $('subDialogTitle').textContent=s.title||'追剧详情';
  $('subDialogMeta').textContent=[s.status_label||'',s.meta||''].filter(Boolean).join(' · ');
  $('subSummary').innerHTML=isMovie
    ?`<div><strong>${owned?'已入库':'待入库'}</strong><span> · 电影正片</span></div><p>网盘端 ${Number(s.cloud_count||0)} 个 · 本地 ${Number(s.local_count||0)} 个<br>电影正片入库后不会重复转存或下载。</p>`
    :`<div><strong>${owned}</strong><span>${total?` / ${total} 集`:' 集已入库'}</span></div><p>网盘端 ${Number(s.cloud_count||0)} 集 · 本地 ${Number(s.local_count||0)} 集<br>同一集只保留一份；下次有新集才再转存，不会重复已收的集。</p>`;
  $('cloudFileCount').textContent=files.filter(x=>x.location==='cloud').length;
  $('localFileCount').textContent=files.filter(x=>x.location==='local').length;
  $('cleanSubBtn').classList.toggle('hidden',Number(subDetail.summary?.duplicates||0)===0);
  const shown=files.filter(x=>subFileLocation==='all'||x.location===subFileLocation);
  $('subFiles').innerHTML=shown.length?shown.map(f=>{
    const ep=episodeText(f),loc=f.location==='cloud'?'网盘端':'本地';
    const action=f.location==='cloud'?(f.drive==='guangya'?'<small class="muted">光鸭需客户端下载</small>':`<button class="text-btn" type="button" data-file-download="${esc(f.path)}" data-file-drive="${esc(f.drive)}">下载</button>`):'';
    return `<div class="sub-file-row"><div class="sub-file-ep">${esc(ep)}</div><div class="sub-file-main"><b>${esc(f.name)}</b><span>${esc(f.path)}</span></div><div class="sub-file-side"><span class="storage-chip ${f.location}">${loc}</span><small>${bytes(f.size_bytes)}</small>${action}</div></div>`
  }).join(''):'<div class="empty"><b>这个位置还没有文件</b><p>有新集转存或下载后，会在这里按集列出。</p></div>';
  $('subFiles').querySelectorAll('[data-file-download]').forEach(b=>b.onclick=async()=>{
    const s=(subDetail&&subDetail.subscription)||{};
    b.disabled=true;b.textContent='已提交';
    try{
      await api('/api/files/download',{method:'POST',body:{drive:b.dataset.fileDrive,path:b.dataset.fileDownload,title:s.title||'',mode:'file',subscription_id:s.id}});
      toast('已开始下载这一集，进度在「下载与转存」');refreshJobs();
    }catch(e){toast(e.message,true);b.disabled=false;b.textContent='下载'}
  });
}

$('subDialog').addEventListener('click',e=>{if(e.target===$('subDialog'))$('subDialog').close()});
document.querySelectorAll('#subDialog [data-file-location]').forEach(b=>b.onclick=()=>{
  subFileLocation=b.dataset.fileLocation;
  document.querySelectorAll('#subDialog [data-file-location]').forEach(x=>x.classList.toggle('active',x===b));
  renderSubDetail();
});
$('cleanSubBtn').onclick=async()=>{
  if(!subDetail)return;
  const id=subDetail.subscription.id;
  if(!confirm('会保留每集体积最大/清晰度最高的一份，删除网盘端重复文件和空目录，确定继续？'))return;
  $('cleanSubBtn').disabled=true;$('cleanSubBtn').textContent='清洗中…';
  try{const data=await api('/api/subscription/clean',{method:'POST',body:{id,confirm:true}});toast(`清理完成：删除 ${data.result.removed.removed||0} 个重复文件`);await openSub(Number(id));await loadState()}
  catch(err){toast(err.message,true)}
  finally{$('cleanSubBtn').disabled=false;$('cleanSubBtn').textContent='清洗重复集'}
};
$('settingsForm').onsubmit=async e=>{
  e.preventDefault();$('saveSettingsBtn').disabled=true;
  const body={qualities:[...document.querySelectorAll('[name=quality]:checked')].map(x=>x.value),target_drive:$('settingTarget').value,save_root:$('settingSaveRoot').value,download_root:$('settingDownloadRoot').value,download_threads:$('settingThreads').value,subscription_save_mode:(document.querySelector('[name=submode]:checked')||{}).value||'cloud',cleanup_after_download:$('settingCleanup').checked,interval_minutes:$('settingInterval').value,verify_sample:$('settingVerify').value,quiet_hours_enabled:$('settingQuiet').checked,quiet_hours_start:$('settingQuietStart').value,quiet_hours_end:$('settingQuietEnd').value,random_minute_enabled:$('settingRandomMinute').checked,random_minute:$('settingMinute').value===''?'auto':$('settingMinute').value,quark_human_sim:$('settingQuarkHuman')?$('settingQuarkHuman').checked:true,quark_dwell_min:$('settingQuarkDwellMin')?$('settingQuarkDwellMin').value:30,quark_dwell_max:$('settingQuarkDwellMax')?$('settingQuarkDwellMax').value:60,auto_clean_partials:$('settingAutoClean').checked,partial_min_age_hours:$('settingPartialAge').value,ai_base_url:$('settingAiBase').value,ai_model:$('settingAiModel').value,ai_clean_enabled:$('settingAiEnabled').checked,ai_api_key:$('settingAiKey').value};
  try{await api('/api/settings',{method:'POST',body});settingsDirty=false;$('settingsSaved').textContent='设置已保存';setTimeout(()=>$('settingsSaved').textContent='',3000);await loadState();toast('设置已保存')}catch(err){
    toast(err.message,true);
    if(/下载目录|授权命令|应用可访问/.test(err.message||'')){
      try{storageInfo=await api('/api/storage');renderStorage()}catch(e){}
      $('settingDownloadRoot').scrollIntoView({behavior:'smooth',block:'center'});
    }
  }finally{$('saveSettingsBtn').disabled=false}
};
$('browseDownloadBtn').onclick=()=>openFs($('settingDownloadRoot'));
$('settingDownloadRoot').addEventListener('input',()=>{if(storageInfo){$('storageCommand').textContent=storageCommand($('settingDownloadRoot').value)}else if($('storageCommand')){$('storageCommand').textContent=storageCommand($('settingDownloadRoot').value)}});
$('detectStorageBtn').onclick=detectStorage;
$('genMcpBtn').onclick=generateMcp;
$('copyMcpPrompt').onclick=()=>copyText($('mcpPrompt').value,'提示词已复制');
$('copyMcpConfig').onclick=()=>copyText($('mcpConfig').value,'MCP 配置已复制');
$('copyStorageCmd').onclick=async()=>{
  const cmd=$('storageCommand').textContent||'';
  try{await navigator.clipboard.writeText(cmd);toast('授权命令已复制')}
  catch(e){toast('复制失败，请手动选中命令',true)}
};
function renderCleanup(scan){
  if(!scan){$('cleanupResult').textContent='还没有扫描。';return}
  const bits=[`<b>${scan.partial_count}</b> 个残留分片（${bytes(scan.partial_bytes)}）`,`<b>${scan.duplicate_groups}</b> 组重复集（可释放 ${bytes(scan.reclaim_bytes)}）`];
  let html=`${bits.join(' · ')}<br><span>${esc(scan.root)}</span>`;
  if(scan.duplicates?.length){
    html+='<div style="margin-top:8px">'+scan.duplicates.slice(0,5).map(g=>`<div>${esc(g.show)} · S${g.season}E${g.episode}：保留 ${esc(g.keep)}（${bytes(g.keep_size)}），可删 ${g.remove.length} 份更小的</div>`).join('')+'</div>';
    if(scan.duplicates.length>5)html+=`<div>还有 ${scan.duplicates.length-5} 组未展开</div>`;
  }
  if(!scan.partial_count&&!scan.duplicate_groups)html+='<div style="margin-top:8px">目录很干净，没有需要清理的文件。</div>';
  $('cleanupResult').innerHTML=html;
}
async function scanCleanup(){
  const b=$('scanCleanupBtn');b.disabled=true;b.textContent='扫描中…';
  try{const data=await api('/api/cleanup/scan',{method:'POST',body:{}});renderCleanup(data.scan);toast('扫描完成')}
  catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='扫描下载目录'}
}
$('scanCleanupBtn').onclick=scanCleanup;
async function runCleanup(mode){
  const label=mode==='partials'?'残留分片':'同剧同集的较小重复文件';
  if(!confirm(`确定删除${label}？删除后不可恢复；正在写入/大小刚变化的文件会自动跳过。`))return;
  try{const data=await api('/api/cleanup/clean',{method:'POST',body:{mode,confirm:true}});
    toast(`已删除 ${data.result.removed} 个文件，释放 ${bytes(data.result.removed_bytes)}`);await scanCleanup()}
  catch(e){toast(e.message,true)}
}
$('cleanPartialsBtn').onclick=()=>runCleanup('partials');
$('dedupeCleanupBtn').onclick=()=>runCleanup('duplicates');
function sizeText(n){return bytes(n)||'0 B'}
function orphanText(o){return `孤儿文件 ${o.files} 条、孤儿片源 ${o.resources} 条、失效分享 ${o.shares} 条、指向已删追剧的任务 ${o.job_links} 条`}
async function cleanTasks(){
  const days=Math.max(0,parseInt($('cleanTasksDays').value||'0',10)||0);
  const tip=days>0?`只保留最近 ${days} 天，更早的已结束任务记录会被删除？`:'删除全部已结束（完成/失败）的任务记录？正在运行的任务不受影响。';
  if(!confirm(tip))return;
  const b=$('cleanTasksBtn');b.disabled=true;b.textContent='清理中…';
  try{const data=await api('/api/cleanup/tasks',{method:'POST',body:{keep_days:days,confirm:true}});
    $('cleanTasksResult').textContent=`已删除 ${data.result.deleted} 条已结束任务记录。`;
    toast('任务记录已清理');loadState();
  }catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='清理已结束任务'}
}
$('cleanTasksBtn').onclick=cleanTasks;
async function scanResidue(){
  const b=$('scanResidueBtn');b.disabled=true;b.textContent='检查中…';
  try{const data=await api('/api/cleanup/residue/scan',{method:'POST',body:{}}),s=data.scan;
    let html=`<div>${orphanText(s.orphans)}</div>`;
    html+=`<div style="margin-top:6px">已结束任务 ${s.finished_jobs} 条；24 小时没动的临时下载目录 ${s.temp_dir_count} 个（${sizeText(s.temp_dir_bytes)}）；数据库 ${sizeText(s.db_bytes+s.wal_bytes)}</div>`;
    if(s.temp_dirs?.length){
      html+=`<div style="margin-top:8px">`+s.temp_dirs.slice(0,5).map(t=>`<div>${esc(t.path.split(/[\\/]/).pop())}（${sizeText(t.bytes)}）</div>`).join('')+`</div>`;
      if(s.temp_dirs.length>5)html+=`<div>还有 ${s.temp_dirs.length-5} 个未展开</div>`;
    }
    const total=s.orphans.files+s.orphans.resources+s.orphans.shares+s.orphans.job_links+s.temp_dir_count;
    if(!total)html+='<div style="margin-top:8px">很干净，没有需要清理的残留。</div>';
    $('residueResult').innerHTML=html;toast('检查完成');
  }catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='检查残留'}
}
$('scanResidueBtn').onclick=scanResidue;
async function cleanResidue(){
  if(!confirm('删除孤儿记录（追剧已删的片源/分享/文件）、清理 24 小时没动的临时下载目录，并压缩数据库？'))return;
  const b=$('cleanResidueBtn');b.disabled=true;b.textContent='清理中…';
  try{const data=await api('/api/cleanup/residue',{method:'POST',body:{confirm:true}}),r=data.result;
    $('residueResult').innerHTML=`已删孤儿文件 ${r.files} 条、孤儿片源 ${r.resources} 条、失效分享 ${r.shares} 条，断开失效任务关联 ${r.job_links} 条；清理临时目录 ${r.temp_dirs} 个（${sizeText(r.temp_bytes)}），数据库回收 ${sizeText(r.freed_bytes)}。`;
    toast('残留已清理');
  }catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='一键清残留'}
}
$('cleanResidueBtn').onclick=cleanResidue;
$('resetRecordsBtn').onclick=()=>{
  $('resetPhrase').value='';
  if($('resetClearCloud'))$('resetClearCloud').checked=false;
  if($('resetCloudRoot'))$('resetCloudRoot').textContent=appState.config?.save_root||'/快影自动追剧';
  $('resetDialog').showModal();
  setTimeout(()=>$('resetPhrase').focus(),50);
};
$('resetConfirmBtn').onclick=async()=>{
  const b=$('resetConfirmBtn');b.disabled=true;b.textContent='清空中…';
  try{
    const clearCloud=!!($('resetClearCloud')&&$('resetClearCloud').checked);
    const data=await api('/api/cleanup/reset',{method:'POST',body:{phrase:$('resetPhrase').value,confirm:true,clear_cloud:clearCloud}}),r=data.result;
    $('resetDialog').close();
    const notes=(r.cloud_notes&&r.cloud_notes.length)?`（提示：${r.cloud_notes.join('；')}）`:'';
    const cloudMsg=clearCloud?`并清空快影网盘目录内容 ${r.cloud_deleted||0} 项`:'（网盘文件未改动）';
    $('residueResult').textContent=`已清空：追剧 ${r.subscriptions}、片源 ${r.resources}、文件 ${r.files}、任务 ${r.jobs}、活动 ${r.activity} 条本机记录，清理未完成分片 ${r.partials_removed||0} 个，${cloudMsg}；网盘授权与设置保留。${notes}`;
    toast(clearCloud?`已清空记录与快影网盘目录（云端清理 ${r.cloud_deleted||0} 项）`:'已清空本机记录（网盘文件保留）');loadState();
  }catch(e){toast(e.message,true)}finally{b.disabled=false;b.textContent='确认清空'}
};
if($('checkUpdateBtn'))$('checkUpdateBtn').onclick=async()=>{
  const b=$('checkUpdateBtn');b.disabled=true;const old=b.textContent;b.textContent='检查中…';
  try{
    const u=await api('/api/update/check',{method:'POST',body:{}});
    $('updateDialogTitle').textContent=u.has_update?`发现新版本 v${u.latest_version}`:`当前已是最新版本 v${u.current_version}`;
    const rows=[
      ['当前版本','v'+u.current_version],
      ['GitHub 最新','v'+u.latest_version+(u.has_update?'（可升级）':'（已最新）')],
      u.changelog?['更新内容',u.changelog]:null,
      ['升级方式',u.upgrade_hint||'前往 GitHub Releases 获取最新安装包'],
    ].filter(Boolean);
    $('updateDialogBody').innerHTML=rows.map(([k,v])=>`<div class="job-detail-row"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
    if(u.release_url&&$('updateReleaseLink'))$('updateReleaseLink').href=u.release_url;
    $('updateDialog').showModal();
  }catch(e){toast(e.message,true)}
  finally{b.disabled=false;b.textContent=old}
};
$('testAiBtn').onclick=async()=>{
  const b=$('testAiBtn'),msg=$('aiTestMsg');b.disabled=true;msg.textContent='正在测试已保存的配置…';
  try{const data=await api('/api/ai/test',{method:'POST',body:{}});msg.textContent=`连接正常：${data.reply||'可用'}（${data.model||'AI'}，${data.elapsed_ms||0} ms）`}
  catch(e){msg.textContent=e.message}finally{b.disabled=false}
};
function openAuth(pan){
  authWasEmpty=!Object.keys(PAN).some(authorized);
  authPan=pan;authMethod='qr';$('authTitle').textContent=PAN[pan].name+'网盘授权';
  const methods=pan==='guangya'?[['qr','官方扫码']]:[['qr','扫码'],['cookie','Cookie']];
  $('authMethods').innerHTML=methods.map(([m,n])=>`<button type="button" data-method="${m}">${n}</button>`).join('');$('authMethods').querySelectorAll('button').forEach(b=>b.onclick=()=>selectAuthMethod(b.dataset.method));
  $('authDialog').showModal();selectAuthMethod(methods[0][0]);
}
function selectAuthMethod(method){authMethod=method;$('authMethods').querySelectorAll('button').forEach(b=>b.classList.toggle('active',b.dataset.method===method));$('qrArea').classList.toggle('hidden',method!=='qr');$('cookieArea').classList.toggle('hidden',method!=='cookie');clearTimeout(qrTimer);if(method==='qr')startQr()}
async function startQr(){
  clearTimeout(qrTimer);$('qrMessage').textContent='正在获取二维码…';$('qrImage').removeAttribute('src');
  try{
    if(authPan==='guangya'){
      const check=await api('/api/auth/preflight?pan=guangya');
      if(!check.ok){$('qrMessage').textContent=check.message||'光鸭需要 Node.js 20+，请先安装后重试';return}
    }
    const data=await api('/api/auth/qr/start',{method:'POST',body:{pan:authPan}});if(authMethod!=='qr')return;pollQr(data.session_id)
  }catch(e){$('qrMessage').textContent=e.message}
}
async function pollQr(sessionId){
  if(authMethod!=='qr'||!sessionId)return;
  try{const data=await api('/api/auth/qr/check',{method:'POST',body:{session_id:sessionId}});if(data.qr)$('qrImage').src=data.qr;$('qrMessage').textContent=data.message||'等待扫码…';if(data.ok){$('authDialog').close();await loadState();afterAuthSuccess();toast(PAN[authPan].name+'网盘授权成功');return}if(data.state==='error')return}catch(e){$('qrMessage').textContent=e.message}
  if($('authDialog').open&&authMethod==='qr')qrTimer=setTimeout(()=>pollQr(sessionId),1500);
}
$('refreshQr').onclick=startQr;
$('saveCookie').onclick=async()=>{try{await api('/api/auth/cookie',{method:'POST',body:{pan:authPan,cookie:$('cookieInput').value}});$('cookieInput').value='';$('authDialog').close();await loadState();afterAuthSuccess();toast('Cookie 已保存')}catch(e){toast(e.message,true)}};
document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>{const d=$(b.dataset.close);d.close();if(d.id==='authDialog')clearTimeout(qrTimer)});
async function openFs(target){fsTarget=target;$('fsDialog').showModal();await loadFs(target.value||'')}
async function loadFs(path){try{const data=await api('/api/fs'+(path?'?path='+encodeURIComponent(path):''));fsPath=data.path;$('fsCurrent').textContent=fsPath;$('fsUp').disabled=!data.parent;$('fsUp').dataset.parent=data.parent||'';$('fsDirs').innerHTML=data.directories.length?data.directories.map(d=>`<button type="button" class="fs-entry" data-path="${esc(d.path)}"><span>▰</span>${esc(d.name)}</button>`).join(''):'<div class="empty">当前目录没有子文件夹</div>';$('fsDirs').querySelectorAll('[data-path]').forEach(b=>b.onclick=()=>loadFs(b.dataset.path))}catch(e){toast(e.message,true);if(path)loadFs('')}}
$('fsUp').onclick=()=>loadFs($('fsUp').dataset.parent);$('fsSelect').onclick=()=>{if(fsTarget){fsTarget.value=fsPath;fsTarget.dispatchEvent(new Event('change',{bubbles:true}))}$('fsDialog').close()};$('fsMkdir').onclick=async()=>{const name=$('fsNewName').value.trim();if(!name)return;try{await api('/api/fs/mkdir',{method:'POST',body:{parent:fsPath,name}});$('fsNewName').value='';await loadFs(fsPath)}catch(e){toast(e.message,true)}};
setInterval(()=>{
  if(!(KEY||GATEWAY))return;
  if(activeTab==='tasks'||(appState.jobs||[]).some(x=>['queued','transferring','downloading','cleaning'].includes(x.status)))refreshJobs();
  if(activeTab==='tasks'&&!document.querySelector('dialog[open]')&&(appState.patrol_running||(appState.subscriptions||[]).some(s=>!s.last_run_at)))loadState().catch(()=>{});
},2500);
setInterval(()=>{if((KEY||GATEWAY)&&!document.querySelector('dialog[open]'))loadState().catch(()=>{})},20000);
activeTab=location.hash.slice(1);if(!['search','tasks','settings'].includes(activeTab))activeTab='tasks';switchTab(activeTab);
if(KEY||GATEWAY)loadState().catch(e=>{$('loginError').textContent=e.message});else $('login').classList.remove('hidden');



