# 快影自动追剧 · NAS 端开发维护指南

面向后续接手的人或 AI。读完这一篇应能：定位模块、判断改动影响面、跑测试、部署到 NAS、避开已知坑。

只覆盖 `nas/`（NAS 上运行的完整自动追剧应用）。网页前端搜索站、云端索引、运营后台都不在本仓库。

---

## 0. 产品边界（改动前先确认没有越界）

这是"装在用户 NAS 上的一套个人工具"，不是运营平台。以下约束来自用户明确定位，后续修改必须保持：

- **只做完整应用。** 不接入旧前台、Supabase 索引、热度系统、运营配额，也不要以"顺便"为由加回来。
- **资源搜索只搜已授权网盘**：`quark`、`guangya`、`baidu` 中授权了哪个就搜哪个；未授权的不请求、不展示。豆瓣影片不受影响。
- **清晰度由用户选**：`2160p`、`1080p`、`720p`、`remux`，默认 2160p + 1080p。不要写死 1080p。
- **不做内容淘汰策略**：没有热度门槛、没有"冷剧自动退场"、不按剧集长度限制、不做短剧特判。
- **不假设账号权益一致**：每人的网盘容量、会员、限流都不同，代码里不要出现统一容量或统一配额判断。
- **不依赖外部容器/登录态**：授权只存本机 `data/`，不读 Octop 或其他项目的凭据。
- **日常功能必须在网页完成**：搜索、转存、下载、目录选择、授权、追剧、任务进度。命令行只用于部署和排障。
- **下载后清理是可选能力**，默认关闭；只在用户显式勾选且文件已核验时执行。

---

## 1. 运行形态

两个长期进程，共用一份 SQLite 和一个数据目录。

| 进程 | 启动命令 | 职责 |
| --- | --- | --- |
| 网页服务 | `kuaiying.py ui --host 0.0.0.0 --port 8765` | 静态页面 + JSON API；搜索、任务、设置、授权、目录浏览 |
| 自动追剧 | `kuaiying.py run --daemon` | 按 `interval_minutes` 循环执行 `core.run_once()`；网页添加追剧后另起线程立即跑一轮，`data/run.lock` 保证后台与即时触发不并发 |
| 一次性命令 | `kuaiying.py search/save/add/list/...` | 排障和脚本化，非日常入口 |

调用关系：

```text
浏览器 ──HTTP──> web.py ──> core.py（配置/SQLite/搜索/校验/转存）
                    │            └──> subprocess: qshare.py / gy_share.py / baidu_share.py ──> 网盘
                    └──> jobs.py ──> downloads.py ──> NAS 本地目录
                              └──> data/kuaiying.db（transfer_jobs）

kuaiying.py run --daemon ──> core.run_once ──> core.run_subscription ──> 同上
```

线程模型：`ThreadingHTTPServer`，每个请求一个线程；网页任务由 daemon 线程执行，SQLite `task_key` 唯一索引和 `JOB_SUBMIT_LOCK` 负责原子提交；任务执行有每任务 UUID、心跳和 OS 文件锁。服务重启后，持有锁的任务不会被误判；无人持有执行锁的中间任务标为 error/interrupted，可由网页重试。

---

## 2. 目录与模块职责

```text
nas/
├── kuaiying.py          # CLI 入口与子命令分发
├── web.py               # HTTP 服务、鉴权、API 路由、状态聚合
├── static/              # index.html + app.js + style.css，纯本地资源，无 CDN
├── jobs.py              # 网页一次性任务：转存 → 下载 → 清理、恢复
├── downloads.py         # 三网盘下载、任务级分片与文件清单校验
├── localfiles.py        # 本地归属标记、路径边界、远端/本地文件清单
├── filelock.py          # 线程/跨进程文件锁
├── core.py              # 配置、SQLite、豆瓣搜索、聚合搜索、校验、自动追剧
├── library.py           # 追剧入库文件：扫夸克目录/本地任务、按季集去重、详情与清理
├── ai.py                # 可选 AI 片源清洗（OpenAI 兼容接口；未配置不启用）
├── maintenance.py       # NAS 下载目录：残留分片清理、同剧同集保大弃小
├── auth.py              # 扫码会话、Cookie 登录、授权状态
├── account.py           # 已绑定网盘的昵称/头像，短时缓存，失败不影响授权
├── baidu_auth.py        # 百度扫码授权（passport）
├── qshare.py            # 夸克：转存公开分享（含真实网页协议拟真会话与差量选集）
├── gy_share.py          # 光鸭：调用 vendor 客户端完成转存与分享
├── baidu_share.py       # 百度：Cookie 直连转存与建分享，另含 Baidu 客户端
├── drives/quark_cli.py  # 夸克客户端（文件/目录/分片下载/二维码登录，自动同步滚动 Cookie）
├── drives/quark_web.py  # 夸克 Web 4.6.11 协议级真实浏览器模拟层（零依赖：域名矩阵/Client Hints/ACS签名/停留埋点/风控熔断）
├── vendor/guangyapan/   # 光鸭官方客户端运行包（第三方，勿改）
├── tests/               # 全量 unittest 回归（含报告整改与跨进程场景）
├── systemd/             # 两个 user service 样例
├── install.sh           # venv + 依赖；光鸭 Node 20 仅在 INSTALL_GUANGYA=1 时安装
├── nss_agent.py         # 旧定时任务兼容壳，只接受 --once
└── config.example.json  # 配置样例（真实 config.json 不入库）
```

关键约定：

- 所有路径以 `core.BASE_DIR`（`nas/` 目录）为基准，不依赖启动时的工作目录。
- `web.py` 只做协议和编排，业务规则放 `core.py` / `jobs.py`，方便单测和复用。
- 网盘差异集中在三个 `*share.py` 和 `downloads.py`，不要散落到 `web.py`。
- `nss_agent.py` 是历史入口，只接受 `--once` 并转调 `kuaiying.py run --once`；不要在这里加新逻辑。

网页有 3 个主页面（2026-12-07 起重构）：

| 页面 | 内容 |
| --- | --- |
| 我的追剧（首页） | 追剧进度（更新至 N 集 / 全 N 集 / 全集）、下载与转存任务（进度条 + 集数标签）、运行记录 |
| 搜剧 | 顶部搜索框；豆瓣影片列表（不可点，右侧「＋追剧」）；可用资源列表（整卡可点开原分享，右侧「转存 / 下载到 NAS」） |

设置是独立的「设置」页，采用左侧分类菜单：搜索与下载（清晰度、默认网盘、保存目录、下载后清理）、自动追剧、AI 清洗、本地清理、网盘授权；同一时间只显示一个分类面板，保存栏只在表单分类显示。搜索页点资源按钮不再弹目录/网盘选择，直接用设置里的默认值。改 UI 时保持我的追剧（首页）、搜剧、设置三个页面，不要再拆回五页。

---

## 3. 配置与数据模型

### 3.1 `config.json`

位置 `nas/config.json`，不入库。`core.save_config()` 只保留 `DEFAULT_CONFIG` 中声明过的键，**新增配置项必须先加进 `DEFAULT_CONFIG`，否则保存时会被丢弃**。

| 键 | 默认 | 含义与约束 |
| --- | --- | --- |
| `source_drives` | `["quark","guangya","baidu"]` | 仅作配置兼容；网页搜索会用 `auth.configured()` 的已授权列表覆盖它，不再由用户勾选 |
| `target_drive` | `quark` | 接收转存的网盘；非法值回退 `quark` |
| `qualities` | `["2160p","1080p"]` | 目标清晰度；非法值被过滤，全空回退 `1080p` |
| `search_services` | `[]` | 用户额外配置的聚合搜索服务，字符串或 `{url, headers, token, name}`；通常留空 |
| `internal_search_services` | `[]` | 应用自带 Pansou 的运行时地址，由生命周期脚本通过环境变量注入，不写入配置文件 |
| `save_root` | `/快影自动追剧` | 网盘保存根目录，必须 `/` 开头且不含 `..` 段 |
| `interval_minutes` | `60` | 自动追剧间隔，读取时下限 20 |
| `quiet_hours_enabled` | `true` | 夜间免打扰开关（默认 0–7 点不自动巡检，降低风控风险） |
| `quiet_hours_start` / `quiet_hours_end` | `0` / `7` | 免打扰起止整点（0–23，支持跨零点如 23–7） |
| `random_minute_enabled` / `random_minute` | `true` / `-1` | 固定巡检分钟错峰（`-1` 表示首次自动随机抽取 0–59 并写回配置） |
| `quark_human_sim` | `true` | **1.0.63** 夸克真实网页协议级拟人保护开关（默认开启，零外部依赖） |
| `quark_dwell_min` / `quark_dwell_max` | `30` / `60` | **1.0.63** 每次夸克转存前的拟人浏览停留窗口（秒，范围 5–180 / `min`–240，默认 30–60 秒） |
| `subscription_save_mode` | `"cloud"` | 自动追剧默认保存位置：`"cloud"`（仅网盘）或 `"local"`（转存后下载到 NAS） |
| `request_timeout` | `25` | 单次搜索请求超时，仅配置文件可改 |
| `verify_links` | `true` | 追剧落库时是否验活，仅配置文件可改 |
| `verify_sample` | `40` | 每轮复核条数，下限 1 |
| `download_root` | `downloads` | NAS 下载根；相对路径解析到 `nas/` 下 |
| `cleanup_after_download` | `false` | 新下载任务的默认勾选状态，不强制 |
| `auto_clean_partials` | `true` | 每天最多清一次下载目录里 24h 未变动的残留分片 |
| `partial_min_age_hours` | `24` | 分片多久没变动才删，下限 1 |
| `ai_base_url` | 空 | OpenAI 兼容接口根地址（如 `https://api.deepseek.com/v1`） |
| `ai_api_key` | 空 | AI Key；只在 `config.json` 保存，网页接口不回传明文 |
| `ai_model` | 空 | 模型名；启用 AI 清洗时必填 |
| `ai_clean_enabled` | `false` | 可选 AI 清洗开关；没填 Key 时保持关闭 |
| `ai_min_candidates` | `3` | 少于这个候选数不调 AI，省 token |
| `ai_timeout` | `30` | AI 请求超时，下限 10 |

`load_config()` 每次从磁盘读取并做归一化，进程内不缓存，所以网页保存后其他进程下一轮即生效。

### 3.2 SQLite：`data/kuaiying.db`

表在 `core.db_connect()` 中用 `CREATE TABLE IF NOT EXISTS` 建立，**没有迁移框架**。改表结构必须同时考虑旧库（见 §8.3）。

并发：`db_connect()` 固定 `timeout=30` + `PRAGMA busy_timeout=30000`，并切到 `journal_mode=WAL`（读不被写阻塞，写入排队而不是立刻报 `database is locked`）。建表、补列、历史回填只在缺表/缺列/`PRAGMA user_version < 2` 时执行一次，日常连库全是读，不再每次连接都抢写锁。

| 表 | 用途 | 关键字段 |
| --- | --- | --- |
| `subscriptions` | 追剧清单 | `title` 唯一、`qualities_json`、`target_drive`、`last_run_at`、`douban_id`/`cover`/`meta`（老库启动时自动 `ALTER TABLE` 补列） |
| `resources` | 追剧搜到的片源 | `subscription_id` + `signature` 唯一、`pan_type`、`share_url`、`passcode`、`quality`、`coverage_json`、`availability`(active/dead)、`last_checked_at`、`transferred_at`（已转存时间，用于去重） |
| `own_shares` | 历史自有分享记录，只读兼容；新版本不再写入、不再展示 | `resource_id` 唯一、`drive`、`share_url`、`passcode`、`folder` |
| `activity` | 运行记录 | 保留最近 300 条 |
| `transfer_jobs` | 网页一次性任务 | 见下 |

`transfer_jobs` 状态机：

```text
queued ──> transferring ──> (transfer 动作) ──> completed
                        └─> downloading ──> [cleaning] ──> completed
                                                    └──> completed + cleanup_status=failed
任一阶段异常 ──> error（error 字段保留原始原因）
```

- `status`：`queued`、`transferring`、`downloading`、`cleaning`、`completed`、`error`；error 且提示执行中断的任务可重试。
- `cleanup_status`：`not_requested`、`pending`、`done`、`failed`。
- `progress` 0–100；下载时封顶 99，完成才置 100。
- 转存和下载只落盘到目标网盘，不再生成分享；`own_url` 为历史字段，新任务不再写入。
- 自动追剧创建的任务写入 `subscription_id`；删除追剧时同步删除这些任务，正在运行的任务在下一个检查点退出。
- 活跃任务按持久化任务键原子查重，键包括剧名、分享规范 URL、动作、目标盘/位置、订阅和内容版本。成功历史保留审计，不会挡住后来新增的集数。
- `job_uuid` 不复用；执行器更新要求 UUID、worker 一致。下载根与段数随任务保存快照。`sync_pending` 表示本地文件已完成下载、入库扫描待重试。
- 中断恢复将失联任务标为 `error`，`POST /api/jobs/<id>/retry` 重新提交；不提供原任务跨重启续传。网页任务卡对失败/中断任务显示重试按钮。

### 3.3 运行数据

| 路径 | 内容 | 权限/说明 |
| --- | --- | --- |
| `data/auth/cookies.json` | 夸克、百度 Cookie（夸克含自动滚动刷新的 `__puus`/`__sdid`/`ctoken`） | 写入时 `chmod 600` |
| `data/auth/quark-web-state.json` | 夸克本机固定模拟浏览器指纹（`b-user-id`、Canvas/WebGL/Audio 哈希及灰度 Cookie） | 写入时 `chmod 600`，勿入库 |
| `data/auth/quark-transfer-pace.json` | 夸克最近一次成功转存时间戳（用于多剧连续转存时强制 20–40s 错峰） | 写入时 `chmod 600`，勿入库 |
| `data/auth/quark-cooldown.json` | 夸克命中 `41029/41030/41031/45058/429` 风控时的冷却熔断截止时间 | 写入时 `chmod 600`，恢复后自动清除 |
| `data/auth/guangya-state/` | 光鸭客户端访问令牌状态 | 由 vendor 客户端维护 |
| `data/auth/guangya-profile/` | 光鸭客户端 profile | 同上 |
| `data/ui-token.txt` | 网页访问密钥 | 文件权限 0600；文件存在且长度 ≥32 时复用；删除即轮换 |
| `data/workers/*.lock` | 任务执行租约 | 内核锁随进程退出释放；恢复扫描据此识别失联任务 |
| `downloads/` | 默认本地下载目录 | 网页可改，`.gitignore` 排除 |

飞牛网关 Socket 权限为 0660，并用 Linux SO_PEERCRED 检查连接 UID。默认允许 root 和应用运行用户；平台代理若使用其它 UID，需通过 `KUAIYING_GATEWAY_UIDS=123,456` 显式设置并配置该用户的 Socket 组访问权限。

---

## 4. 核心流程

### 4.1 网页搜索

`POST /api/search {title}` 先返回豆瓣；前端随后并发调快搜和完整资源搜索，完整搜索可在后台继续并通过 status 读取：

1. **豆瓣影片**：`core.douban_search()` 请求 `m.douban.com/rexxar/api/v2/search/subjects?q=&type=movie`，返回片名、海报、评分、地区/类型；不跟用户点击，前端只在右侧给「追剧」按钮。搜不到时用 `core.title_core()` 剥掉类型词（漫剧/短剧/国漫/4K…）再搜一轮。结果在进程内缓存 10 分钟，避免豆瓣限流；失败只提示，不影响资源搜索。
2. **资源聚合**：`core.aggregate_search()` 默认先聚合内置快搜，再依次请求应用自带的 Pansou（生命周期注入的 `internal_search_services`）和用户额外配置的 `search_services`；单服务异常不阻断后续。设置页不再探测或展示本机 Pansou 地址。关键词按 `core.title_variants()` 从严格到宽松排列（原串 → 剥掉漫剧/短剧/4K 等已知类型词 → 空格前的片名），拿到 5 条以上就只用原串，少于 5 条才退到更宽松的片名补搜。
3. `search_one()`：地址含 `{query}` 直接替换；否则补 `/api/search?kw=...&pan_types=quark,guangya,baidu`；可带自定义 `headers` 和 Bearer `token`。
4. `candidates_from_response()` 兼容 `data.merged_by_type` 与 `items/list/results`；按链接 host 识别网盘；过滤预告/花絮/样片/特辑/解说/原声带；要求片源标题包含 `title_core()` 得到的核心片名（「逆徒 漫剧」只认「逆徒」）；`clean_note()` 去掉标题里的分享链接和「【标题】：」前缀。
5. 结果按 `signature`（`pan + 链接最后一段`）去重；已找到结果但缺少用户所选清晰度时继续查下一个服务，齐全则提前停止。
6. **分批验活**：`web.verify_candidates()` 用 8 线程并发校验每页 20 条；确认失效的丢弃，超过验活等待时间的标 `unverified`，已经确认可用的直接展示；15 分钟内同一链接复用结果。
7. **分页**：一次搜索的全部候选（最多 300 条）存在进程内的 `web.SEARCH_POOLS`，首屏只验活并返回第一页 20 条，前端底部「加载更多」调 `/api/search/resources/more` 取下一页；整页全失效时后端自动往后翻，最多连翻 3 页。池子过一小时或重启后失效，前端提示重新搜索。
8. 候选池按来源盘、清晰度、搜索模式和服务配置分开，保存 1 小时；已完成后台搜索复用 10 分钟。重启即失效。只有自带服务未就绪且快搜关闭时才提示没有可用搜索源。
9. **兜底「放出全部结果」**：搜索为空时前端给一个按钮，走 `POST /api/search/resources/all` → `core.all_results()`：不按片名、清晰度过滤，也不验活，只按分享链接去重、按文件数/体积排序，最多 300 条候选、同样分页展示，逐条标「未验活」。未授权网盘的行不显示转存按钮。

实测「抓娃娃」：豆瓣 16 条、可用资源 63 条，首屏搜索约 6 秒（含逐条验活）。

### 4.2 网页任务：转存 / 下载 / 清理

`POST /api/jobs` 用搜索结果 id 取回候选，`jobs.start_job()` 校验后建记录并起线程。

网页按钮不弹目录/网盘选择：`drive` 缺省取 `target_drive`，`download_root` 缺省取 `download_root_path()`，`cleanup` 缺省取 `cleanup_after_download`。也就是说设置页就是默认行为，接口仍允许显式覆盖（测试与脚本用）。

远端目录命名（`jobs.run_job`）：

| 场景 | 保存根 | 目录名 |
| --- | --- | --- |
| 纯转存 | `save_root` | `{title} {quality}` |
| 下载且保留网盘 | `save_root/NAS下载` | `{title} · 下载 {job_id}` |
| 下载且清理 | `/快影自动追剧/临时下载` | `{title} · 临时下载 {job_id}` |

每个任务使用独立目录，避免同名旧文件混入下载集合。

执行顺序与保护：

1. `save_to_drive()` 只转存到网盘（固定传 `--no-share`，不再建分享）；失败抛异常，任务直接 `error`。
2. 纯转存到此结束，`completed`。
3. 下载动作解析本地根目录，`download_remote()` 下载并逐文件核对唯一远端 ID→本地路径、大小和可用的远端校验和，保存 SHA-256 清单。
4. 结果为空或目录不存在 → 抛错，**网盘文件保留**。
5. 只有勾选清理、下载成功、且远端目录位于 `/快影自动追剧/临时下载/` 之下并带任务标识，才调用 `cleanup_remote()`。
6. 清理失败：本地文件保留，`cleanup_status=failed`，前端显示"重试清理"。
7. `retry_cleanup()` 要求任务 `completed` 且本地清单逐文件重验通过；目录存在但文件缺失或内容改变也拒绝清理。

`jobs._cleanup()` 的前缀校验是硬保护，不要为了"清理更灵活"放宽到 `save_root` 任意子目录。

### 4.3 自动追剧

`core.run_once()`：

1. 取 `enabled=1` 的追剧，优先跑从未运行过的。
2. 每部剧 `run_subscription()`：合并全局配置与剧级 `qualities_json` / `target_drive`；搜索 → `store_resources()` 落库并验活（`verify_links`）。
3. 候选限制到追剧目标盘，按清晰度、覆盖集数、大小排序，每轮最多尝试 5 条。本地模式一次只提交一条异步下载。已拥有范围按目标位置的实际文件计算；同分享内容版本变化允许再次处理。
4. 单条转存失败只记活动日志，继续下一条；整部剧异常记"本轮失败"。
5. 转存后调用 `library.sync(..., prune=True)`：确定性集号可去重，AI 建议集号不进入自动删除和覆盖判断，字幕/NFO/海报保留。所有下载路径在发布完成前自动扫描入库。
6. 最后 `verify_round()` 抽 `verify_sample` 条 6 小时内未检查的 active 资源验活，失效标 `dead`，**不删除任何网盘文件**。

`QUALITY_RANK` 现在参与 `run_subscription()` 排序；清晰度列表是"可接受的最高优先顺序"，不再每个清晰度各存一份。

**「已覆盖」只增不减（1.0.19 修的坑）**：`run_subscription()` 把 `owned` 提到复检循环**外面**只读一次，之后每轮用 `_merge_owned()` 并入库里的新进度，绝不再 `owned = _owned_episodes(...)` 重绑。原因是下载模式下任务异步跑，库里迟迟没有 `subscription_files`，每轮重读会把上一轮刚提交的范围清空，5 轮首次复检就变成同一部剧提交 5 条下载任务。配套两条硬约束：本地模式下 `_pending_downloads()` 非零就整轮跳过（连搜索都不跑），并且一轮里成功提交一条下载后立刻 `break`——同一部剧同一时刻只跑一条下载；转存模式同一轮也补了 `_merge_coverage()`，同范围的第二条片源不会再转一遍。

**下载器对齐 smartdl（1.0.20）**：每个文件切成几段**完全由用户设置决定**（4–6 段，默认 4；`QuarkClient.segments_for()` 不按文件大小自动加段，仅 <8 MB 小文件仍走单连接），`core`/`web` 的钳制也改为 4–6。`downloads.DOWNLOAD_LOCK` 是**全局文件级下载槽**：`jobs._wait_download_slot()` 拿不到就先把任务写成 `queued`「排队中：全局同时只下一个文件」，再每 2 秒重试，**转存阶段的秒传不占槽**，只有真正从网盘拉文件时才占；`run_job`/`run_fetch` 都在 `finally` 释放。断流检测靠两处：分段请求 read timeout 45 秒（原来 120/300 秒），无字节即抛异常并从 `pos` 续传，最多 4 次、退避 1.5×attempt；单连接兜底同样 45 秒超时 + `Range: bytes=written-` 续传。进度不再假装 10%：`download_file(..., total_cb=)` 先把 `_probe_download()` 探到的真实总大小回调给 `downloads`，单文件任务从头就按真实 total 算百分比，完成后再校验大小。

**1.0.22 按第三方测试报告修的硬约束**：

- **配置优先级**：`KUAIYING_DOWNLOAD_ROOT` / `KUAIYING_SUBSCRIPTION_SAVE_MODE` 只是出厂默认，`config.json` 里存了用户改过的值就以配置为准（值等于内置默认时仍跟随环境变量，老库升级不受影响）。
- **下载根白名单（按飞牛平台授权模型）**：`core.allowed_download_bases()` 认 `TRIM_DATA_SHARE_PATHS`（`config/resource` 声明的共享目录）、`TRIM_DATA_ACCESSIBLE_PATHS`（用户授权目录）、应用数据目录、用户主目录、`/tmp`，以及 **1.0.62 起** 用户按设置页「授权命令」以管理员身份登记到 `data/allowed-download-bases.txt` 的自定义目录（一行一个绝对路径，忽略空行/# 注释/`..`/根目录）。不再放开整个 `/vol*`，避免绕过平台的目录授权。`validate_download_root()` 拒绝 `..` 与 `/etc`，飞牛环境里报错会带「去授权目录/用授权命令」的指引；`/api/fs`、`/api/fs/mkdir` 用 `assert_path_allowed()`，越界返回 403。`manifest` 的 `disable_authorization_path` 为 `false`（开启飞牛「授权目录」入口），`config/resource` 声明 `api-scope: trim.file.userAccess, trim.file.userAcl`。
- **数据库**：`sqlite3.connect(..., isolation_level=None)` 语句级自动提交，任何写失败/连接泄漏都不会把写锁挂到进程重启；`_upgrade_columns()` 逐列容错 `duplicate column name`，两个进程同时升级旧库不再首启失败；WAL 只按库文件切换一次。
- **集数识别**：`coverage_of()` 的 `p/e` 号前面不能是字母（`Top074` 不再等于第 74 集）；`user_version=3` 时按新规则重算历史 `resources.coverage_json`。
- **搜索兜底**：`all_results()` 返回 `(rows, error)`，总预算 20 秒，单请求最多 12 秒；源超时回「搜索服务无响应」，不再静默空结果。
- **配置落盘**：`atomic_json()` 用 `pid.thread.tmp` 唯一临时名 + fsync + 替换重试，并发保存不再抢同一个 `config.json.tmp`；`save_config()` 把 `download_threads` 收敛到 4–6 后写回。
- **其它**：非法任务 id 返回「任务编号不正确」；`/api/state` 不再带 `search_services`；取消下载后 `downloads.clear_partials()` 清 `.part`；转存连续 2 条失败即停止本轮；Cookie 保存后立刻校验账号信息，坏 Cookie 不再 `ok=true`；`cmd/main` 的 start 最多等 30 秒就绪，进程活着就返回 0，慢机器不再报 10500。

**1.0.23–1.0.24 平台对齐**：`cmd/main` 的 `status` 只看网页/网关/后台三个主进程和 `app.sock`，内置搜片服务是可选组件，缺二进制或启动失败时应用仍显示为运行中；`start` 的兜底成功条件同样要求三个主进程；内置搜片服务改为后台启动、不再阻塞 start（主服务约 2–3 秒返回）；`uninstall_init` 停掉 `pansou.pid` 并按安装路径 `pkill` 兜底，卸载后不留 18899 端口占用。

**1.0.25 AI 操控专项**：`validate_title()` 统一限制片名 60 字，5 个搜索路由共用；`aggregate_search()`/`all_results()` 加总预算 12 秒、单请求 10 秒，超时写明错误；设置接口严格校验——`download_root` 空串或越界 400、`interval_minutes < 20` 400（不再静默夹到 20）、`download_threads` 只收 4/5/6；`/api/subscriptions` 不再同步请求豆瓣（`episode_total=0`、返回 `run_now=queued`），总集数由后台 `fill_episode_totals()` 捞；`db_connect` 开 `wal_autocheckpoint=1000`，`checkpoint_db()` 在巡检末尾与清理后 `wal_checkpoint(TRUNCATE)`。

**1.0.27 搜索不等超时**：网页 `/api/search/resources` 把聚合放进后台线程，最多等 20 秒；没跑完先回 `searching=true`，前端每 3 秒查 `/api/search/resources/status` 自动补结果，搜索线程继续跑到 60 秒预算。`verify_candidates()` 最多等 8 秒，未完成的链接按 `unverified` 先展示。内置 Pansou 插件从 8 个换成实测可用的 23 个（原列表里 5 个已失效），实测「三体」由 40 条提升到 201 条、单次约 10 秒。

**1.0.26 搜片诊断**：`pansou_health()` 读 `/api/health`（缓存 5 分钟、2 秒超时），`tg.reachable=false` 且 `channel_total=0` 时在空结果里提示「频道类资源（含光鸭）暂时搜不到，插件仍在工作」，不再误报「没有片源」；`search_one()` 的盘型参数改为 Pansou 契约的 `cloud_types`（仍按真实链接二次过滤）。`status=failing` 不等同服务不可用。

**追剧入库与详情（`library.py`）**：

- `subscription_files` 存每个实际文件的 `location`（`cloud`/`local`）、网盘、路径、季集、清晰度、大小；`/api/state` 的已入库集数**只数这张表里的实际文件**，不能拿片源标题的「更新至 N 集」兜底。
- 总集数优先取豆瓣详情的 `episodes_count`（存 `subscriptions.episode_total`），取不到才从 `meta` 的「共 N 集」解析；状态按「实际已入库季集数 / 总集数」显示「追剧中 12/30」或「全集 30」。
- 自动补集也只看实际文件：候选片源覆盖的季集里缺哪一集就允许转存；已齐全才跳过。任务页「网盘端已入库 N 集」在扫描完成后按实际集数回写，不用候选标题的 N；同一追剧的自动转存复用一条汇总任务，不再每轮新增记录。
- `/api/subscription?id=` 打开详情时实时扫夸克 `/保存目录/剧名 清晰度` 和本地下载目录，返回按集文件列表；网盘端或本地用不同标签。
- `/api/subscription/clean` 只清理该追剧自己的网盘目录；删除前只处理同季同集重复视频与非视频垃圾，保留清晰度最高/体积最大的一份，不碰其它目录。

---

### 4.4 片源去重、AI 清洗与本地清理

**片源清洗顺序（不要调换）**：

1. 链接硬去重：`signature()` 按网盘分享 ID 去重，永远先跑。
2. 本地软去重：`core.dedupe_candidates()` 把「同一片名 + 同一清晰度 + 同一集数覆盖」的多条分享归组，保留体积最大、优先接收网盘的那份。体积接近的不同版本不跨清晰度合并。
3. AI 清洗（可选）：`ai.clean_candidates()` 只把片名、清晰度、集数、大小、网盘类型发给 OpenAI 兼容接口，**不发送分享链接/提取码/文件内容**；返回 `keep` 后按 AI 的保留列表过滤。AI 请求失败、返回格式不对才退回本地结果；如果 AI 明确返回空 `keep` 且带有逐条 `drop` 理由，按空结果处理，不用旧规则翻回；空 `keep` 但没有逐条理由视为格式异常，回退本地结果。
4. 网关偶发 429/5xx 时同一请求最多重试一次（退避 0.8s）；仍失败则进入 60 秒进程内冷却，后续搜索不再反复等待。相同片名和完全相同的候选集合在 10 分钟内复用上次结果。

配置 `ai_clean_enabled=false` 或没填 `ai_api_key` 时，`ai.configured()` 为假，完全不走网络请求。设置页的 Key 只写不进读：`/api/state` 返回 `ai_api_key_set`，不返回明文；留空保存不会覆盖已存 Key。

**本地清理（`maintenance.py`）安全边界**：

- `partials`：只删后缀命中 `.part/.qkpart/.tmp/.!qb/.aria2/.downloading/.crdownload` 且 mtime ≥ `partial_min_age_hours`（默认 24h）的文件；后台每天最多跑一次，正在写的分片不会碰。
- `duplicates`：同一顶层剧名（去掉 ` (2)` 这类副本后缀）+ 同一季/集，保留体积最大的一份；季号优先取文件名里的 `SxxExx`，否则从 `Season 2`/`S02`/`第2季` 目录或路径推断，避免 S1 与 S2 同一集被误删。只有小于最大份 80% 才删，体积接近的视为不同版本保留。**只在设置页手动预览并确认后执行**，不自动删完整视频。
- 删除前逐条复验：路径必须在下载根内、不是软链接、大小和 mtime 与扫描时一致；删后复查文件确已消失，失败逐条记入 `errors`。
- 单次扫描最多回传 200 条预览，避免大库把页面拖死。

对应接口：`POST /api/cleanup/scan`、`POST /api/cleanup/clean`（必须 `confirm=true`）、`POST /api/ai/test`（用已保存配置发一条“只回复可用”的测试请求）。

**升级收尾（`housekeeping.py`）**：设置页「清理」里除下载目录外的三块，服务对象是从低版本升上来的老库。

- `clean_jobs(keep_days)`：只删 `status IN ('completed','error')` 的 `transfer_jobs`；`keep_days>0` 时按 `updated_at` 保留更近的。排队/下载中/转存中的任务一条不动。
- `scan(cfg)`：只读检查——四类孤儿（`subscription_files`、`resources`、`own_shares`、`transfer_jobs.subscription_id` 指向已删订阅）、已结束任务数、下载根下名字含「临时下载」且 mtime 超 24h 的目录、库文件与 `-wal` 体积。
- `clean_residue(cfg, confirm)`：删上述孤儿、把失效任务的 `subscription_id` 置 NULL、`rmtree` 那些临时目录、最后 `VACUUM`；返回各表删除行数与回收字节。
- `reset_records(phrase, confirm)`：必须 `confirm=true` 且 `phrase=="清空"`。按 `transfer_jobs → own_shares → resources → subscription_files → subscriptions → activity` 全删，清 `sqlite_sequence`，`VACUUM`。**不碰 `data/auth`（网盘授权）和 `config.json`，也不删 NAS 上的媒体文件**——这是"重置记录"，不是"删片"；想清文件走下载目录清理。

对应接口：`POST /api/cleanup/tasks`、`POST /api/cleanup/residue/scan`、`POST /api/cleanup/residue`、`POST /api/cleanup/reset`。孤儿记录在今天的库上基本不会新增（外键已开、级联删除），它们来自老版本关着外键写进去的历史数据；所以清理只做一次性收尾，不需要定时跑。

---

## 5. 网盘适配层契约

### 5.1 授权与凭据传递

`core.auth_env()` 构造子进程环境，是唯一的凭据入口：

- `KUAIYING_AUTH_FILE` → `data/auth/cookies.json`
- `QUARK_COOKIE` / `BAIDU_COOKIE` → 对应 Cookie
- `GUANGYAPAN_DRIVE_STATE_ROOT` → `data/auth/guangya-state`

`auth.configured(drive)`：夸克/百度看 Cookie 是否存在；光鸭只看 `data/auth/guangya-state/agents/*/account/credentials.json` 是否存有令牌，**不在页面状态轮询里启动 Node**。

`account.py` 读取已绑定网盘的账号昵称和头像：夸克走 `/account/info` 的 `nickname`、`avatarUri`；百度先读 `gettemplatevariable.username`，再尽力读 `xpan/nas?method=uinfo` 的 `avatar_url`；光鸭官方接口目前只返回账号 ID 和容量，不返回昵称、头像。成功缓存 30 分钟，空结果缓存 5 分钟，失败静默返回空，**不能影响 `auth.configured()` 的 `ok` 状态、搜索或转存**。`/api/state` 的 `auth` 形如 `{drive: {ok, profile: {name, avatar}}}`。

`POST /api/auth/logout` 只在用户确认后清除**所选网盘**在快影本机的授权，不影响其他项目；设置页对应「解除绑定」按钮。设置页「更换账号」不先清旧授权，直接打开扫码，**新账号扫码成功后才覆盖**，取消扫码不会改变现有账号。夸克/百度只删 `data/auth/cookies.json` 里的对应条目，光鸭调用官方客户端 `logout`；Node 缺失时退回删除本机 `guangya-profile` 与 `guangya-state`。若用户在网盘官方 App 里退出所有设备、改密码或撤销授权，其他项目保存的旧 Cookie 也会在服务端失效；这是账号侧操作，不是快影本机的清理。

`auth.start_qr(drive)` 创建内存会话并起线程：

| 网盘 | 实现 | 会话产出 |
| --- | --- | --- |
| 夸克 | `drives.quark_cli.QRLogin`，轮询 240 秒，拿 `service_ticket` 换 Cookie | `qr` data URI、`message`、`state` |
| 百度 | `baidu_auth.start_qr()`，passport 扫码，写 `BDUSS` 等 Cookie | 同上 |
| 光鸭 | `gy_share.run_command("login", device_login=True)`，读二维码图片转 data URI | 同上，可能带协议链接 |

`GET /api/auth/preflight?pan=guangya` 只在用户点「立即授权」时检查 Node 20+；缺失则返回安装提示，不创建授权会话。未使用光鸭时 `/api/state` 轮询不会启动 Node。

网页 `POST /api/auth/qr/start` 返回 `session_id`；`POST /api/auth/qr/check` 返回会话快照并补 `ok` 字段。会话保存在 `auth.SESSIONS`，**目前没有过期清理**，长期运行会缓慢累积小对象；改动时可加 TTL 清理。

Cookie 保存校验：必须有 `=`；百度必须含 `BDUSS`。百度只保留扫码与手动 Cookie 两种授权：百度对账号密码登录普遍要求图形验证码、绑定手机或短信验证，密码方式无法稳定跑通，入口与后端已整体移除。

### 5.2 转存子进程协议

`core.save_to_drive(drive, candidate, title, cfg)` 统一调用：

| 网盘 | 脚本 | 关键参数 | 成功返回 |
| --- | --- | --- | --- |
| quark | `qshare.py` | `--url --title --folder [--passcode]` | `{ok, share_url, passcode, folder, files}` |
| guangya | `gy_share.py` | `--url --title --folder [--code]` | `{ok, share:{url,code}, files, folder}` |
| baidu | `baidu_share.py` | `--url --title --folder [--passcode]` | `{ok, share_url, passcode, files, folder}` |

规则：

- 子进程把最后一行 stdout 输出为 JSON；`core` 解析最后一行，失败取 `error/stage`。
- 子进程失败必须 `ok: false` 并给出可读原因；`core.save_to_drive()` 负责抛异常。
- **`core.save_to_drive()` 成功时只返回 `drive/share_url/passcode/folder`，没有 `ok` 字段。** 调用方判断成功要看 `share_url` 或直接依赖异常，不能查 `ok`（`jobs.py` 曾因此把所有真实任务误判失败，已修复并有回归测试）。
- 超时 900 秒（1.0.63 上调以容纳默认 30–60 秒拟人停留与多批次差量转存）；固定传 `--no-share` 只转存不建分享。
- `candidate` 至少包含 `share_url`、`pan_type`、`passcode`、`quality`、`raw_title`。

### 5.3 下载与清理能力矩阵

| 能力 | 夸克 | 百度 | 光鸭 |
| --- | --- | --- | --- |
| 递归枚举目录 | 有 | 有 | 通过客户端 |
| 逐文件下载 | `requests` 流式 | `dlink` 流式 | 客户端 `download` 操作 |
| 文件内进度 | 有 | 有 | 只有整体进度 |
| 大小核对 | 有 | 有 | 下载完成后统计 |
| 删除本次转存目录 | 有 | 有 | **不支持普通文件删除** |
| 网页自动清理 | 允许 | 允许 | 入口即拒绝 |

实现要点：

- `downloads.fresh_destination()` 遇到同名目录追加 `(2)`、`(3)`，永不覆盖已有文件。
- 夸克：`_quark_folder()` 按路径逐级解析 fid；转存后目录可能短暂不可见，最多等 12×5 秒；已存在且大小一致的文件跳过；先写 `.part`，核对大小后 `replace`。
- 夸克下载地址是签名 URL，**必须用 `requests`**：`httpx` 会稳定返回 403 `SignatureDoesNotMatch`，不要再换回去。
- 百度：`list_own(..., with_dlink=True)` 取下载地址，请求头需 `netdisk` UA 和 `pan.baidu.com` Referer；同样 `.part` + 大小核对。清理 `/api/filemanager` 只接受 `errno == 0`。
- 光鸭：下载到 `.` 开头的 staging 目录，要求批次出现 `SUCCEEDED` 且有文件，再把唯一顶层项移动到目标；失败保留 staging 供排查。`cleanup_remote("guangya")` 永远抛错，这是客户端能力限制，不是遗漏。
- 所有下载拒绝网盘根目录（夸克 `fid == "0"`、百度空路径、光鸭空 parent）。

### 5.4 夸克真实网页协议级拟人模拟与风控治理契约（1.0.63 新增，后续改动必读）

> **架构铁律**：**严禁**引入 Playwright / Patchright / Chromium / Xvfb 或外部 Docker 浏览器容器（实测镜像高达 1.42 GB，无官方 Linux ARM64 Chrome，且飞牛受限应用账号 `kuaiyingauto (uid=999)` 无 Docker 控制权限）。夸克防风控一律通过 `drives/quark_web.py` 在纯 Python + `httpx` 层完整复现真实 Windows Chrome 网页会话（安装包零外部依赖，体积保持 ~20.9 MB）。

后续维护者修改夸克相关代码时，**必须严守以下 7 条不变量（均已由 `tests/test_v1063_quark_web_sim.py` 锁死）**：

1. **无痕探盘隔离（最核心防风控红线）**
   - `core.verify_link("quark", ...)`（链接验活）和 `core.probe_quark_share(...)`（递归探查分享目录体积与真实集数）**必须使用 `quark_web.anonymous_probe_headers()` 发起无痕访客请求，严禁携带用户的夸克登录 Cookie，严禁发送 `kuaiying-nas/1.0` UA**。
   - 公开分享的 `token` 与 `detail` 在未登录态下完全可读（且会自动复用访客 `__sdid` Cookie）。这保证了日常搜剧和每小时自动巡检对用户真实账号产生 **0 次请求暴露**，只有真正发现缺集需要转存时才动用账号。

2. **真实网页域名与参数矩阵（对齐 `cloud-drive-web 4.6.11`）**
   - **分享域 `https://drive-h.quark.cn`**：承接全部三个分享接口——`POST /1/clouddrive/share/sharepage/token`、`GET /1/clouddrive/share/sharepage/detail`（必须带 `ver=2&_size=50&_sort=file_type:asc,file_name:asc`）、`POST /1/clouddrive/share/sharepage/save`。不要再改回旧版的 `drive.quark.cn` 或 `drive-pc.quark.cn` 调 `save`！
   - **网盘域 `https://drive-pc.quark.cn`**：承接 `/1/clouddrive/config`、`/1/clouddrive/share/sharepage/dir?aver=1`、`/1/clouddrive/file/sort`、`/1/clouddrive/file`、`/1/clouddrive/task`（轮询间隔遵循响应 `metadata.tq_gap` + 随机抖动）。
   - **会员域 `https://drive-member-h.quark.cn`**：承接 `/1/clouddrive/member?fetch_subscribe=true&_ch=home&fetch_identity=true`。
   - **`file/sort` 必带防脱敏参数**：`QuarkClient.list_files()` 必须保留 `fetch_all_file=1` 与 `fetch_risk_file_name=1`，否则夸克会把部分敏感剧名脱敏成 `***.mkv`，导致集数识别失败并触发死循环重存。

3. **读写/下载双 UA 严格隔离（严禁混用）**
   - 网页、分享、目录、账号接口统一使用 `quark_web.CHROME_UA` 及配套高熵 Client Hints（`Sec-CH-UA*`、`Sec-Fetch-*`、`Priority: u=1, i`）。
   - **唯独 `QuarkClient.get_download_url()` 及分片下载流保留 `DOWNLOAD_UA`（`quark-cloud-drive/3.14.2` 客户端 UA）**——这是绕过非 SVIP/大文件下载 `code 23018 (download file size limit)` 的必要条件，绝不能把下载接口也改成浏览器 UA，也绝不能把客户端 UA 泄漏回网页分享接口。

4. **完整网页握手、ACS 反作弊环境签名与时间自洽**
   - 每次真实转存由 `QuarkSharePageSession` 执行：先 `GET https://pan.quark.cn/s/<id>` 文档导航 → 同源 `/api/computerinfo`、`/api/config`、`/api/client_version`、`/api/desktop_buwang_config`、`/api/ab`、`/account/info` → `/clouddrive/config` 与 `/member` → `devices/ever_login`、`file/category`、`account/usercode` → `drive-h` `token` & `detail` → `share/mypage/detail` + `update_list` → `api-album` POST 预热 → `dw-data-channel.quark.cn/api/v1/web/report?type=acs&app=6`（签名算法：`SHA256("POST/api/v1/web/reportapp=6&type=acs" + MD5(body) + _ts + _nonce)`，载荷固定 `wdr=false,hle=0` 及本机持久化的 `quark-web-state.json` 设备哈希）→ `track.lc.quark.cn/collect` 的 `pageview` → **真实停留浏览 `30–60 秒`（可配置）** → 上报 `function_savefolder` 点击与 `onlinetime (page_time)` → `drive-pc` 目录选择器请求 → `drive-h` `save`（整包 payload 与真机 Chrome 158 完全一致：`pwd_id/stoken/pdir_fid/to_pdir_fid/pdir_save_all:true/scene:"link"`，不带空数组）→ `drive-pc` `/task?task_id=...&retry_index=N` 按 `metadata.tq_gap` 轮询。
   - **时间参数以真机 Chrome 4.6.11 抓包为准**：网页端 `token/detail/save` 均**不携带** `__dt/__t`（`__dt` 仅出现在第三方脚本中，已被 1.0.63 移除）；拟人停留真实发生在浏览阶段并由 `track.lc` 的 `page_time` 反映。

5. **滚动 Cookie 自动续期安全边界**
   - 夸克服务端在 `/clouddrive/config`、`/member`、`token` 等响应中通过 `Set-Cookie` 滚动刷新 `__puus`、`__sdid`、`ctoken`。`persist_rotated_auth_cookies()` 会原子合并回写到 `data/auth/cookies.json`，但**仅在当前 `cookies.json` 的 `__pus` 与会话启动时一致时才允许写回**，防止用户已解绑或换号后被后台旧任务覆盖。

6. **全局错峰与风控熔断保护**
   - 两次真实夸克转存之间通过 `quark-transfer-pace.json` 自动保持 `20–40 秒` 间隔；
   - 一旦响应命中 `41029 / 41030 (USER_SAVE_ILLEGAL) / 41031 / 45058 (VISIT_LIMIT) / HTTP 429`，立即写入 `quark-cooldown.json` 冷却 30 分钟，且 **`qshare.py` 严禁在命中风控错误时降级为 10 个一批分片连刷**。

7. **后续夸克网页前端改版时的 5 分钟维护方法**
   - 若未来夸克网页包从 `4.6.11` 大版本升级：只需在桌面 Chrome 打开任意 `https://pan.quark.cn/s/<id>`，在 DevTools Network 中核对 `WEB_BUNDLE_VERSION`、`BAXIA_VERSION`、`sharepage/*` 域名及 `dw-data-channel` 签名逻辑，按需更新 `drives/quark_web.py` 顶部常量并运行 `python -m unittest tests.test_v1063_quark_web_sim -v` 验证即可。

8. **设备环境指纹固化（逐机唯一）与 Windows 真机采集导入流程**
   - `quark-web-state.json` 中的 `profile` 固定保存全部 34 段 ACS 环境字段（`uss`/`dpr`/`ua`/`wglr`/`wglext`/`cfp`/`afp`/`mfp`/`estr`/`fts`/`dtf`/`owih`/`tse`/`umidtoken` 等）；`build_acs_body()` 只把 `dtm`（探测耗时）、`ucid`、`guid` 设为会话动态值，其余全部取自固化 `profile`，并按浏览器真实 `encodeURIComponent` 规则编码（保留 `!'()*` 不转义）。
   - **禁止全量安装共用同一套设备指纹**：`load_or_create_browser_device()` 在首次运行时以本机随机 `b_user_id` 为种子调用 `generate_device_profile()`，从常见真实 Windows 屏幕分辨率/缩放（10 种）× GPU 型号/显存（15 种）池中抽取组合，并用 HMAC-SHA256 为 `cfp/afp/mfp/estr/fts/dtf/wglext` 和 `umidtoken` 各派生唯一 64 位哈希；同一台 NAS 永久稳定，不同 NAS 互不相同。旧版（所有安装共用同一 `DEFAULT_DEVICE_PROFILE`）升级后会自动换发本机唯一画像。
   - **推荐上线前执行一次 Windows 真机采集，让指纹与目标硬件完全一致**：
     1. 在任一 Windows 电脑（已装 Google Chrome 与 `pip install playwright`）运行：
        ```powershell
        python tools/capture_windows_chrome_profile.py --out quark-web-state.windows.json --wait-seconds 12
        ```
        脚本会用真实桌面 Chrome 打开分享页、截获 `dw-data-channel.quark.cn/api/v1/web/report?type=acs` 报文并解析出真实的 `cfp/afp/...` 字段（不导出用户登录 Cookie）。
     2. 把采集 JSON 与合并脚本一起上传到 NAS，再执行合并（自动保留 NAS 现有 `web_cookies` 与登录态）：
        ```powershell
        scp E:\opencode\kuaiying\tools\merge_quark_device_profile.py C:\temp\quark-web-state.windows.json root@<NAS_IP>:/tmp/
        ```
        ```bash
        python3 /tmp/merge_quark_device_profile.py /tmp/quark-web-state.windows.json \
          --target /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
        chown kuaiyingauto:kuaiyingauto /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
        chmod 600 /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
        appcenter-cli stop KuaiyingAuto && appcenter-cli start KuaiyingAuto
        ```
        > 说明：`tools/` 仅开发/维护机工具，不打入飞牛安装包，按需 scp 到 NAS `/tmp` 执行即可。
     3. 重启后新建一次转存即会用采集到的真实 Windows Chrome 设备画像上报。

9. **与真实浏览器仍存在但不影响主交易的边界（运维知悉即可）**
   - Python 模拟已覆盖真实网页的核心请求链（文档导航、全部环境自检/配置/会员/设备/分类/预热/目录选择器请求、ACS 签名报告、track 曝光/点击/停留埋点、完整 token/detail/save/task 交易）。
   - 仍不执行网页静态 JS/图片资源，也不实时运行霸下/永炎（`fireyejs`、`baxiaCommon`、`sufei_data` 对 `pc-unet.quark.cn/web/security` 动态生成的 `bx-ua/bx-umidtoken/bx_et`）、`px.wpk.quark.cn` JS SDK 签名上报、未登录 `uop.quark.cn` 登录 iframe 与阿里云验证码 SDK。上述请求属于浏览器 JS 运行时产物，不参与分享转存接口鉴权；强行伪造无效签名反而会暴露异常，故保持现状不伪造。

---

## 6. 网页 API 契约

鉴权：`?key=<token>` 或 `Authorization: Bearer <token>`，`secrets.compare_digest` 比较。`GET /`、`/static/*`、`/api/health` 不需要鉴权，其余全部需要。

| 方法 | 路径 | 请求 | 返回/说明 |
| --- | --- | --- | --- |
| GET | `/` | — | `index.html` |
| GET | `/static/<file>` | — | 仅允许 `static/` 内文件，防目录穿越 |
| GET | `/api/health` | — | `{ok:true}`，用于探活 |
| GET | `/api/state` | — | 配置、授权状态、追剧（含已收/总集数与网盘/本地集数）、资源、任务、活动 |
| GET | `/api/auth/preflight?pan=` | — | 授权前置检查；仅光鸭检查 Node 20+ |
| GET | `/api/search/progress?title=` | — | 该剧片源校验进度 `{checked,total,done}` |
| GET | `/api/jobs` | — | `{jobs:[...]}` |
| GET | `/api/storage` | — | 当前可见磁盘与目录概览 |
| GET | `/api/mcp/config` | — | 本地 AI 接入配置片段 |
| GET | `/api/subscription?id=` | — | 实时扫网盘/本地，返回该追剧按集文件列表 |
| GET | `/api/fs?path=` | — | 目录列表；缺省为下载根；只列子目录，最多 300 |
| POST | `/api/search` | `{title}` | `{title, douban:[{id,title,cover,rating,region,genre}], results:[{id,raw_title,quality,pan,share_url,passcode,coverage_label,size_bytes}], douban_error, resource_error, clean_meta}` |
| POST | `/api/search/resources/fast` | `{title}` | 先返回内置快搜结果，供前端立即出片源 |
| POST | `/api/search/resources` | `{title}` | 完整聚合搜索，首屏返回第一页；带 `page/total/page_size/has_more` |
| POST | `/api/search/resources/more` | `{title,page}` | 从候选池取下一页（每页 20 条，验活或保持「未验活」） |
| POST | `/api/search/resources/all` | `{title}` | 搜不到时的兜底：不过滤片名/清晰度、不验活，最多 300 条候选、分页返回（带 `unverified`） |
| POST | `/api/jobs` | `{id,title,action,drive?,cleanup?,download_root?}` | `{ok, job, duplicate}`；`id` 来自搜索缓存；`drive` 缺省取候选来源网盘；同剧同链接进行中任务直接复用 |
| POST | `/api/jobs/<id>/cleanup` | `{}` | 重试清理 |
| POST | `/api/jobs/<id>/delete` | `{scope:"cloud"\|"local"\|"all",confirm:true}` | 删除该任务（追剧任务按整部剧）云端/本地文件并移除记录；返回 `{cloud,local,notes}`，找不到的一边跳过 |
| POST | `/api/cleanup/scan` | `{}` | 扫描下载根，返回残留分片/重复集预览 |
| POST | `/api/cleanup/clean` | `{mode:"partials"\|"duplicates",confirm:true}` | 逐条复验后删除，返回 removed/skipped/errors |
| POST | `/api/cleanup/tasks` | `{keep_days:0,confirm:true}` | 删已结束任务记录，返回 deleted |
| POST | `/api/cleanup/residue/scan` | `{}` | 只读检查孤儿记录/临时目录/库体积 |
| POST | `/api/cleanup/residue` | `{confirm:true}` | 清孤儿 + 24h 临时目录 + VACUUM |
| POST | `/api/cleanup/reset` | `{phrase:"清空",confirm:true}` | 清空业务记录，保留网盘授权与设置 |
| POST | `/api/ai/test` | `{}` | 用已保存 AI 配置发测试请求；未启用/未配置报错 |
| POST | `/api/settings` | 配置子集 | 保存并返回实际下载根；`ai_api_key` 留空不覆盖旧值 |
| POST | `/api/fs/mkdir` | `{parent,name}` | 新建目录 |
| POST | `/api/subscriptions` | `{title,douban_id?,cover?,meta?}` 或 `{action:"remove",id}` | 增删追剧；同名片名按 title 覆盖更新海报信息；新增后立即触发一轮并写入豆瓣总集数 |
| POST | `/api/subscription/clean` | `{id,confirm:true}` | 清理该追剧网盘目录的同季同集重复视频与垃圾文件，每集保留一份 |
| POST | `/api/auth/cookie` | `{pan,cookie}` | 保存 Cookie |
| POST | `/api/auth/qr/start` | `{pan}` | `{ok,session_id}` |
| POST | `/api/auth/qr/check` | `{session_id}` | 会话快照 + `ok` |

实现细节：

- `Handler.body()` 只读一次请求体，`allowed()` 只看 query 和头部。**不要把鉴权改成读 body**，否则 POST 会挂起等待。
- `state_payload()` 的 `shares` 是"手动任务分享 + 追剧分享"合并，前端用 `kind` 区分。
- 设置接口只接受白名单键；`save_root` 必须绝对路径且不含 `..`；`download_root` 会立即建目录；来源、目标、清晰度都做非空校验。
- 错误统一 `{error: "..."}`，HTTP 400；鉴权失败 401；未匹配路由 404。
- 静态页面没有外网依赖；`app.js` 把 key 写 localStorage，并每 2 秒轮询进行中任务、每 20 秒整体刷新状态。

---

## 7. 安全不变量（改动必须保持）

1. **鉴权**：除首页、静态资源、健康检查外，所有 API 必须校验 token；token 只从 query 或 `Authorization` 头读取。
2. **静态资源**：解析后的路径必须位于 `STATIC` 目录内。
3. **清理路径**：必须严格以 `/快影自动追剧/临时下载/` 开头，且不是该根目录本身。
4. **清理前置条件**：每个唯一远端 ID 有唯一且已核验的本地文件；清理前重验 SHA-256 清单，失败、空结果、路径重复、内容改变都不得清理。
5. **清理重试**：仅 `completed` 且清单复核成功的任务可重试，重试线程同样持有任务锁和 UUID 写栅栏。
6. **根目录保护**：三网盘下载/清理都拒绝根目录。
7. **文件名**：写本地或远端目录名前过 `core.safe_filename()`，去控制字符、路径分隔符和 `..`。
8. **凭据**：只存 `data/`，不入 Git；`cookies.json` 权限 600；网页密钥不写进 README、日志或截图。
9. **不暴露公网**：网页只有单一 token 防护，没有速率限制和账户体系；文档和部署建议都应要求局域网使用，不要在路由器直接映射端口。

---

## 8. 常见改动怎么做

### 8.1 新增一个网盘

按调用链依次改，缺一处就会出现"能授权不能转存"或"能下载不能清理"：

1. `core.py`：`DRIVES`、`DRIVE_NAMES`、`PAN_HOSTS`；如需默认来源再改 `DEFAULT_CONFIG`。
2. 新建 `xxx_share.py`：实现 `--probe/--url/--title/--folder/--passcode/--no-share`，stdout 最后一行输出 JSON，成功含 `folder`、`files`；`--no-share` 时不需要分享字段。
3. `core.save_to_drive()`：加入脚本映射与参数差异（光鸭用 `--code`）。
4. `downloads.py`：实现 `_download_xxx`、`_cleanup_xxx`，并在 `download_remote` / `cleanup_remote` 注册；无删除能力就明确抛错。
5. `jobs.start_job()`：若无清理能力，加入与光鸭相同的拒绝分支。
6. `auth.py`：`configured()`、`start_qr()`、`logout()` 分支；必要时新增认证模块。
7. `web.py` / `config.example.json`：如需暴露新配置键，先加进 `DEFAULT_CONFIG` 和 settings 白名单。
8. `static/`：`app.js` 的 `PAN` 映射、设置页目标网盘下拉、授权方式列表；`index.html` 同步。
9. `tests/`：至少覆盖解析、转存结果契约、下载大小校验、清理保护。
10. 更新 `README.md` 能力矩阵与本文档。

### 8.2 新增清晰度

`core.QUALITY_RANK` → `quality_of()` 识别规则 → `DEFAULT_CONFIG` 默认值（如需要）→ `static/index.html` 勾选项 → 测试。注意 `quality` 在任务、资源里都是字符串，历史数据不需要迁移。

### 8.3 修改 `transfer_jobs` 表结构

没有迁移框架，`CREATE TABLE IF NOT EXISTS` 不会更新旧库。必须：

1. 改 `db_connect()` 里的 DDL（新库直接生效）。
2. 给已有库补 `ALTER TABLE transfer_jobs ADD COLUMN ...`，可在启动时做一次幂等检查，或提供手动 SQL。
3. 同步 `core.create_transfer_job()` 的插入列、`update_transfer_job()` 的 `allowed` 集合、`state_payload()` 暴露字段、`app.js` 展示。
4. 若要保留历史任务，不能简单删库重建。

`update_transfer_job()` 有字段白名单，新增字段不加进去会被静默忽略——这是最常见的"改了没生效"。

### 8.4 修改网页

- 只改 `static/` 三件套即可，不需要重启进程（浏览器刷新生效，注意 `Cache-Control: no-store` 已设置）。
- 保持无外网依赖；不要把 CDN、在线字体加回来。
- 新增接口时同步 `web.py` 路由、`app.js` 调用、本文档 §6。
- 页面上的"人性化"文案可以改，但不要承诺代码做不到的事（例如"光鸭下载后自动清理"）。

### 8.5 调整搜索服务兼容

协议入口集中在 `core.search_one()` 和 `core.candidates_from_response()`。新增返回结构时只改这两处，并在 `tests/test_core.py` 加一个最小响应样例；不要在各网盘适配层里解析搜索响应。

---

## 9. 测试与验收

### 9.1 本地

```bash
cd nas
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -q
```

Windows 本地无 `source` 时，设置 `PYTHONPATH` 指向 `nas/` 后运行同一命令。

当前测试使用 discover 运行全部模块；报告整改新增覆盖见 `tests/test_review_upgrade.py`。

| 文件 | 覆盖 |
| --- | --- |
| `test_core.py`（40） | 三网盘解析与清晰度、集数标签（更新至/全 N 集/全集/全 N 季、年份区间不误判）、豆瓣搜索只留电影与剧集（过滤榜单/演员）、没命中清晰度时退回最接近片源、追剧卡片显示上次运行记录、首次追剧最多复检 5 轮、每轮往后看最多 5 条候选（不是只看第一条）拼齐缺集、日常巡检只查一轮、缺集摘要（缺第几集 / 片源最多更新到第几集）、下载分片数默认 4 且限制在 4~6、旧版本数据库打开时自动补列且旧数据不丢、从网盘已有文件建下载任务、追剧落库与转存去重标记、非法配置归一化、多服务补全、巡检间隔下限、首次授权盘设为默认接收 |
| `test_smart_download.py`（6） | 每文件分片数按用户设置（默认 4、可选 5/6、小文件单连接）、全局下载槽串行不交叉、排队任务显示 queued 并最终拿到槽 |
| `test_quark_download.py`（5） | 夸克分片下载的分段：4/6/8 段连续无重叠、覆盖首尾字节、小文件与单线程不分段、线程数钳制、空文件无分段 |
| `test_web_jobs.py`（13） | 页面/鉴权/搜索（含豆瓣字段）/目录/设置、改接收盘同步搜索来源、云文件与任务详情下载路由、转存不建分享、下载后清理顺序、下载失败不清理、清理失败可重试、光鸭与危险路径拒绝、手动任务只拦进行中 |
| `test_cleanup_ai.py`（14） | 分片 24h 新鲜度、同剧同集保大弃小、接近体积不删、跨季不误判、AI 过滤/失败降级/未配置不请求/缓存/冷却/空结果保护、本地去重保留最大 |
| `test_kuaisou.py`（7） | 内置快搜解析、来源优先级与去重 |
| `test_job_delete.py`（7） | 本地目录删除与订阅文件行清理、下载目录外拒删、进行中任务拒删、从网盘下载的任务不碰云端、百度按剧目录删除且不碰根目录、无授权只报告 |
| `test_library_baidu.py`（3） | 百度追剧进度统计、重复集清理、保存目录外拒删、光鸭不报云端文件 |
| `test_account.py`（5） | 网盘账号昵称头像读取与缓存 |
| `test_baidu_auth.py`（3） | 单引号类 JSON 与字面 `\n` 解析、扫码 `channel_v` 嵌套转义、纯 JSONP 解析 |
| `test_mcp.py`（3） | MCP 工具清单与安全边界 |
| `test_db_locking.py`（4） | WAL/busy_timeout 生效、写锁排队不报错、日志放弃写入不抛异常、旧库升级补列保数据 |
| `test_housekeeping.py`（7） | 任务清理只删已结束（含保留天数）、残留检查只读、清残留只动孤儿与超 24h 临时目录、重置需「清空」二字、重置后授权与配置仍在且自增序号归零 |
| `test_local_download_guard.py`（3） | 本地模式一轮只提交一条下载、已有下载在跑时整轮跳过且不搜索、转存模式同范围不重复转存 |
| `test_web_cleanup.py`（3） | 四个清理接口：任务清理要 confirm、残留检查/清理字段齐全、重置先拒错短语再清空订阅 |
| `test_report_fixes.py`（24） | 1.0.21 测试报告回归：下载根不再被 env 覆盖、`..`/`/etc` 拒绝、目录越权 403 基础、语句级自动提交、重复 ALTER 容错、`Top074` 不判集、搜索超时给错误且受预算限制、并发 atomic_json、threads 写回、取消清 `.part`、state 隐藏搜索服务、非法任务 id |
| `test_v1062_download_dir.py`（13） | 1.0.62 下载目录权限引导、授权命令生成与白名单登记、飞牛环境可写探测 |
| `test_v1063_quark_web_sim.py`（5） | 1.0.63 夸克真实网页协议模拟：无痕探盘零账号 Cookie 泄漏、ACS 签名逐字节对账、完整分享页会话与埋点链路、滚动 `__puus` 自动续期与换号隔离、下载客户端 UA 隔离、`41030` 风控熔断禁降级、设置接口停留秒数校验 |

测试用 `TempCore` 改写 `core.CONFIG_FILE/DB_FILE/AUTH_FILE/DATA_DIR` 和 `web.TOKEN_FILE` 指向临时目录。**不要并行跑这些用例**，它们修改模块级全局；新增测试沿用这个模式。全量共 **413 项**用例（含 2 项按平台条件跳过）。

### 9.2 部署后

```bash
ssh <nas>
cd <部署目录>/nas
.venv/bin/python -m unittest discover -s tests -q
systemctl --user restart kuaiying-ui.service kuaiying-agent.service
curl -fsS http://127.0.0.1:8765/api/health
```

### 9.3 真实链路验收

- 网页搜索：浏览器输入片名，确认有结果、来源和清晰度筛选正常。
- 授权：在独立设置页打开授权弹窗，确认二维码能签发；扫码成功后状态变为已授权。
- 转存/下载：用一个小文件或短剧集验证，确认任务状态、进度、本地路径、分享链接、清理结果。
- 清理保护：故意制造下载失败（断网或错误目录），确认网盘目录仍在。
- 光鸭：确认网页在选择光鸭时禁用清理选项。

历史验收基线（截至 2026-12-06）：真实搜索「抓娃娃」返回 127 条，来源含夸克与百度；2026-12-07 改为按已授权网盘过滤后，仅授权夸克时同一搜索返回 63 条且全部来自夸克；夸克小文件下载、大小校验、临时目录清理闭环通过。该基线不能替代改动后的重新验收。

---

## 10. 部署、升级与回滚

### 10.1 首次部署

```bash
git clone https://github.com/kaixin88/kuaiying.git
cd kuaiying/nas
chmod +x install.sh && ./install.sh
.venv/bin/python kuaiying.py ui --host 0.0.0.0 --port 8765
```

`install.sh` 默认只建 venv、装 `requirements.txt` 并 `kuaiying.py init`，**不下载 Node**。只有显式 `INSTALL_GUANGYA=1 ./install.sh` 时才检查系统 Node ≥20，缺失则下载 `20.18.3` 到 `.runtime/node`（不修改系统 Node）。飞牛应用版同理，启动时不探测 Node，用户点光鸭授权时才检测。

`systemd/` 样例默认写 `/opt/kuaiying/nas`，**部署前必须改成实际目录**。当前实例使用用户级 unit 和 Linger，路径为 `/vol1/1000/apps/kuaiying/nas`：

```bash
systemctl --user enable --now kuaiying-ui.service kuaiying-agent.service
loginctl enable-linger $USER
```

`kuaiying-agent.service` 的 `ExecStart` 是 `kuaiying.py run --daemon`；`Restart=always` 或 `on-failure` 均可，但要注意失败循环会持续写活动日志。

### 10.2 升级

**飞牛应用包**：`fnos/build.ps1` 打包前会先跑全量测试，失败直接中止（临时急用可 `-SkipTests`，不建议）。老用户从低版本升级是硬约束：

1. 新列一律走 `PRAGMA table_info` 检查 + `ALTER TABLE ADD COLUMN`，不要重建表、不要改列名。
2. 新配置项必须有默认值：旧 `config.json` 缺字段时按默认值跑，不能抛异常。
3. 删表/删字段前先确认旧版本没有还会读到它；宁可多留一版兼容读取。
4. 动到库表或配置时，必须跑 `test_old_database_upgrades_without_losing_data`（旧库自动补列、旧数据保留、升级后还能读写）。

手动部署升级：

1. 本地改完并跑测试。
2. 只同步改动文件（或整目录），保留 NAS 上的 `config.json`、`data/`、`downloads/`。
3. NAS 上重跑测试。
4. 重启 `kuaiying-ui.service` 与 `kuaiying-agent.service`。
5. `curl /api/health`，再在浏览器做一次搜索。

### 10.3 回滚

代码可用 Git 回退；数据不要回滚。任务记录和追剧都在 SQLite，回退代码前先备份 `data/kuaiying.db`，避免旧代码不识别新字段。

### 10.4 密钥与备份

- 网页 key 存在 `data/ui-token.txt`；删除文件并重启即可轮换，旧链接立即失效。
- 定期备份 `config.json` 和 `data/`；`downloads/` 按需备份。
- 不要把 `config.json`、`data/`、`downloads/` 提交到仓库；`.gitignore` 已覆盖。

---

## 11. 已知限制与未验证项

- **百度、光鸭真实账号链路未完整验收**：百度真实转存、下载、删除都未在真实账号跑通；光鸭独立扫码后的下载也未验收。改动这两个适配层必须真机验证。
- **光鸭不支持删除普通转存文件**：这是客户端能力限制。网页禁用清理，任务层拒绝。不要用"删除云添加任务"冒充删除文件。
- **百度只支持扫码与 Cookie 授权**：百度对账号密码登录普遍要求图形验证码、绑定手机或短信验证，实测无法稳定通过，因此已移除密码登录入口，不要重新加回。
- **网页会话不清理**：`auth.SESSIONS` 只增不减，长时间运行会累积；影响很小，但可作为后续改进项。
- **搜索缓存仅内存**：重启丢结果；前端会要求重新搜索，属预期行为。
- **搜索页验活是尽力而为**：网页对最多 100 条候选并发校验，校验异常按失效处理，因此可能漏掉少量真实可用的链接；自动追剧落库时还会再验一次。
- **豆瓣接口无官方承诺**：`m.douban.com/rexxar/api/v2/search/subjects` 是移动端内部接口，可能限流或改版；失败时只降级豆瓣区，资源搜索仍可用。缓存 10 分钟，便于降低请求频率。
- **单用户设计**：没有多账号、多用户隔离；一份部署对应一个 NAS 使用者。
- **没有限流与审计**：token 是唯一边界，不要暴露公网。
- **自动追剧每清晰度只存一条**：如果需要"全量保存"，要改 `run_subscription()` 的 `break` 逻辑，并考虑配额与重复分享。
- **systemd 样例路径是占位**：直接复制会启动失败，必须改 `WorkingDirectory` 和 `ExecStart`。

---

## 12. 接手检查清单（给后续 AI）

1. 读本文 §0、§3、§7，确认改动不越界、不破坏安全不变量。
2. `git -C <repo> log --oneline -5` 和 `status`，确认工作区干净、没有未推送提交。
3. 跑本地全量 **413 项**测试（`python -m unittest discover -s tests -q`），记录基线；飞牛打包使用 `powershell -File fnos/build.ps1`（自动先跑全量测试再打 `.fpk`）。
4. 需要看真实配置时通过 SSH 读 NAS 的 `config.json` 和 `data/`，**不要复制进仓库**。
5. 改代码：业务规则进 `core/jobs/downloads`，协议进 `web`，展示进 `static`。
6. 加/改测试；至少覆盖失败路径和清理保护。
7. 敏感信息扫描：`ghp_`、NAS 内网地址、Supabase、Cookie、`ui-token`。
8. 提交并推送；推送地址临时带 token，不写入 `origin`。
9. 同步 NAS、跑测试、重启两个 unit、`/api/health`。
10. 涉及网页或任务链路的改动，用真实浏览器和一次真实小文件任务复验，再更新 README 与本文档的"验证情况"。










