# 应用商店安全审核整改说明

## 一、1.0.65 文件读写与目录白名单整改

### 审核问题
- 目录检测接口（`/api/storage`）曾将宿主机 `/tmp` 列为可选、可写下载根，目录接口白名单（`allowed_download_bases()`）包含系统临时目录，超出应用自有目录及用户授权目录范围；
- 需移除系统临时目录，仅允许应用自有目录与用户明确授权的目录，并对目录浏览、新建及全部下载入口统一校验，防范 `../` 路径穿越、URL 编码绕过、目录前缀伪装与符号链接绕过。

### 整改内容
1. **彻底移除系统临时目录与非授权宿主路径**
   - `nas/core.py` 的 `allowed_download_bases()` 已移除 `/tmp`、`tempfile.gettempdir()`、`Path.home()` 与 `Path.cwd()`；
   - 白名单严格限定为：**应用自有目录**（`HOME_DIR`、`DATA_DIR`、`TRIM_PKGVAR`、`TRIM_DATA_SHARE_PATHS`）及**用户明确授权目录**（`TRIM_DATA_ACCESSIBLE_PATHS`、用户显式登记目录）；
   - 新增 `_is_forbidden_download_base()` 黑名单兜底，强制拦截 `/`、`/tmp`、`/var/tmp`、`/private/tmp`、`/dev/shm`、`/etc`、`/proc`、`/sys`、`/dev`、`/run`、`/usr`、`/root` 等一切系统与临时目录；
   - 生命周期脚本 `cmd/main`、`cmd/install_callback`、`cmd/upgrade_callback` 的 `TMPDIR` 兜底改为应用自有目录 `${TRIM_PKGVAR}/tmp`，不再触碰宿主机 `/tmp`。

2. **防范四类常见路径绕过**
   - **`../` 路径穿越与编码绕过**：`_check_user_path_syntax()` 拒绝空字节 `\x00`、二次编码序列（`%2e`、`%2f`、`%5c`、`%00`）、`~` 用户目录展开及任何 `..` 路径段；
   - **目录前缀伪装**：全链路统一使用 `Path.is_relative_to(base)` 按完整目录段边界匹配（例如授权 `/vol1/share` 绝不放行 `/vol1/share-other`）；
   - **存储卷真伪校验**：飞牛环境下通过 `_is_valid_fnos_volume_subpath()` 严格匹配 `^/vol[1-9]\d*/.+` 且核验对应 `/vol<N>` 挂载卷真实存在且非软链，拦截 `/volume-fake/...` 及裸卷根 `/vol1`；
   - **符号链接与并发替换绕过**：`_has_symlink_along()` 与 `localfiles.safe_path()` 逐级检查路径组件，拒绝任何符号链接或目录联接；创建目录与写入下载文件前后执行双重核验。

3. **全入口统一校验**
   - `GET /api/storage`：仅返回通过白名单与非软链核验的目录，绝不返回 `/tmp`；
   - `GET /api/fs`：校验目标路径位于白名单内且无软链，枚举子目录时过滤软链，到达白名单根边界时 `parent` 返回空串（不再向上暴露父目录）；
   - `POST /api/fs/mkdir`：拒绝空 `parent`、非法目录名与路径分隔符，建目录前后双重执行 `assert_path_allowed()`；
   - `POST /api/settings`、`POST /api/jobs`、`POST /api/files/download`、`POST /api/jobs/<id>/download`、`jobs.py`、`downloads.py`：全部统一调用 `resolve_download_root_dir()` 与 `assert_path_allowed()`。

### 复验方式
1. 调用 `GET /api/storage`：确认返回的 `roots` 仅包含 `/vol1/@appshare/KuaiyingAuto/downloads`、`/vol1/@appdata/KuaiyingAuto` 及用户在应用设置中授权的 `/vol*` 目录，不包含 `/tmp`。
2. 调用 `GET /api/fs?path=/tmp` 或 `POST /api/fs/mkdir`（`{"parent":"/tmp","name":"test"}`）：返回 `HTTP 403`。
3. 调用 `POST /api/settings`（`{"download_root":"/tmp"}` 或 `{"download_root":"/volume-fake/dl"}`）：返回 `HTTP 400`。

---

## 二、历史安全整改记录（1.0.11 内置搜片服务回环绑定）

- 内置搜片服务（Pansou）固定绑定 `127.0.0.1:18899`，网页服务默认绑定 `127.0.0.1:18765`，对外仅通过飞牛统一网关（Unix Socket `app.sock`）提供鉴权访问，不暴露局域网未鉴权端口。
