# 快影自动追剧 · kuaiying

装在自己 NAS 上的一套自动追剧服务：帮你**聚合搜索**片源、**校验**链接是否还能打开、
按**清晰度分档**去重，并把其中 1080p 的资源**转存进你自己的网盘**，生成一份**你自己的分享链接**。
冷掉的剧自动退出、过期的分享自动重建，不用你盯着。

云端索引站（前台搜索页）是另一套服务，本仓库只提供 **NAS 端**的部署代码。

## 支持哪些网盘

| 网盘 | 转存到自有 | 说明 |
| --- | --- | --- |
| 夸克 | ✅ | 推荐，秒传快、容量大 |
| 百度 | ✅ | 需要网页版 Cookie（BDUSS + STOKEN） |
| 光鸭 | 可选 | 需本机装有光鸭 CLI 并已登录；不装就跳过 |

一个账号只接一种盘也能跑，多盘会按配置顺序逐个尝试。

## 功能

- **聚合搜索**：把多个公开资源来源汇总去重，同一部剧只保留有效候选，标题里只有剧名、没有实际内容的裸链接会被丢掉。
- **链接校验**：每轮抽检一批链接，打不开的立刻标失效并从索引里下线，站点上不会再出现死链。
- **清晰度分档**：每部作品最多三档（2160p / 1080p / 720p），每档只留一条最优；同一档出现新链接时按「集数覆盖更全 → 夸克优先 → 旧链失效 → 带明确清晰度 → 自有优先」的次序决定换不换。
- **追剧更新**：新链接覆盖的集数比旧的多，才整行替换；覆盖不全的一律丢弃，不会把「更新到 12 集」的链接盖掉「全 24 集」的。
- **自有转存**：只接管 1080p 这一档，转进你自己的网盘后重新生成分享，索引里指向你自己的链接；原第三方链接会留作兜底，哪天自有链接废了自动切回去。
- **自动续期**：自有分享到期或被判定失效，回退原链接、标记待重建，下一轮重新转存。
- **退场治理**：热度低的剧退出自有（不再占你空间），刚接管的有保护期；网盘剩余低于阈值时进入清理模式，从最冷的开始退。
- **搜索热度**：站点每次真实搜索都会被记录，谁被搜得多谁先被转存，比自己拍脑袋选片准。

## 安装

前提：NAS 上有 `python3`（3.9+）和 `httpx`（`pip install httpx`）。不需要 Docker。

```bash
# 1. 放代码
sudo mkdir -p /vol1/1000/apps/kuaiying
sudo cp -r nas/* /vol1/1000/apps/kuaiying/
cd /vol1/1000/apps/kuaiying

# 2. 配置
cp agent.example.json agent.json
vi agent.json      # 填 supabase_key / node_token / quark_cookie
chmod 600 agent.json

# 3. 探一下登录态
QUARK_COOKIE=$(python3 -c "import json;print(json.load(open('agent.json'))['quark_cookie'])") \
  python3 qshare.py --probe          # 输出 {"ok": true, "user": "..."} 就对了

# 4. 手动跑一轮
python3 nss_agent.py --once

# 5. 交给 systemd，每小时一轮
sudo cp systemd/kuaiying-agent.service systemd/kuaiying-agent.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kuaiying-agent.timer
```

只想铺量、不想重查片源时用 `python3 nss_agent.py --once --own-only`。

## 拿 Cookie

**夸克**：浏览器登录 [pan.quark.cn](https://pan.quark.cn)，开发者工具 → Network → 任意请求的
`Cookie` 请求头整段复制，填进 `agent.json` 的 `quark_cookie`。

**百度**：浏览器登录 [pan.baidu.com](https://pan.baidu.com)，同上复制 Cookie，填进 `baidu_cookie`。
百度接口随网页改版会变，报错会把服务端 `errno` 原样带回来，方便判断是提取码错还是接口变了。

Cookie 等同账号权限，`agent.json` 已写进 `.gitignore`，权限记得 600，别外传。

## 配置项

| 键 | 说明 |
| --- | --- |
| `supabase_url` / `supabase_key` | 索引库地址与 service key |
| `node_token` | 推送资源时给云端节点用的令牌 |
| `quark_cookie` / `baidu_cookie` | 各网盘网页 Cookie |
| `providers` | 只收哪些来源，默认 `["quark","guangya"]`，可加 `"baidu"` |
| `own_share` | 是否开启自有转存，默认 `false` |
| `own_pans` | 允许接管自有的网盘列表，默认 `["quark","baidu"]` |
| `own_batch` | 一轮最多转存几部，铺量时可临时调大 |
| `own_quality` | 只接管哪一档，默认 `1080p` |
| `max_titles` | 一轮最多巡检多少部作品 |
| `verify` / `verify_batch` | 是否校验链接、每轮校验多少条 |
| `heat_floor` / `heat_min_rows` | 热度闸门；样本不足时闸门不生效，避免冷启动误伤 |
| `quota_floor_bytes` | 剩余空间低于此值进入清理模式，默认 1TB |
| `own_fallback_days` | 自有分享第几天开始重建 |

## 常见问题

**会不会占满我的网盘？**
只接管 1080p，且每部只留一条。剩余空间低于 `quota_floor_bytes` 时自动从热度最低的开始退，
退的时候换回第三方链接，页面上不会因此少内容。

**为什么只存 1080p？**
1080p 覆盖最广、体积可控、几乎每部都有；2160p 保留原链接不占你的盘，需要时点原链接即可。

**多久更新一次？**
默认每小时一轮。一轮里先治理（续期/退场）、再转存、最后巡检新增片源，单轮几分钟到十几分钟。

**链接失效了怎么办？**
每轮抽检，失效标 `dead` 并从站点下线；自有链接失效则回退原链接、排队重建。

**能只跑一部分片子吗？**
可以，`providers` 与 `own_pans` 控制来源与承接盘，`own_quality` 控制档位，`--own-only` 控制环节。

## 说明

本工具只汇总与转存**公开分享的链接**，不下载、不存储影片文件，也不绕过任何平台限制。
请仅用于个人学习交流，资源版权归原权利人所有；如有侵权请联系站点删除。
