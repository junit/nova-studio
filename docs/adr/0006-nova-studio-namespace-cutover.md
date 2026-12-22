# ADR-0006：Nova Studio 运行命名空间与外部契约彻底收口

- 状态：Completed
- 日期：2026-12-22
- 替代：[ADR-0002](0002-tc-studio-namespace-compatibility.md)
- 范围：运行时环境变量、SQLite 默认文件名、部署路径、Docker / systemd / CI、前端 `localStorage` 前缀、MCP Server 外部契约、内部基类名与默认全能助手名

## 背景

在项目完成多协议统一架构重构（[ADR-0005](0005-multi-protocol-platform-architecture.md)）后，产品已演进为覆盖 OpenAPI、自定义 HTTP / RPC、阿里云 ACS3 与腾讯云（IM v4 / API 3.0）的通用接口调试、批量调用、智能助手与受控 MCP 网关平台，对外展示名也已升级为 **Nova Studio**。

由于项目尚处于单人/内部演进阶段，在正式对外发布前完成一次彻底命名空间收口，可以避免新用户在 `.env`、Docker、systemd、MCP 客户端与源码中看到遗留的 `TC_STUDIO_*` / `BaseTimApi` / `tc_mcp_server.py` 产生定位困惑。

## 决策

### 1. 统一切换为 `NOVA_STUDIO_*` / `nova_studio` / `nova-studio`

- **环境变量前缀**：`TC_STUDIO_*` → `NOVA_STUDIO_*`（含 `NOVA_STUDIO_MCP_*`、`NOVA_STUDIO_APP_ENV`、`NOVA_STUDIO_AUTH_ENABLED`、`NOVA_STUDIO_DATABASE_URL`、`NOVA_STUDIO_SQLITE_PATH`、`NOVA_STUDIO_CONFIG_PATH`、`NOVA_STUDIO_DATA_DIR`、`NOVA_STUDIO_STORAGE_DIR`、`NOVA_STUDIO_RESULTS_DIR`、`NOVA_STUDIO_CREDENTIAL_MASTER_KEY` 等）。
- **数据库默认文件名**：`tc_studio.sqlite3` → `nova_studio.sqlite3`。
- **包名与部署约定**：
  - `pyproject.toml`：`nova-studio`；`web/package.json`：`nova-studio-web`
  - Docker / Compose：服务名 `nova-studio`、镜像 `nova-studio:local`、用户/组 `novastudio`、卷 `nova_studio_data`、目录 `/var/lib/nova-studio`
  - systemd：`deploy/systemd/nova-studio-api@.service`、`/opt/nova-studio`、`/etc/nova-studio/nova-studio.env`
  - Docker 容器与构建标签前缀：`nova-studio.*`、`nova-studio-*`
- **前端浏览器存储**：`localStorage` / `sessionStorage` 前缀由 `tc_studio_` 收口为 `nova_studio_`，辅助函数重命名为 `readAppStorage` / `writeAppStorage` / `removeAppStorage`。
- **MCP Server 外部契约**：
  - 独立入口：`tc_mcp_server.py` → `nova_mcp_server.py`
  - 策略资源 URI：`tc://policy` → `nova://policy`
  - Server 名称：`Nova Studio Cloud Gateway`（挂载模式：`Nova Studio Cloud Gateway (Mounted)`）
  - 直连工具前缀：`tc_<api_id>` → `nova_<api_id>`
- **内部代码与默认内置助手**：
  - `BaseTimApi` → `BaseApi`，`DynamicTimApi` → `DynamicApi`
  - 内置 `default_assistant` 升级为 `DEFAULT_BUILTIN_REVISION = 3`，名称由「腾讯云全能架构管家」调整为「Nova 全能助手」；云直播专属助手 `css_live_operator`（云直播流媒体巡检官）保持不变。

### 2. 严格保留的外部/厂商边界

- **腾讯云产品与协议字段**：`tc_api3`、`tc_im_v4`、`tc_im_usersig`、`tc3_hmac_sha256`、`tc3_client.py`、`tc_secret_id`、`tc_secret_key`、`tc_region`、`tc_endpoint`、`tc_live_*`、`tim_client.py`、`tim_full_catalog.json`、`console.tim.qq.com` 以及 `TIM` 业务标签/目录前缀保持原名。
- **外部身份系统契约**：`OIDC_ISSUER_URL`、`OIDC_AUDIENCE`、`OIDC_CLIENT_ID`、`OIDC_JWKS_URL` 保持原名。
- **安全清理纵深防御**：`core/agent/sandbox_policy.py` 的 `scrub_worker_environment()` 继续同时清除 `NOVA_STUDIO_*`、`TC_STUDIO_*`、`TIM_*` 与 `OIDC_*`。
- **历史归档**：`docs/archive/**`、历史 ADR（`0001`–`0005`）与 `docs/operations/linux-single-host-acceptance-2026-11-07.md` 保留历史原貌。

## 本机与已有部署迁移指引

运行期不再读取 `TC_STUDIO_*` 或自动发现 `tc_studio.sqlite3`：

1. 将 `.env` / systemd / Compose 中的 `TC_STUDIO_*` 替换为 `NOVA_STUDIO_*`。
2. 如需保留既有本地 SQLite 数据，停止服务后将 `storage/tc_studio.sqlite3`（连同 `-wal` / `-shm` 若存在）重命名为 `storage/nova_studio.sqlite3`，或显式设置 `NOVA_STUDIO_SQLITE_PATH`。
3. 如外部 IDE / CLI 已接入 MCP Server，将启动脚本路径改为 `nova_mcp_server.py`，环境变量前缀改为 `NOVA_STUDIO_MCP_*`，策略资源 URI 改为 `nova://policy`。
