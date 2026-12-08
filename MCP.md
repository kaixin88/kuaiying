# 本地智能体接入（MCP）

快影提供一个 **stdio MCP 服务**，供本机安装的 OpenClaw、Octop、Claude Code 等智能体调用。它不监听新端口，不把网页 API 暴露到外网；MCP 进程和快影网页通过本机回环地址通信。

**不需要单独安装 MCP。** 安装快影后，`kuaiying.py mcp` 已经随程序提供；网页「设置 → AI 操控」可以直接生成提示词和 MCP 配置。

## 启动方式

原生安装：

```bash
cd /vol1/1000/apps/kuaiying/nas
.venv/bin/python kuaiying.py mcp
```

Docker 安装：

```bash
docker exec -i -e KUAIYING_DATA_DIR=/data \
  kuaiying /app/.venv/bin/python kuaiying.py mcp
```

MCP 默认连接 `http://127.0.0.1:8765`，读取本机 `data/ui-token.txt`。如果快影跑在其他地址，设置：

```bash
KUAIYING_BASE_URL=http://192.168.5.3:8765 \
KUAIYING_KEY='网页访问密钥' \
.venv/bin/python kuaiying.py mcp
```

## 通用 MCP 配置

原生安装示例：

```json
{
  "mcpServers": {
    "kuaiying": {
      "command": "/vol1/1000/apps/kuaiying/nas/.venv/bin/python",
      "args": ["/vol1/1000/apps/kuaiying/nas/kuaiying.py", "mcp"],
      "env": {
        "KUAIYING_BASE_URL": "http://127.0.0.1:8765",
        "KUAIYING_KEY": "网页访问密钥"
      }
    }
  }
}
```

Docker 安装示例：

```json
{
  "mcpServers": {
    "kuaiying": {
      "command": "docker",
      "args": ["exec", "-i", "-e", "KUAIYING_DATA_DIR=/data", "kuaiying",
               "/app/.venv/bin/python", "kuaiying.py", "mcp"]
    }
  }
}
```

客户端如果要求 `command/args/env` 以外的格式，按它的 MCP 配置文档填同一个可执行文件和参数即可。不要把 8765 端口映射到公网；令牌等同于账号密码。

## 可用工具

- `search`：按剧名搜豆瓣和已授权网盘的片源，返回可用于下载的资源 `id`
- `list_subscriptions`：查看追剧清单、进度和最近任务
- `add_subscription`：按剧名加入追剧
- `list_jobs`：查看转存、下载和清理任务
- `get_settings`：读取当前设置、默认保存位置和下载目录
- `list_storage`：查看当前可见的磁盘/目录以及是否可写
- `update_settings`：修改目录、默认保存位置、网盘和追剧间隔；写操作，执行前应先让用户确认
- `download_resource`：把搜索结果转存或下载到 NAS；写操作，执行前应先让用户确认

## 安全边界

- 只使用 stdio，不新增监听端口
- `KUAIYING_KEY` 只存在 MCP 客户端配置里，不写入日志
- MCP 只调用现有本地 API，不读取 Cookie 文件内容
- 删除追剧、清理文件等破坏性操作没有暴露为工具；下载/转存保留用户确认
