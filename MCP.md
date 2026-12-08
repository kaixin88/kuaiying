# 本地 AI 接入（MCP）

快影可以作为一个本地工具，交给 OpenClaw、Octop、Claude Code 等本机智能体调用。

一句话：**不用单独安装 MCP，快影本体已经内置。**

## 为什么要用它

让 AI 直接帮你操作快影，而不是每次都打开网页点：

- “看看我现在追剧保存到哪”
- “把下载目录改到 /vol2/影视”
- “把追剧默认保存位置改成 NAS 本地”
- “帮我搜一下某部剧，能下载就加到追剧”
- “看看最近有哪些下载失败的任务”

AI 通过本地 stdio MCP 调用快影的网页 API，不新增网络端口，也不会把网页密钥发到外网。

## 推荐：设置页一键生成

1. 打开快影网页：**设置 → AI 操控**；
2. 点 **启用 AI 操控 / 生成提示词**；
3. 复制生成的提示词，直接发给本机 AI。

生成的内容已经包含：

- 快影地址；
- 网页访问密钥；
- MCP 配置 JSON；
- “不需要单独安装”的说明；
- AI 可以使用的工具和操作规则。

如果 AI 客户端要求手动填写 MCP，复制同一页下方的 **MCP 配置 JSON** 即可。

## 手动配置

### 原生安装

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

路径按实际安装位置替换。密钥在快影的 `data/ui-token.txt` 里，也可以在网页设置页生成提示词时看到。

### Docker 安装

```json
{
  "mcpServers": {
    "kuaiying": {
      "command": "docker",
      "args": [
        "exec", "-i", "-e", "KUAIYING_DATA_DIR=/data",
        "kuaiying", "/app/.venv/bin/python", "kuaiying.py", "mcp"
      ]
    }
  }
}
```

容器名按 `compose.yaml` 默认是 `kuaiying`。MCP 进程会自动读取容器里的 `/data/ui-token.txt`，一般不用再传密钥。

## AI 能做什么

| 工具 | 用途 |
| --- | --- |
| `search` | 按剧名搜豆瓣和已授权网盘资源 |
| `add_subscription` | 加入追剧 |
| `list_subscriptions` | 查看追剧清单、进度和任务 |
| `list_jobs` | 查看下载、转存和清理任务 |
| `get_settings` | 读取当前设置、保存位置和下载目录 |
| `list_storage` | 查看当前可写磁盘和目录 |
| `update_settings` | 修改目录、默认保存位置、网盘、清晰度等 |
| `download_resource` | 把某条片源转存或下载到 NAS |

`update_settings` 和 `download_resource` 是写操作，AI 应先向用户确认；修改目录前应先调用 `list_storage`，确认路径存在且可写。

## 可以直接对 AI 说的话

- “先读取快影设置，告诉我追剧默认保存到哪里。”
- “把快影的 NAS 下载目录改到 `/vol2/影视`；先检查这个目录是否可写。”
- “把追剧默认保存位置改成 NAS 本地，但先告诉我当前设置。”
- “搜一下《逆徒》，有可用片源就加到追剧。”

## 安全边界

- 只使用 stdio，不新增监听端口；
- 只访问本机快影网页 API，不读取网盘 Cookie 文件内容；
- 网页密钥只在本机 MCP 配置和提示词里，不要发到公开群；
- 删除追剧、清理文件等破坏性操作没有暴露为工具；
- 不把 8765 端口直接映射到公网。

## 常见问题

**需要单独安装 MCP 包吗？**  
不需要。`kuaiying.py mcp` 随快影本体提供。

**AI 连不上快影？**  
确认快影网页正在运行、`KUAIYING_BASE_URL` 地址正确；Docker 场景确认容器名是 `kuaiying`，并且 `/data/ui-token.txt` 存在。

**AI 改了目录但下载失败？**  
目录可能没有写权限。先调用 `list_storage` 查看“可写”状态，再按设置页「检测可用磁盘」生成的命令授权。
