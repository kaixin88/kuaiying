<div align="center">

<img src="fnos/package/ICON_256.PNG" width="104" alt="快影自动追剧" />

<h1>快影自动追剧 · KuaiyingAuto</h1>

<p><strong>装在 NAS 上的影视聚合搜索与自动追剧助手。</strong><br />
豆瓣找片，多网盘聚合，转存、下载、定时巡检一个网页全搞定。<br />
免客户端，数据与密钥都留在 NAS 本机。</p>

<p>
  <a href="https://github.com/kaixin88/kuaiying/releases"><img src="https://img.shields.io/github/v/release/kaixin88/kuaiying?style=flat-square&label=release&color=2ea44f" alt="release"></a>
  <a href="https://github.com/kaixin88/kuaiying/stargazers"><img src="https://img.shields.io/github/stars/kaixin88/kuaiying?style=flat-square&label=stars" alt="stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-black?style=flat-square" alt="license"></a>
  <img src="https://img.shields.io/badge/fnOS-1.2.0%2B-111111?style=flat-square" alt="fnOS">
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/Linux-native-FCC624?style=flat-square&logo=linux&logoColor=black" alt="Linux">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python">
</p>

<p><sub>支持网盘：夸克网盘 · 百度网盘 · 光鸭云盘　｜　支持安装：飞牛 fnOS 原生 · Docker Compose（群晖 / 威联通 / Linux NAS） · Linux 原生</sub></p>

<p>感谢 <a href="https://github.com/fish2018/pansou">Pansou</a> 提供的开源聚合搜索能力。</p>

<p>
  <a href="#你能用它做什么">功能</a> ·
  <a href="#3-分钟安装">安装</a> ·
  <a href="#第一次打开只做-3-件事">第一次打开</a> ·
  <a href="#日常使用">日常使用</a> ·
  <a href="#保存位置与多盘-nas">存储</a> ·
  <a href="#本地-ai-操控可选">AI 操控</a> ·
  <a href="#常见问题">FAQ</a> ·
  <a href="MCP.md">MCP 文档</a> ·
  <a href="https://github.com/kaixin88/kuaiying/releases">更新日志</a>
</p>

</div>

## 你能用它做什么

| 功能 | 说明 |
| --- | --- |
| 搜剧 | 左边豆瓣影片和评分，右边已授权网盘的资源；确认失效的不展示，慢链接标「未验活」 |
| 追剧 | 点「＋追剧」后，后台按你的清晰度和网盘自动找新集 |
| 转存 | 把资源保存到自己的夸克、百度或光鸭网盘 |
| 下载到 NAS | 先转存到自己的网盘，再下载到 NAS；任务页显示进度和校验结果，支持单任务取消 |
| 删除任务 | 每个已结束的任务可以选仅删云端、仅删本地或全部删除；不确定文件在哪就选全部 |
| 多盘保存 | 下载目录可以选 `/vol1`、`/vol2` 等不同盘，也可以选子目录 |
| 本地 AI | 本机 OpenClaw、Octop、Claude Code 等可以直接读设置、改目录、加追剧 |

> **网盘支持**：夸克、百度用扫码或 Cookie 授权（百度只支持扫码与 Cookie，官方账号密码登录会被验证码/绑定手机拦截，已移除）；光鸭需要 NAS 上有 Node.js 20+，用官方客户端扫码。三个盘都能当接收盘；光鸭暂不支持删除云端文件，需要去客户端手动删。

## 3 分钟安装

### 飞牛 fnOS 应用（原生推荐）

适用于飞牛 fnOS 1.2.0 及以上系统。

1. 在 [Releases](https://github.com/kaixin88/kuaiying/releases) 下载最新的 `KuaiyingAuto.fpk`；
2. 打开飞牛「应用中心 → 手动安装」，上传 `.fpk` 即可安装或覆盖升级；
3. 也可以在 SSH 终端用飞牛应用中心 CLI 安装/覆盖升级（注意子命令是 `install-fpk`，不是 `install`）：

```bash
sudo appcenter-cli install-fpk /path/to/KuaiyingAuto.fpk
```

4. 第三方 FnDepot 用户可在 FnDepot 中添加源 `https://github.com/kaixin88/FnDepot`，然后安装或更新。

飞牛应用版按需启动 Node：未授权光鸭不会启动 Node，点光鸭授权时才检测版本，缺失会提示到应用中心安装 Node.js。

### Docker / Linux NAS（推荐）

适用于任何支持 Docker Compose v2 的 Linux NAS（群晖、威联通、绿联、极空间、TrueNAS、Unraid、OMV 等）或 Linux 主机。会同时启动网页、自动追剧后台和内置 Pansou。

#### 一键脚本（SSH）

一条命令拉取项目并启动：

```bash
curl -fsSL https://raw.githubusercontent.com/kaixin88/kuaiying/main/install.sh -o /tmp/kuaiying-install.sh
bash /tmp/kuaiying-install.sh
```

也可以先克隆再执行：

```bash
git clone https://github.com/kaixin88/kuaiying.git
cd kuaiying
./install.sh docker
```

安装完成后，终端会打印一条带访问密钥的网址。把网址里的 `127.0.0.1` 换成 NAS 的局域网地址，在手机或电脑浏览器打开。

默认数据在 `./data`，下载目录在 `./downloads`。首次构建需要下载 Python、Node 和 Pansou 镜像，时间取决于网络。

#### Docker Compose 示例

要在 NAS 图形界面里部署，可以直接用下面的 Compose（与仓库根目录的 `compose.yaml` 等价）。容器会从 `build.context` 指向的目录构建，因此需要 `Dockerfile`、`nas/` 等源码文件在那个目录里。

```yaml
name: kuaiying

x-kuaiying-base: &kuaiying-base
  image: kuaiying:local
  restart: unless-stopped
  stop_grace_period: 30s
  user: "${PUID:-1000}:${PGID:-1000}"
  environment:
    TZ: "${TZ:-Asia/Shanghai}"
    KUAIYING_HOME: /data
    KUAIYING_DATA_DIR: /data
    KUAIYING_CONFIG_FILE: /data/config.json
    KUAIYING_INTERNAL_SEARCH_SERVICES: "${PANSOU_URL:-http://pansou:8888}"
    KUAIYING_DOWNLOAD_ROOT: /downloads
    KUAIYING_ALLOWED_DOWNLOAD_BASES: /downloads

services:
  kuaiying:
    <<: *kuaiying-base
    build:
      context: .
      dockerfile: Dockerfile
      args:
        PIP_INDEX_URL: "${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
    container_name: kuaiying
    command: ["/app/.venv/bin/python", "kuaiying.py", "ui", "--host", "0.0.0.0", "--port", "8765"]
    ports:
      - "${KUAIYING_BIND:-0.0.0.0}:${KUAIYING_PORT:-8765}:8765"
    volumes:
      - ./data:/data
      - ./downloads:/downloads
    depends_on:
      - pansou

  kuaiying-agent:
    <<: *kuaiying-base
    container_name: kuaiying-agent
    command: ["sh", "-c", "/app/.venv/bin/python kuaiying.py init && exec /app/.venv/bin/python kuaiying.py run --daemon"]
    volumes:
      - ./data:/data
      - ./downloads:/downloads
    depends_on:
      kuaiying:
        condition: service_healthy

  pansou:
    image: ghcr.io/fish2018/pansou:latest
    container_name: kuaiying-pansou
    restart: unless-stopped
    environment:
      TZ: "${TZ:-Asia/Shanghai}"
      ENABLED_PLUGINS: "${PANSOU_PLUGINS:-diduan,libvio,lou1,susu,aipan,duoduo,dyyjpro,erxiaopan,huban,meitizy,miosou,muou,quarkres,ikantv,kkv,leso,melost,xiaoyu,xiaozhang,yingso,yunso,zxzj,u3c3}"
      CHANNELS: "${PANSOU_CHANNELS:-tgsearchers7}"
      CACHE_ENABLED: "true"
      CACHE_PATH: /app/cache
    volumes:
      - pansou-cache:/app/cache

volumes:
  pansou-cache:
```

- `user: "${PUID:-1000}:${PGID:-1000}"`：填有权限读写 `data` 和下载目录的用户 UID:GID；没有 `.env` 时默认 `1000:1000`。SSH 里执行 `id 用户名` 查看，群晖首个管理员常见 `1026:100`。
- 下载目录：容器内固定是 `/downloads`，改 volumes 的宿主路径即可换盘。
- 访问密钥：首次启动后写入项目目录的 `data/ui-token.txt`，用 File Station 打开复制；地址是 `http://NAS_IP:8765/?key=密钥`。
- 如果 NAS 启用了防火墙，放行 TCP 8765。

#### 群晖 Container Manager

1. 套件中心安装 **Container Manager**（DSM 7.2+）。
2. 在 File Station 的 `docker` 共享文件夹下新建 `kuaiying`（实际路径一般是 `/volume1/docker/kuaiying`）。把仓库源码放进去：GitHub 下载 zip 上传解压，或 SSH 执行 `git clone https://github.com/kaixin88/kuaiying.git /volume1/docker/kuaiying`。确保目录里有 `Dockerfile`、`nas/`、`compose.yaml`。
3. 打开 Container Manager → **项目** → **新增**：
   - 项目名填 `kuaiying`，路径选择刚才的 `docker/kuaiying`；
   - 来源选 **创建 docker-compose.yml**，把上面的 Compose 示例粘贴进去；
   - 把 `user:` 一行改成你的 UID:GID（如 `"1026:100"`）；要下载到别的共享文件夹，把 `./downloads:/downloads` 改成 `/volume1/影视/快影下载:/downloads`（宿主路径按实际修改，容器内 `/downloads` 不变）。
4. 保存后在项目页面对 `kuaiying` 点 **操作 → 构建**（首次会构建镜像并拉取 Pansou，需几分钟），再点 **操作 → 启动**。
5. 在 File Station 打开 `/volume1/docker/kuaiying/data/ui-token.txt` 复制密钥，浏览器访问 `http://群晖IP:8765/?key=密钥`。
6. 以后更新：SSH 到 `/volume1/docker/kuaiying` 执行 `git pull`，再在 Container Manager 里点 **构建 → 启动**；当初用 zip 覆盖安装的，重新上传覆盖源码后再做同样操作（保留 `data`、`downloads`）。

#### 威联通 Container Station

Container Station 3.x（QTS 5.1+）使用 Docker Compose V2。QNAP 的 `Container` 共享文件夹常见路径是 `/share/Container`，以下按这个路径写。

**图形界面（应用程序）：**

1. App Center 安装 **Container Station**。
2. 在 File Station 的 `Container` 共享文件夹下新建 `kuaiying`（SSH 路径通常是 `/share/Container/kuaiying`），把仓库源码放进去（zip 上传解压或 SSH `git clone`）。
3. 打开 Container Station → **应用程序 → 创建**，应用名称填 `kuaiying`，粘贴上面的 Compose 示例，并把三处改成绝对路径：
   - `build.context: /share/Container/kuaiying`
   - `- /share/Container/kuaiying/data:/data`
   - `- /share/Container/kuaiying/downloads:/downloads`（要下载到别的共享盘就改这里）
   同时把 `user:` 改成你的 UID:GID（SSH 执行 `id 用户名` 查看）。
4. 点 **验证（Validate）** → **创建**，等待构建和启动。
5. 在 File Station 打开 `Container/kuaiying/data/ui-token.txt` 复制密钥，访问 `http://QNAP_IP:8765/?key=密钥`。防火墙需放行 TCP 8765。
6. 以后更新：SSH 进入 `/share/Container/kuaiying` 执行 `git pull && docker compose up -d --build`。

**SSH 方式（图形界面报找不到 Dockerfile 或构建失败时用这个）：** Container Station 个别版本对 Compose 的 `build` 支持不一致，直接 SSH 登录 QNAP 执行：

```bash
cd /share/Container
git clone https://github.com/kaixin88/kuaiying.git
cd kuaiying
./install.sh docker
```

脚本会自动用 `docker compose` 构建并启动，完成后打印访问网址；提示权限不足时在命令前加 `sudo`。

### Linux 原生（不用 Docker）

需要 Python 3.10+：

```bash
git clone https://github.com/kaixin88/kuaiying.git
cd kuaiying
./install.sh native
```

脚本会创建虚拟环境、初始化配置，并在支持的环境里安装 `systemd --user` 服务。没有 systemd 时会打印手动启动命令。

Node.js 20+ 只有使用光鸭网盘时才需要，默认不下载、不启动；不用光鸭只装 Python 即可。需要光鸭时再执行：

```bash
INSTALL_GUANGYA=1 ./install.sh native
```

如果本机没有 Pansou，或已经有自己的 Pansou：

```bash
PANSOU_URL=http://192.168.1.10:8888 ./install.sh native
```

## 第一次打开：只做 3 件事

打开终端打印的网址，进入「设置」：

1. **网盘授权**：扫码授权你要用的夸克、百度或光鸭。只有已授权的网盘会参与资源搜索。
2. **搜索与下载 → 清晰度**：默认 `1080p`（推荐，速度快体积适中），需要 4K / Remux 可自行勾选；勾选只作优先排序：优先用勾选的清晰度，实在没有时自动改用其他清晰度（4K/Remux 未勾选时只是排在后面）；体积上优先 2GB 以内（剧集按单集）的片源，只有更大的也会照常下载。
3. **搜索与下载 → 自动追剧默认保存位置**：
   - **云端网盘**：只转存到网盘，默认值。
   - **NAS 本地**：先转存到网盘，再自动下载到「NAS 下载目录」。

保存设置后就可以去「搜剧」了。

## 日常使用

### 搜一部片

在「搜剧」输入片名。结果分成两栏：

- **豆瓣影片**：点「＋追剧」加入关注清单。
- **可用资源**：整张卡可以打开原分享；也可以直接「转存」或「下载到 NAS」。

如果豆瓣没有完全匹配的剧，列表第一位会出现一个关键词卡，小字标注「豆瓣无该剧」，可以按关键词直接找片源或追剧。

### 追一部剧

「我的追剧」会显示每部剧的进度：

- `追剧中 12/30`、`全集 30` 这样的状态；
- 「网盘端 24 集」和「本地 0 集」分别统计实际扫到的文件；
- 点卡片可以按集查看网盘端和 NAS 本地的文件、大小和路径。

自动追剧默认按设置里的「巡检间隔」检查，有新集就补；同一集不会重复入库。

为避免整点请求扎堆、也避免凌晨白跑被风控，两项目默认开启、可在「设置 → 自动追剧」调整：

- **夜间免打扰**：默认 0–7 点不自动巡检（起止小时可改，支持跨零点），刚添加追剧时的立即检查不受影响；
- **随机分钟巡检**：每台 NAS 在 0–59 里固定抽一个分钟，小时级巡检落在该分钟（如每小时第 37 分），不再整点触发。

### 下载到 NAS

「下载到 NAS」的真实链路是：

**外部分享 → 自己的网盘 → NAS 本地**

不是绕过网盘直接从别人分享下载。任务页会显示当前文件、已下载大小和进度。夸克和百度下载会核对文件集合、大小及可用的远端校验和，并保存本地校验清单；长文件名和大小写冲突会分配不同名称。

如果开启「下载后清理本次转存」，只会清理本次任务新建的临时网盘目录；清理前逐文件复核本地清单，文件缺失、大小或内容改变时保留云端。普通转存不受这个开关影响。

网页与后台下载共用一个跨进程队列。服务重启后，失联任务会显示「执行已中断」，可以在任务卡上点「重试任务」；自动追剧也会在后续巡检中重新补集。下载完成会自动更新入库进度，无需打开详情页。

### 删除已下载或已转存的文件

「下载与转存」里每个已结束的任务右下角有「删除」，点开后可以选：

- **仅删除云端**：删掉网盘里这部剧的目录；
- **仅删除本地**：删掉 NAS 上这部剧的下载目录；
- **全部删除**：两边都尝试，找不到的那边自动跳过。

进行中的任务支持在卡片或详情里点「取消任务」（自动中断分片连接并清理该任务的 `.part` 临时分片；若开启了下载后自动清理，还会同步回收临时网盘目录），取消或结束后才能删除文件；删除任务默认只清理当前任务对应的云端/本地路径，不影响同剧其它任务的文件。删除失败会保留任务以便重试。还在追剧的内容删除导致缺集后，下次巡检会自动补齐，不想自动补回就先移除追剧。

## 保存位置与多盘 NAS

### 云端还是 NAS 本地

在「设置 → 搜索与下载」里选「自动追剧默认保存位置」：

| 选项 | 追剧时会做什么 |
| --- | --- |
| 云端网盘 | 只转存到「网盘保存目录」，不自动下载 |
| NAS 本地 | 先转存到网盘，再下载到「NAS 下载目录」 |

手动点「下载到 NAS」不受这个开关限制，仍然会下载到 NAS。

### 修改下载目录（找不到目录 / 提示没有权限时看这里）

「NAS 下载目录」下方新增了「下载目录怎么改？」说明区，三步即可：

1. 点「检测当前可用目录」，标「可写」的目录点一下就会填进输入框，保存即可（默认目录开箱可用，无需任何设置）。
2. 想放到别的盘 / 别的文件夹（例如 `/vol2/影视/快影下载`）：复制页面上的「授权命令」，**只改第一行 `TARGET=` 的路径**，粘贴到 NAS 的 SSH 里执行一次；然后回到设置页点「检测当前可用目录」，这个目录会出现在列表里，点它填入后保存。
3. 飞牛 fnOS 应用版：也可以在「应用中心 → 快影自动追剧 → 应用设置 → 授权目录」里添加该文件夹（本版起已开启该入口），添加后重启一次应用，再回来保存这个路径。

授权命令长这样（`999:991` 是当前应用运行账号的 UID:GID，页面会自动填好）：

```bash
# 把下面第一行 TARGET 改成你想要的目录（目录不存在会自动创建；重复执行没影响）
TARGET='/vol2/影视/快影下载'
sudo mkdir -p "$TARGET"
sudo chown -R 999:991 "$TARGET"
sudo chmod -R u+rwX,g+rwX "$TARGET"
sudo mkdir -p "$(dirname '/vol1/@appdata/KuaiyingAuto/data/allowed-download-bases.txt')"
grep -qxF "$TARGET" '/vol1/@appdata/KuaiyingAuto/data/allowed-download-bases.txt' 2>/dev/null || echo "$TARGET" | sudo tee -a '/vol1/@appdata/KuaiyingAuto/data/allowed-download-bases.txt' >/dev/null
echo "已授权：$TARGET（回到快影设置页，点「检测当前可用目录」即可看到它，选中后保存）"
```

它做三件事：建目录、把目录属主改成快影的运行账号并给读写权限、把目录登记到快影的允许列表（`data/allowed-download-bases.txt`，一行一个）。执行一次即可，重复执行无副作用。

设置页会实时显示「✓ 下载目录可用」或「✗ 下载目录现在写不进去：原因」。保存时若目录不允许或不可写，会直接告诉你怎么办，并自动滚动到授权命令处。

原生安装时，也可以用环境变量 `KUAIYING_ALLOWED_DOWNLOAD_BASES` 声明允许访问的挂载盘根路径（多个路径用 `:` 分隔）。

Docker 安装的容器默认只挂载 `./downloads`，看不到其他盘或目录。要换盘，把 `compose.yaml`（或群晖 Container Manager 项目 / 威联通 Container Station 应用程序里对应的 Compose 配置）的下载目录改成宿主机目标路径，容器内仍是 `/downloads`：

```yaml
volumes:
  - /vol2/影视:/downloads
```

改完执行 `docker compose up -d`；群晖在项目页点「构建 → 启动」，威联通重新应用该应用程序。宿主机目录属主要和 `PUID:PGID`（图形界面示例里是 `user:`）一致。

不建议直接 `chmod 777` 整块盘；只授权真正要用的目录最安全。

## 本地 AI 操控（可选）

不需要单独安装 MCP。快影已经内置本地 stdio MCP，供本机的 OpenClaw、Octop、Claude Code 等智能体调用，不开放新端口。

用法：

1. 打开「设置 → AI 操控」；
2. 点「启用 AI 操控 / 生成提示词」；
3. 复制生成的提示词，发给你的本机 AI。

提示词里已经包含本机地址、网页密钥、安装说明和可用工具。AI 可以通过 `get_settings` 读取设置，通过 `list_storage` 查看磁盘，通过 `update_settings` 修改下载目录、网盘和追剧保存位置。

详细配置和安全边界见 [MCP.md](MCP.md)。

## 设置项速查

| 设置 | 作用 |
| --- | --- |
| 搜索范围 | 自动使用已授权网盘；未授权的不搜、不展示 |
| 清晰度 | 2160p、1080p、720p、Remux，可多选 |
| 接收转存的网盘 | 夸克、光鸭或百度 |
| 网盘保存目录 | 普通转存和自动追剧的网盘位置，默认 `/快影自动追剧` |
| 追剧默认保存位置 | 云端只转存；NAS 本地转存后下载 |
| NAS 下载目录 | 手动下载和「NAS 本地」追剧的保存目录 |
| 下载后清理 | 下载任务的默认清理行为 |
| 巡检间隔 | 自动追剧多久检查一次 |
| 夜间免打扰 | 默认开启，0–7 点不自动巡检；可改起止小时或关闭 |
| 随机分钟巡检 | 默认开启，每台 NAS 固定一个 0–59 的巡检分钟，避开整点；可改或关闭 |
| AI 清洗 | 可选；不填接口和 Key 就不启用 |
| 本地清理 | 扫描并清理残留分片、同集重复文件 |

AI 推断的集号仅作建议，不参与自动删除或已拥有集数统计；字幕、NFO、海报等媒体附件会保留。清残留只回收有快影标记、已失效且内部文件均过期的临时目录。

## 常见问题

**搜不到片源？**  
先去「网盘授权」确认至少授权了一个网盘；再看设置里的清晰度是否选得太高。豆瓣影片能搜到但资源为空，通常是片源站暂时没有结果。

**下载失败或目录不存在？**  
在「NAS 下载目录」下面点「检测可用磁盘」，确认目录可写；原生安装按上面的 `chown` 命令授权，Docker 安装检查 `compose.yaml` 的挂载和 `PUID:PGID`。

**Docker 里为什么看不到 `/vol2`？**  
容器只看到已挂载的目录。默认只有 `./downloads`，需要按上面的方法改挂载后重启。

**MCP 要单独安装吗？**  
不用。MCP 随快影本体提供；在「设置 → AI 操控」生成提示词即可。

**换网盘账号后旧文件会跟过来吗？**  
不会。旧账号网盘里的文件不会自动搬到新账号，需要先在旧账号转存或下载。

**不想用 AI 可以吗？**  
可以。AI 清洗留空就不启用；本地 AI 操控只是可选项，不影响正常搜索、追剧和下载。

## 数据与安全

运行数据都在 NAS 本机：

- `config.json`：个人设置；
- `data/auth/`：网盘授权；
- `data/kuaiying.db`：追剧、片源和任务记录；
- `data/ui-token.txt`：网页访问密钥，文件权限为仅当前用户可读写；
- `downloads/`：默认下载目录。

不要公开带 `key` 的完整网址，也不要把网页端口直接映射到公网。建议定期备份 `config.json` 和 `data/`。

## 更多文档

- [MCP.md](MCP.md)：本地 AI 接入、工具列表和安全边界
- [nas/MAINTAIN.md](nas/MAINTAIN.md)：开发维护、数据模型和 API
- [LICENSE](LICENSE)：原创代码 MIT；第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

---

<div align="center">

<sub>本次验证使用临时数据库、临时文件和模拟网盘；Docker 与真实 NAS/网盘验收需在对应环境执行。CI 为全量测试，覆盖 Python 3.10/3.11/3.14 与 Docker 默认挂载烟测。</sub>

<sub>快影自动追剧 KuaiyingAuto · MIT License · <a href="https://github.com/kaixin88/kuaiying">GitHub</a></sub>

</div>