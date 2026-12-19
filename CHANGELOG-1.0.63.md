# 快影自动追剧 · 1.0.63 版本修改说明与交接维护文档

更新时间：2026-12-19  
适用代码目录：`E:\opencode\kuaiying`（当前版本 `1.0.63`；干净基线 `1.0.62` 保留在 `E:\opencode\kuaiying-1.0.62`）  
配套长期架构手册：`nas/MAINTAIN.md`（日常模块职责、数据库与 API 契约见该文档，特别是 **§5.4**）

---

## 一、1.0.63 版本背景与核心技术决策

### 1. 为什么要做 1.0.63

`1.0.62` 在夸克网盘追剧与转存时容易触发风控，排查源码后定位到 4 个直接暴露脚本身份的根因：

1. **自爆 User-Agent**：`nas/core.py` 的 `http_json()` 强制写入 `User-Agent: kuaiying-nas/1.0`，而 `probe_quark_share()` 带着用户真实夸克登录 Cookie 调用该函数探盘；
2. **带账号高频并发探盘**：公开分享的 `token` 与 `detail` 未登录即可读取，但 `1.0.62` 在搜索验活和每小时巡检中挂着用户 Cookie 并发探测几十个陌生分享；
3. **协议指纹割裂 + 丢弃滚动 Cookie**：`core.py` 走 `drive.quark.cn`（`_size=200` 无 `ver=2`），`qshare.py` 顶着客户端 UA 走 `drive-pc.quark.cn`，且服务端 `Set-Cookie` 滚动刷新的 `__puus` 在子进程退出后丢弃；
4. **0 秒停留机械操作**：拿到 `stoken` 后毫秒级立即 `save`，无任何网页握手、环境自检或停留。

### 2. 为什么明确废弃 Docker 真实浏览器 Worker 方案

- 独立 Chrome Worker 镜像实测 **1.42 GB**（主安装包仅 20.9 MB），常驻内存 +500MB～1GB；
- 官方 Chrome 无 Linux ARM64 版，破坏飞牛包 `platform = all`；
- 飞牛应用账号 `kuaiyingauto (uid=999)` 无 Docker 权限；飞牛应用中心浏览器容器也不开放 CDP 9222 调试口；
- 网页模拟点击保存单次耗时 1 分钟且无法支持「差量选集转存」，页面改版即失效。

### 3. 最终方案：纯 Python「协议级真实网页会话模拟 + 无痕探盘隔离」

在本机真实 Windows Chrome 抓包并逆向 `cloud-drive-web 4.6.11`（`share.js` / `25.js`），并横向核对 `Cp0204/quark-auto-save`、`x1ao4/quark-auto-save-x`、`jiangrui1994/CloudSaver` 后确认：
- 霸下 `baxiaCommon 2.5.38` 仅对会员支付域和安全心跳域注入动态头，分享转存接口不校验动态 JS 滑块 Token；
- 夸克真正用于识别真人的机制是：`drive-h.quark.cn` 分享专属域（`ver=2, _size=50`） + 高熵 Client Hints（`/api/computerinfo`） + 灰度/安全设备 Cookie（`ctoken`/`web-grey-id`/`grey-id`/`__sdid`） + ACS 桌面环境签名报告（`dw-data-channel.quark.cn`，`wdr=false,hle=0`） + 行为埋点（`track.lc.quark.cn`：`pageview`、`function_savefolder`、`onlinetime(page_time)`）与自洽 `__dt` + 滚动 `__puus` 续期。
- 最终用现有 `httpx` + Python 标准库完整复现上述链路：**零新增第三方依赖，安装包仅 +35.3 KB**。

---

## 二、1.0.63 逐文件改动清单

| 文件路径 | 改动类型 | 具体内容说明 |
|---|---|---|
| `nas/drives/quark_web.py` | **新增/二次加固** | 夸克 Web 4.6.11 协议级真实浏览器模拟引擎：<br>• 域名矩阵（`drive-h`/`drive-pc`/`drive-member-h`/`api-album`/`dw-data-channel`/`track.lc`）；<br>• 完整首屏伴随请求（`computerinfo`、`config`、`client_version`、`desktop_buwang_config`、`ab`、`account/info`、`account/usercode`、`devices/ever_login`、`file/category`、`api-album` 预热、`dd_config(bx-v)`、`sharepage/dir`、目录选择器 `file/sort`）；<br>• 固化设备画像 `data/auth/quark-web-state.json`（含 `profile` 全部 34 段 ACS 字段：`uss`/`dpr`/`ua`/`wglr`/`wglmvs`/`wglext`/`cfp`/`afp`/`mfp`/`estr`/`fts`/`dtf`/`owih`/`tse`/`umidtoken` 等）；首次运行按本机随机 `b_user_id` 生成逐机唯一画像（屏幕/GPU 池 + HMAC-SHA256 派生 64 位哈希 + 唯一 `umidtoken`），同一 NAS 永久稳定、不同 NAS 互不相同，不再所有用户共用同一套默认模板；Windows 真机采集导入时原样保留；<br>• ACS 签名（SHA256+MD5）并按浏览器真实 `encodeURIComponent` 规则编码（保留 `!'()*` 不转义）；<br>• 真实 `track.lc` 曝光/点击/停留毫秒数（移除真机不存在的 `__dt/__t`，整包 save payload 对齐真机 Chrome 158；`api-album` 预热改为 POST JSON；`token` 后补 `share/mypage/detail`+`update_list`）；<br>• 默认 **30–60 秒**真人浏览节奏（可配置）；<br>• 滚动 Cookie 安全回写（`__puus`/`__sdid`/`ctoken` 等）；<br>• 多剧连续转存 20–40 秒错峰节流、`41029/41030/41031/45058/429` 风控熔断保护 |
| `nas/drives/quark_cli.py` | 修改 | 1) 日常目录/分享/账号请求改为真实桌面 Chrome 头（仅 `get_download_url` 与分片下载流保留 `quark-cloud-drive/3.14.2` 客户端 UA 以绕过 23018 大小限制）；<br>2) `_request()` 自动捕获 `Set-Cookie` 并持久化滚动 `__puus`/`__sdid`/`ctoken`；<br>3) `QRLogin` 扫码成功后立即初始化 `/clouddrive/config` 补齐首轮 `__puus`；<br>4) `list_files()` 补齐 `fetch_all_file=1` 与 `fetch_risk_file_name=1`，防敏感片名脱敏为 `***` 导致集数漏认 |
| `nas/qshare.py` | 修改 | 真实运行时接入 `QuarkSharePageSession`：完整网页握手 → 30–60 秒浏览停留 → 目录选择停顿 → `drive-h` 保存（兼容整包与 `--filter-json` 差量选集）；任务轮询遵循 `metadata.tq_gap` + 随机抖动；命中风控码严禁降级为 10 个一批连刷 |
| `nas/core.py` | 修改 | 1) 版本号升 `1.0.63`；<br>2) `http_json()` 尊重传入 UA，不再强覆盖 `kuaiying-nas/1.0`；<br>3) `verify_link("quark", ...)` 与 `probe_quark_share(...)` 全面切至 `drive-h.quark.cn` **无痕访客会话（绝不携带用户登录 Cookie）**，并发降为 2–3 线程；<br>4) 新增配置 `quark_human_sim=True`、`quark_dwell_min=30`、`quark_dwell_max=60`；`save_to_drive` 超时上调 900s；<br>5) `humanize_drive_error()` 补齐 `41029/41030/41031/45058/429` 提示 |
| `nas/web.py` | 修改 | `/api/settings` 支持读取、校验、持久化 `quark_human_sim`、`quark_dwell_min`、`quark_dwell_max`；搜索验活并发由 8 降为 3 |
| `nas/static/index.html`、`app.js` | 修改 | 版本号 `1.0.63`；「设置 → 自动追剧」新增「夸克真实网页拟人保护」开关与浏览停留秒数输入框（默认 30–60） |
| `nas/mcp_server.py`、`fnos/package/manifest`、`nas/config.example.json` | 修改 | 版本号同步 `1.0.63`，补充更新日志与配置示例 |
| `nas/tests/test_v1063_quark_web_sim.py`、`test_v1042_fixes.py` | 新增/修改 | 1.0.63 风控治理不变量回归测试；版本断言同步 `1.0.63` |
| `nas/MAINTAIN.md` | 修改 | 新增 §5.4 夸克防风控架构契约（含 Windows 设备画像采集导入流程），同步运行数据与 413 项测试清单 |
| `tools/capture_windows_chrome_profile.py` | **新增（仅采集工具，不打入 fpk）** | 在 Windows 真机桌面 Chrome 打开分享页，截获 `dw-data-channel` ACS 报文并解析出真实 `cfp/afp/wglr/wglext/...` 设备画像，输出 `quark-web-state.windows.json`（不导出用户登录 Cookie） |
| `tools/merge_quark_device_profile.py` | **新增（仅维护工具，不打入 fpk）** | 将 Windows 采集的设备画像安全合并到 NAS 的 `data/auth/quark-web-state.json`，保留现网已登录 `web_cookies` |

---

## 三、从 Windows 真机走一套完整流程（设备指纹固化导入）

```powershell
# 1) Windows 本机（已装 Google Chrome 与 pip install playwright）执行采集：
python E:\opencode\kuaiying\tools\capture_windows_chrome_profile.py --out C:\temp\quark-web-state.windows.json --wait-seconds 12
```

```bash
# 2) 上传到 NAS 并合并（自动保留已有 web_cookies 与现网登录态）：
scp E:\opencode\kuaiying\tools\merge_quark_device_profile.py C:\temp\quark-web-state.windows.json root@<NAS_IP>:/tmp/
ssh root@<NAS_IP>
python3 /tmp/merge_quark_device_profile.py \
  /tmp/quark-web-state.windows.json \
  --target /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
chown kuaiyingauto:kuaiyingauto /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
chmod 600 /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
appcenter-cli stop KuaiyingAuto && appcenter-cli start KuaiyingAuto
```

> 实测：2026-12-19 在 Windows 本机 Chrome 158 运行采集脚本成功捕获 `cfp=2919ba94...fb60`、`afp=c40eda39...188f`、`uss=1920x1080`、`wglr=ANGLE (NVIDIA GeForce GTX 750)`，与真实浏览器上报一致。
>
> 多用户隔离说明：未导入真机采集画像时，每个 NAS 首次运行会根据本机随机 `b_user_id` 生成唯一且稳定的设备画像（分辨率/GPU 从真实常见设备池抽取，`cfp/afp/.../umidtoken` 用 HMAC-SHA256 逐机派生），不会出现所有用户共用同一套哈希的问题；同一安装后续永久固化不变。导入真机采集画像（`profile_source=windows-chrome-capture`）时则原样保留采集值。

### 与真实浏览器仍存在但不影响主交易的边界

- 已对齐：文档导航、全部首屏配置/账号/会员/设备/分类/预热请求、`sharepage/dir`、目录选择器 `file/sort`、`drive-h` token/detail/save、`drive-pc` file/sort/file/task、ACS 签名报告、`track.lc` 曝光/点击/停留埋点、滚动 Cookie。
- 仍未复现（属于浏览器 JS 运行时私有 SDK，不参与分享转存接口鉴权，强行伪造无效签名反而暴露异常）：
  1. 静态 JS/CSS/图片下载与执行（`fireyejs`、`baxiaCommon`、`sufei_data`、`cloud-drive-web` 等）；
  2. 霸下 `pc-unet.quark.cn/web/security` 动态 `bx-ua`/`bx-umidtoken`/`bx_et`；
  3. `px.wpk.quark.cn` JS SDK 签名上报；
  4. 未登录态 `uop.quark.cn` 登录框、阿里云验证码 SDK、`fourier.taobao.com`。

---

## 四、测试与飞牛虚拟机（`fnos-test-01`）验收记录（初版 1.0.63）

1. 全量单元测试：**413 项全部通过**（`OK (skipped=2)`）。
2. 安装包 `dist\KuaiyingAuto.fpk` 约 **20.91 MB**（较 1.0.62 `20.88 MB` 仅 +35 KB）。
3. 测试机清理：删除 1.42 GB 浏览器镜像等全部 Docker 缓存与 `/tmp/kworker`，回收 `1.523 GB`，`/vol1` 由 4.0G 降至 778M。
4. 测试机实机部署 `1.0.63`：状态 `running`，`/api/health` 正常；`/api/state` 返回 `version=1.0.63`、`quark_human_sim=true`、`dwell=[30,60]`、原授权正常。
5. 测试机实测 `kuaiyingauto` 真实请求：
   - 无痕 `verify_link` / `probe_quark_share` 成功，未带用户 Cookie；
   - 真实 `save_to_drive` 走完整会话 + 拟人停留，**60.6 秒一次保存成功**，云文件 `README.md`（12092 字节）核对一致后已删除临时目录（状态 200）；
   - `cookies.json` 自动补齐 `__puus`/`__sdid`/`b-user-id` 并写入 `refreshed_at`。

---

## 五、后续维护速查与红线

```powershell
# 跑 1.0.63 专项单测
Push-Location E:\opencode\kuaiying\nas
.\.venv\Scripts\python.exe -m unittest tests.test_v1063_quark_web_sim -v
Pop-Location

# 全量单测 + 打 fpk
powershell -ExecutionPolicy Bypass -File E:\opencode\kuaiying\fnos\build.ps1
```

**维护红线**：
1. `probe_quark_share` / `verify_link` 永远保持无痕访客请求，绝不带用户登录 Cookie。
2. 任何请求严禁再出现 `kuaiying-nas/1.0` 自爆 UA。
3. 网页/分享目录用桌面 Chrome UA，仅 `get_download_url` 与下载流保留客户端 `quark-cloud-drive/3.14.2` UA。
4. `list_files()` 保留 `fetch_all_file=1` 与 `fetch_risk_file_name=1`。
5. `save` 整包 payload 与真机 Chrome 一致（不带空 `fid_list`/`fid_token_list`/`exclude_fids`、不带 `__dt/__t`）；拟人停留靠真实 sleep + `track.lc` 的 `page_time` 上报，严禁毫秒级假停留。
6. 命中 `41029/41030/41031/45058/429` 立即熔断冷却，严禁降级连刷。
7. 不打入 1.4GB 浏览器容器；如未来网页前端版本大改再用 Windows 抓包核对更新 `quark_web.py` 常量。
