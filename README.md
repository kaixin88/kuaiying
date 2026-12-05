# 快影自动追剧（kuaiying）

装在自己 NAS 上的个人自动追剧工具。添加剧名后，它会从你配置的聚合搜索服务找片源、校验分享，再转存到你选择的网盘，并保存一份自己的分享链接。

**夸克、光鸭、百度可以任意勾选为来源；接收转存的网盘和清晰度也由你决定。** 支持 2160p / 4K、1080p、720p、Remux，可同时选择多档。

## 你会用到的功能

- 本地设置页：添加追剧、选择网盘和清晰度、扫码授权、查看自己的分享。
- 多服务补全：按顺序查询多个聚合搜索服务；没有结果或缺少所需清晰度时，自动尝试下一家。
- 转存前校验：过滤失效分享，减少空目录和无效转存。
- 自动续跑：按你设置的间隔检查追剧清单。
- 本地保存：配置、追剧清单、授权凭据、运行记录都在 NAS 本机。
- 文件由你掌握：移除追剧只删除本机记录，不会删除网盘文件。

## 网盘与授权

| 网盘 | 作为搜索来源 | 接收转存 | 扫码 | 账号登录 | Cookie |
| --- | --- | --- | --- | --- | --- |
| 夸克 | 支持 | 支持 | 支持 | 官方密码接口不稳定，建议扫码 | 支持 |
| 光鸭 | 支持 | 支持 | 支持 | 官方手机号验证码登录 | 不适用，官方使用访问令牌 |
| 百度 | 支持 | 支持 | 支持 | 支持账号密码；可能要求验证码或二次验证 | 支持，至少包含 `BDUSS` |

授权入口是统一的，但各网盘官方登录方式并不相同，不能把光鸭的手机号验证码说成账号密码。遇到图形验证码、短信或设备确认时，按官方提示完成；无法通过时改用扫码。

建议根据自己的账号容量、会员权限和使用习惯选择网盘。项目不对不同账号的容量或权益作统一假设。

## 快速开始

### 1. 准备环境

- Python 3.10+
- `install.sh` 会为光鸭自动准备项目私有 Node.js 20，不修改系统环境
- 一个或多个你可使用的 PanSou 兼容聚合搜索服务

不需要额外容器。光鸭客户端已随仓库放在 `nas/vendor/guangyapan/`。

```bash
git clone https://github.com/kaixin88/kuaiying.git
cd kuaiying/nas
chmod +x install.sh
./install.sh
```

### 2. 打开设置页

```bash
python3 kuaiying.py ui --host 0.0.0.0 --port 8765
```

终端会输出一条带 `key` 的完整网址。把 `<NAS地址>` 换成 NAS 的局域网地址，在手机或电脑浏览器打开。

设置页密钥随机生成并保存在 `data/ui-token.txt`。不要公开转发完整网址；不需要在路由器上开放端口。

在页面中依次完成：

1. 授权接收转存的网盘。
2. 勾选允许搜索的网盘来源，默认三个都可选。
3. 选择 2160p、1080p 等你真正需要的清晰度。
4. 填入聚合搜索服务地址，每行一个。
5. 添加剧名，点“立即运行一轮”。

转存成功后，自己的分享链接和提取码会显示在“我的自有分享”。

### 3. 后台自动运行

```bash
python3 kuaiying.py run --daemon
```

巡检间隔在设置页修改。也可以使用仓库的 systemd 样例：

```bash
sudo cp systemd/kuaiying-agent.service /etc/systemd/system/
sudo cp systemd/kuaiying-ui.service /etc/systemd/system/
# 如果项目不在 /opt/kuaiying，先修改两个 service 中的 WorkingDirectory
sudo systemctl daemon-reload
sudo systemctl enable --now kuaiying-agent kuaiying-ui
```

## 命令行也可以完成全部日常操作

```bash
# 授权：优先扫码
python3 kuaiying.py login quark --method qr
python3 kuaiying.py login baidu --method qr
python3 kuaiying.py login guangya --method qr

# Cookie 输入默认不回显
python3 kuaiying.py login quark --method cookie
python3 kuaiying.py login baidu --method cookie

# 百度账号密码登录；密码不保存，遇验证码时按提示输入
python3 kuaiying.py login baidu --method password

# 光鸭官方手机号验证码登录：需要 NAS 本机桌面
python3 kuaiying.py login guangya --method sms

# 检查授权是否仍可用
python3 kuaiying.py auth-status

# 添加、查看、搜索和运行
python3 kuaiying.py add "剧名" --qualities 2160p,1080p --drive quark
python3 kuaiying.py list
python3 kuaiying.py search "剧名"
python3 kuaiying.py run --once
python3 kuaiying.py shares

# 手动转存一条链接
python3 kuaiying.py save "分享链接" --title "剧名 1080p" --passcode "提取码" --drive baidu

# 移除本机追剧记录，不删除网盘文件
python3 kuaiying.py remove 1
```

远程终端没有图片显示能力时，扫码请使用设置页；二维码会直接显示在浏览器里。

## 聚合搜索服务怎么填

最简单的情况是每行填写服务根地址：

```text
http://192.168.1.10:8888
http://192.168.1.20:9999
```

程序请求其 `/api/search`，并识别 PanSou 风格的 `merged_by_type` 返回结构。也支持完整的自定义地址，用 `{query}` 表示搜索词：

```text
http://192.168.1.10:8888/api/search?kw={query}
```

如需请求头或 Bearer Token，可直接编辑 `config.json`：

```json
{
  "name": "我的聚合服务",
  "url": "http://192.168.1.10:8888",
  "token": "本机服务令牌"
}
```

把它放进 `search_services` 数组即可。某一家超时或报错不会阻断后续服务。

## 配置项

`config.json` 只保留普通用户需要的设置：

| 字段 | 含义 |
| --- | --- |
| `source_drives` | 允许接收哪些来源的分享：`quark`、`guangya`、`baidu` |
| `target_drive` | 转存到自己的哪个网盘 |
| `qualities` | 要保存的一档或多档清晰度 |
| `search_services` | 聚合搜索服务列表 |
| `save_root` | 网盘保存目录，默认 `/快影自动追剧` |
| `interval_minutes` | 自动运行间隔 |
| `verify_links` | 转存前是否校验分享 |
| `verify_sample` | 每轮最多复核多少条本机旧链接 |

每部剧也可以用 `add --qualities ... --drive ...` 单独覆盖清晰度和接收网盘。

## 数据与安全

- `data/auth/cookies.json`：夸克、百度 Cookie。
- `data/auth/guangya-*`：光鸭官方客户端的授权状态。
- `data/kuaiying.db`：本机追剧、片源、自有分享和运行记录。
- `data/ui-token.txt`：本机设置页密钥。
- `config.json`：你的检索与保存偏好。

这些文件已被 `.gitignore` 排除，不要分享或提交。密码登录时，账号密码只用于当次官方登录请求，程序只保存登录后取得的 Cookie，不保存密码。

请定期备份 `config.json` 和 `data/`。如果怀疑 Cookie 泄露，在网盘官方页面退出对应设备，再执行 `logout` 并重新授权。

## 常见问题

**某家搜索不到怎么办？** 在设置页多填几家服务。程序会依次补全，不会因第一家无结果就直接结束。

**为什么选了 2160p 却可能同时保存 1080p？** 只有同时勾选两档才会都保存；只保留 2160p 即可。

**移除追剧会删网盘里的文件吗？** 不会。只移除本机记录，网盘文件仍由你自行管理。

**百度密码登录要求验证码怎么办？** 按命令行提示输入；若要求手机或邮箱二次验证，直接改用扫码更方便。

**光鸭为什么不能粘贴 Cookie？** 光鸭官方客户端使用访问令牌，扫码或手机号登录后由客户端自动保存和刷新，不需要手工提取 Cookie。

**网盘接口报错怎么办？** 先执行 `auth-status` 检查授权，再查看设置页底部运行记录。网页接口可能随官方改版调整，原始错误会保留用于排查。

## 文件结构

```text
nas/
├── kuaiying.py          # 用户命令行入口
├── web.py               # 本机设置与授权页
├── core.py              # 本地追剧、聚合搜索、校验和转存流程
├── auth.py              # 统一授权入口
├── qshare.py            # 夸克转存与分享
├── gy_share.py          # 光鸭转存与分享
├── baidu_share.py       # 百度转存与分享
├── drives/              # 夸克客户端
├── vendor/guangyapan/   # 光鸭客户端
└── systemd/             # 可选后台服务样例
```
