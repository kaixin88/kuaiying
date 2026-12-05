# 快影自动追剧 · kuaiying

跑在自己 NAS 上的自动追剧代理：定时把「最近在播/刚完结」的影视作品去公开聚合里找片源，
校验链接是否真的能打开，按清晰度分档去重后写进云端索引库；再把其中 **1080p** 的资源转存进
自己的网盘，生成一份**自有分享链接**替换掉第三方链接，最后用搜索热度和网盘余量做治理，
冷掉的剧自动退出、过期的分享自动重建。

云端索引站是另一套（Cloudflare Worker + Supabase），本仓库只放 **NAS 端（用户端）** 的部署代码。

## 它做什么

```
              ┌──────────────────────── NAS（本仓库） ────────────────────────┐
              │                                                              │
 上游聚合 ───▶ │ nss_agent.py                                                 │
 (PanSou)     │   ├─ crawl_round()      查片源 → 过滤白名单 → 验活 → 推云端   │
              │   ├─ verify_round()     每轮抽 40 条复核，失效标 dead          │
              │   ├─ own_share_round()  1080p 转存进自己网盘 → 建自有分享     │
              │   └─ own_health_round() 热度刷新 / 配额判断 / 到期重建 / 退场  │
              │        │                        │                            │
              │        ▼                        ▼                            │
              │   qshare.py（夸克）        gy_share.py（光鸭）                 │
              │   复用 Octop 已登录态 ───────────────────────────────────────┘
              ▼
        Supabase（titles / resources / search_logs / title_heat）
              ▲
              │
        Cloudflare Worker（前台搜索站，不在本仓库）
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `nas/nss_agent.py` | 主程序。巡检、校验、自有转存、治理四个环节，纯标准库 |
| `nas/qshare.py` | 夸克：转存公开分享 → 建自己的分享。复用 Octop 的 `quark-drive` Cookie |
| `nas/gy_share.py` | 光鸭：同上，走 Octop 容器里的 `guangyapan-drive` CLI |
| `nas/seed_recent.py` | 从上游站点首页的「最近更新」池抓片单，写进 `titles` 表 |
| `nas/agent.example.json` | 配置模板，复制成 `agent.json` 后填自己的密钥 |
| `nas/systemd/*` | 每小时跑一轮的 service + timer |

## 部署

前提：NAS 上已跑一个 **Octop** 容器，并且里面登录了夸克网盘（可选再登录光鸭）。
代理本身不需要 cookies，它借用 Octop 的登录态。

```bash
# 1. 放代码
sudo mkdir -p /vol1/1000/apps/kuaiying
sudo cp -r nas/* /vol1/1000/apps/kuaiying/
cd /vol1/1000/apps/kuaiying

# 2. 配置
cp agent.example.json agent.json
vi agent.json      # 填 supabase_key / node_token / octop_home

# 3. 先探一下登录态
HOME=/vol2/1000/octop-data python3 qshare.py --probe     # 夸克
python3 gy_share.py --probe                              # 光鸭（走 docker exec）

# 4. 手动跑一轮看日志
python3 nss_agent.py --once

# 5. 交给 systemd
sudo cp systemd/kuaiying-agent.service systemd/kuaiying-agent.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kuaiying-agent.timer
```

`--once --own-only` 只跑自有转存与治理，不查片源（适合铺量时连续跑几轮）。

## 配置项

| 键 | 说明 |
| --- | --- |
| `mode` | `crawl` 正常巡检；`mirror` 从本地 SQLite 整库镜像到云端 |
| `providers` | 收哪些网盘，默认 `["quark","guangya"]`，其它一律丢弃 |
| `upstream_base` | 聚合搜索地址（PanSou），本机一般 `http://127.0.0.1:8898` |
| `supabase_url` / `supabase_key` | 云端库地址与 service key |
| `node_token` | 推资源时给 Worker 的节点令牌 |
| `max_titles` | 一轮最多巡检多少部作品 |
| `verify` / `verify_batch` | 是否复核链接、每轮复核多少条 |
| `own_share` | 是否开启自有转存（**默认关闭**） |
| `own_batch` | 一轮最多转存几部，铺量时可临时调大 |
| `own_quality` | 只接管哪一档，默认 `1080p` |
| `own_folder` | 夸克里的转存目录 |
| `own_script` / `own_guangya_script` | 两个转存脚本的绝对路径 |
| `octop_home` | Octop 数据目录，脚本靠它找 Cookie |
| `heat_floor` / `heat_min_rows` | 热度闸门；样本少于 `heat_min_rows` 时闸门不生效（冷启动保护） |
| `own_fallback_days` | 自有分享第几天开始重建，夸克分享实测约 30 天到期 |
| `quota_floor_bytes` | 网盘剩余低于此值（默认 1TB）进入配额压力模式 |

## 数据侧约定

`resources` 表里每部作品每个清晰度最多一行（`title_id + quality_key` 唯一）：

- `source`：`index` 第三方链接 / `own` 自有分享
- `own_state`：`candidate` / `owned` / `expired` / `retired`
- `fallback_share_url`：接管前的原始链接，退场或到期时回退用
- `own_expire_at`：自有分享的预计到期时间
- `quality_key`：`2160p` / `1080p` / `720p` 三档

`title_heat` 存热度：站内搜索量（`search_logs` 聚合）+ 新闻分 + 聚合命中数。
搜索量由云端 Worker 在每次 `/v1/search` 时写入，是这里最真实的热度信号。

## 治理规则

- **接管**：只看 1080p；短剧不接管；热度样本足够后，低于 `heat_floor` 的不接管。
- **到期**：`own_expire_at` 到期或链接验活失败 → 回退 `fallback_share_url`，标记 `expired`，下一轮重新转存。
- **退场**：非在播且热度 < 3，或任意状态热度 < 1 → 退出自有；网盘余量 < 1TB 时阈值抬到 5 分。
- **保护期**：刚接管 30 天内不因「冷」退场，7 天内不因配额退场，避免冷启动自杀。

## 注意

- 转存进的是**你自己**的网盘，占的是你的容量；夸克分享名义永久、实测约 30 天到期，所以有重建机制。
- 光鸭免费盘只有 2TB，别当主力；`gy_share.py` 走 `docker exec` 调 Octop 容器里的 CLI，需要跑代理的用户有 docker 权限。
- 只处理公开分享的**链接**，不下载、不存储影片文件；请仅用于个人学习交流。
- `agent.json` 含密钥，已被 `.gitignore` 排除，别提交。
