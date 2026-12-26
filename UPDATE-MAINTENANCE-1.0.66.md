# 快影自动追剧 1.0.66 更新说明

版本：`1.0.66`
更新日期：`2026-12-26`
安装包：`dist/KuaiyingAuto.fpk`（已签名，SHA256 `20535755FB2B2AA637D64398A48618176CD7ADC62BEDDE01CAD5FE51DBC1A002`）

## 修复内容

1. **GitHub issue #2：夸克本地下载报 `Multiple cookies exist with name=web-grey-id`**
   - 原因：新版夸克设备指纹让 `web-grey-id` 同时存在于 `pan.quark.cn` 和 `.quark.cn` 两个域，`requests.get(cookies=httpx.Cookies)` 在转成 CookieJar 时同名冲突直接抛 `CookieConflict`。
   - 修复：`QuarkClient._download_cookies(url)` 按下载主机去重出普通 dict（完全相同主机 > 更具体子域 > 通用域），`_probe_download` / `_parallel_download` / `_single_download` 三处统一改传该 dict。
2. **GitHub issue #2：光鸭授权成功后仍显示未授权**
   - 原因：光鸭官方客户端 1.0.3 的 `credentials.json` 是 `{"version":1,"generation":N,"backend":"file","credentials":{"accessToken":...}}` 嵌套结构（或 `backend=secret-service` + `entry`），`gy_share.has_credentials()` 只认顶层 `accessToken/refreshToken`，永远返回 False。
   - 修复：`gy_share._credentials_record_ok()` 兼容 `backend=file` 嵌套凭证、`secret-service` 条目 UUID、`keychain/legacy`；`backend=revoked`、`pending:true`、`.logged-out` 标记判未授权；旧扁平格式与 Windows DPAPI 文件继续兼容。
3. **追剧默认不同步同名剧（GitHub issue #1）**
   - 新增配置 `same_name_sync`（默认 `false`，设置页「自动追剧 → 同步追同名剧（默认关闭）」开关）。
   - 关闭时：快搜目录兜底只认同一个豆瓣条目（`douban_id` 一致），不再按片名把同名但不同作品的短剧/旧版/动画条目倒出来；Pansou 等没有豆瓣编号的候选，在豆瓣存在同名不同作品时无法确认身份，直接剔除（`douban_same_title_conflict()` 缓存 6 小时，接口失败按无冲突放行）；候选携带的 `douban_id` 与追剧条目不一致一律拒绝。`aggregate_search` 的 meta 新增 `same_name_dropped` 计数。
   - 开启后恢复旧行为：按片名包容匹配同名剧，可能追错。
4. **文件名双点损坏扩展名**
   - `core.safe_filename()` 先取 `Path(value).suffix`，再只对 stem 把 `..` 替换成 `·`；`01.4K.SDR.60fps..mkv` 落盘保持 `.mkv`，`_scan_local` 与播放器都能识别。

## 回归测试

- `nas/tests/test_v1066_filename.py`（5）
- `nas/tests/test_v1066_fixes.py`（13）
- 全量 `python -m unittest discover -s tests -q`：444 tests OK（skipped=2）

## 版本号（4 处）

`nas/core.py`、`nas/mcp_server.py`、`nas/static/index.html`（页脚 + app.js 查询串）、`fnos/package/manifest` 已统一为 `1.0.66`。