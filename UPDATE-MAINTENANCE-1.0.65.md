# 快影自动追剧 1.0.65 更新与维护说明

版本：`1.0.65`
更新日期：`2026-12-20`
代码根目录：`E:\opencode\kuaiying-1.0.65`
飞牛安装包产物：`E:\opencode\kuaiying-1.0.65\dist\KuaiyingAuto.fpk`

---

## 一、1.0.65 核心更新概览

### 1. 飞牛 fnOS 应用商店审核整改（文件接口与目录权限收紧）
针对 `1.0.64` 审核反馈「目录检测包含宿主机 `/tmp`、需仅允许应用自有目录与用户明确授权目录并对全入口统一校验」完成全链路加固：
- **移除系统临时目录与非授权宿主路径**：
  - `nas/core.py` 的 `allowed_download_bases()` 彻底移除 `/tmp`、`tempfile.gettempdir()`、`Path.home()` 与 `Path.cwd()`；
  - 白名单严格限定为：**应用自有目录**（`HOME_DIR`、`DATA_DIR`、`TRIM_PKGVAR`、`TRIM_DATA_SHARE_PATHS`）及**用户明确授权目录**（`TRIM_DATA_ACCESSIBLE_PATHS`、用户显式登记目录 `data/allowed-download-bases.txt`）；
  - 新增 `_is_forbidden_download_base()` 硬拦截 `/`、`/tmp`、`/var/tmp`、`/private/tmp`、`/dev/shm`、`/etc`、`/proc`、`/sys`、`/dev`、`/run`、`/usr`、`/root` 等系统与临时目录；
  - 飞牛生命周期脚本（`fnos/package/cmd/main`、`install_callback`、`upgrade_callback`）的临时目录默认指向应用自有 `${TRIM_PKGVAR}/tmp`，不再触碰宿主机 `/tmp`。
- **防范四类常见文件接口绕过**：
  - **`../` 路径穿越与编码绕过**：`_check_user_path_syntax()` 统一拒绝空字节 `\x00`、二次编码序列（`%2e`、`%2f`、`%5c`、`%00`）、`~` 用户目录展开及任何 `..` 路径段；
  - **目录前缀伪装**：统一使用 `Path.is_relative_to(base)` 按完整路径段边界校验（如授权 `/vol1/share` 时严格拒绝 `/vol1/share-other`）；
  - **存储卷合法性校验**：飞牛环境下通过 `_is_valid_fnos_volume_subpath()` 严格校验 `^/vol[1-9]\d*/.+` 且核验对应 `/vol<N>` 挂载目录真实存在且非软链，拒绝 `/volume-fake/...` 与裸卷根 `/vol1`；
  - **符号链接与并发替换防护**：`_has_symlink_along()` 与 `localfiles.safe_path()` 逐级核验，拒绝任何符号链接（symlink）或目录联接（junction），并在创建目录、写入下载文件前后执行双重核验。
- **全入口统一收口**：
  - `GET /api/storage`、`GET /api/fs`、`POST /api/fs/mkdir`、`POST /api/settings`、`POST /api/jobs`、`POST /api/files/download`、`POST /api/jobs/<id>/download`、`nas/jobs.py`、`nas/downloads.py` 全部统一接入 `assert_path_allowed()` 与 `resolve_download_root_dir()`。
  - `GET /api/fs` 在到达授权根目录顶层边界时，`parent` 返回空字符串，不再向上暴露未授权父目录。

### 2. 百度网盘与夸克网盘底层 Web 会话静默集成与脱敏
- **底层能力静默启用**：新增 `nas/drives/baidu_web.py` 并升级 `nas/baidu_auth.py`、`nas/baidu_share.py`，与夸克 `nas/drives/quark_web.py` 一样在后台默认全自动生效（公开元数据预检、子域凭据隔离与续期、标准页面会话流程、异步任务轮询、队列节流与错误退避）。
- **界面与配置完全隐藏**：前端页面（`nas/static/index.html`、`nas/static/app.js`）、公开状态接口（`/api/state` 的 `public_config`）、设置保存白名单（`/api/settings`）与 `config.example.json` 均不展示任何内部会话参数或技术开关，用户开箱即用、零感知负担；随包源码与文档注释均保持标准客户端工程表述。

---

## 二、目录结构说明

```text
E:\opencode\kuaiying-1.0.65\
├── dist\
│   └── KuaiyingAuto.fpk          # 构建完成的 1.0.65 飞牛双架构（x86 & ARM）安装包，可直接提审
├── fnos\
│   ├── build.ps1                 # 飞牛安装包一键测试与打包脚本
│   ├── STORE_SECURITY.md         # 应用商店安全审核整改说明（可供提审备注参考）
│   └── package\                  # 飞牛应用包元数据（manifest 1.0.65、cmd、config、ui、pansou）
├── nas\
│   ├── core.py                   # 核心业务、配置与本地路径安全边界（VERSION = 1.0.65）
│   ├── web.py                    # HTTP 路由与静态页面服务
│   ├── jobs.py                   # 转存、下载与延迟清理任务编排
│   ├── downloads.py              # 多网盘分片下载与本地清单校验
│   ├── qshare.py                 # 夸克分享转存入口
│   ├── baidu_share.py            # 百度分享转存入口与客户端封装
│   ├── baidu_auth.py             # 百度扫码登录与子域会话同步
│   ├── drives\
│   │   ├── quark_cli.py          # 夸克基础客户端与分片流下载
│   │   ├── quark_web.py          # 夸克 Web 会话客户端模块
│   │   └── baidu_web.py          # 百度 Web 会话客户端模块
│   ├── static\                   # 前端单页应用（index.html / app.js / style.css）
│   └── tests\                    # 全量自动化回归测试套件（含 test_v1065_fnos_audit.py）
├── Dockerfile / compose.yaml     # Docker 部署构建文件
└── UPDATE-MAINTENANCE-1.0.65.md  # 本更新与维护说明
```

---

## 三、日常开发、测试与打包维护流程

### 1. 运行全量自动化测试
每次修改代码后，在 `nas/` 目录下执行全量回归测试与前端语法检查（测试未通过禁止打包）：

```powershell
$env:PYTHONUTF8="1"
& "E:\opencode\kuaiying\nas\.venv\Scripts\python.exe" -X utf8 -m compileall -q -x "vendor" "E:\opencode\kuaiying-1.0.65\nas"
& "E:\opencode\kuaiying\nas\.venv\Scripts\python.exe" -X utf8 -m unittest discover -s "E:\opencode\kuaiying-1.0.65\nas\tests" -v
node --check "E:\opencode\kuaiying-1.0.65\nas\static\app.js"
```

单独快速验证飞牛路径安全审核与网盘会话回归测试：

```powershell
& "E:\opencode\kuaiying\nas\.venv\Scripts\python.exe" -X utf8 -m unittest tests.test_v1065_fnos_audit tests.test_v1064_baidu_web_sim tests.test_v1063_quark_web_sim tests.test_v1062_download_dir -v
```

### 2. 升级版本号规范（后续发新版本必改的 4 处）
后续迭代新版本（如 `1.0.66`）时，需同步修改以下 4 处版本号（`tests/test_v1042_fixes.py` 会自动强校验三端一致性）：
1. `nas/core.py`：`VERSION = "1.0.66"`
2. `nas/mcp_server.py`：`VERSION = "1.0.66"`
3. `nas/static/index.html`：底部 `v1.0.66` 与 `<script src="static/app.js?v=1.0.66">`
4. `fnos/package/manifest`：`version = 1.0.66` 与 `changelog = ...`

### 3. 构建飞牛 `.fpk` 安装包
确保 `.fnos\fnpack.exe` 与 `nas\.venv` 就位后，执行构建脚本生成 `dist\KuaiyingAuto.fpk`：

```powershell
powershell -ExecutionPolicy Bypass -File "E:\opencode\kuaiying-1.0.65\fnos\build.ps1"
```

### 4. 关键维护红线（修改代码时请务必保持）
1. **本地文件接口安全边界不可放宽**：
   - `core.allowed_download_bases()` 绝不可重新加入 `/tmp`、`tempfile.gettempdir()`、`Path.home()`、`Path.cwd()` 或通配 `/vol*`；
   - 新增任何接收本地路径的 API 或任务入口，必须统一调用 `core.assert_path_allowed()` 或 `core.resolve_download_root_dir()`，并使用 `Path.is_relative_to()` 与符号链接检查，不能使用字符串 `startswith()`。
2. **网盘会话细节保持后台静默**：
   - 不要在前端 UI、`public_config()` 或 `config.example.json` 暴露网盘内部会话开关与节奏参数；
   - Web 目录/分享请求头与二进制文件流下载头（`QuarkClient.DOWNLOAD_HEADERS`、`netdisk;P2SP`）保持职责隔离，切勿混用。
3. **内置服务端口安全**：
   - 内置 Pansou（`127.0.0.1:18899`）与 Web UI（`127.0.0.1:18765`）必须始终只绑定本机回环地址 `127.0.0.1`，对外统一经飞牛网关 Unix Socket 访问。
