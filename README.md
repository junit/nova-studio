<div align="center">

# Nova Studio

**多协议接口调试、批量调用与智能助手平台**

*A unified multi-protocol API workbench, batch execution engine, AI assistant workspace, and MCP gateway.*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.11-3.13](https://img.shields.io/badge/Python-3.11--3.13-brightgreen.svg)](https://www.python.org/)
[![FastAPI: 0.110+](https://img.shields.io/badge/FastAPI-0.110%2B-009688.svg)](https://fastapi.tiangolo.com/)
[![React: 19](https://img.shields.io/badge/React-19-61DAFB.svg)](https://react.dev/)
[![TailwindCSS: v4](https://img.shields.io/badge/TailwindCSS-v4-38B2AC.svg)](https://tailwindcss.com/)

<br/>

<img src="docs/images/workbench.png" alt="Nova Studio 接口调试工作台" width="100%" style="border-radius: 12px; box-shadow: 0 8px 30px rgba(0,0,0,0.12);" />

</div>

---

## 项目简介

**Nova Studio**（原 `Nova Studio`）是一套面向多云服务与内部业务接口的一体化可视化平台。它基于统一的多协议内核（`ProtocolDriver` / `AuthSigner` / `GuardedHttpTransport` / 两级 AES-256-GCM Vault），将**接口调试、文档中心、批量调用、智能助手、系统配置与 MCP 网关**收敛在同一套工作台中。

平台默认内置**腾讯云 IM v4（166 项）**与**腾讯云直播 CSS API 3.0（261 项）**作为开箱服务，同时支持在线或离线接入**阿里云 ACS3（RPC/ROA）**、**OpenAPI 3 / Swagger 2 / Postman** 以及**自定义 HTTP / RPC 网关**。

- **开箱即用**：前端生产产物预编译至 `static/`，仅需 Python 3.11+ 即可启动完整 Web 服务，无需 Node.js 环境。
- **统一运行命名空间**：展示名、环境变量、数据库与部署标识已统一为 `Nova Studio` / `NOVA_STUDIO_*` / `nova_studio.sqlite3`（见 [ADR-0006](docs/adr/0006-nova-studio-namespace-cutover.md)；原 `TC_STUDIO_*` 不再读取，腾讯云协议字段与 `OIDC_*` 保持原名）。

---

## 核心能力

### 1. 多协议与统一鉴权底座

通过 `core/protocols/` 统一抽象五类协议驱动与多种认证签名器：

| 协议驱动 (`protocol_id`) | 适用场景 | 认证方式 |
| :--- | :--- | :--- |
| `tc_im_v4` | 内置腾讯云即时通信 IM REST | `UserSig` |
| `tc_api3` | 内置及扩展腾讯云 API 3.0（如云直播 CSS、TRTC、VOD） | `TC3-HMAC-SHA256` / 共享凭据 |
| `aliyun_acs3` | 阿里云 RPC / ROA 产品接入 | `ACS3-HMAC-SHA256` / STS / 共享凭据 |
| `openapi_http` | OpenAPI 3 / Swagger 2 / Postman 导入服务 | `none` / `bearer` / `api_key` / `basic` / `headers` / `oauth2` / `endpoint_login` / `aws_sigv4` / `gcp_service_account` |
| `custom_http_rpc` | 私有 HTTP / RPC 网关与 cURL 快速导入 | 支持上述通用认证、登录换票与自定义 HMAC 模板 |

- **两级凭据保险库（AES-256-GCM Vault）**：支持跨服务复用的云厂商「共享凭据」档案与单服务多环境绑定/覆盖。
- **统一安全传输**：基于 `GuardedHttpTransport` 提供 SSRF / DNS 锁定、Fake-IP 策略、超时与响应体上限控制。

### 2. 五大主工作区

1. **接口调试**
   - 根据后端下发的协议能力动态切换表单 / 分区参数（Path / Query / Header / Cookie / Body）编辑。
   - 支持**临时自由请求（Quick HTTP）**、**预览模式**（模拟执行不发真实网络请求）、响应断言、cURL 导入、多语言代码生成（cURL / Python / JS / Go / Java）与业务变量 `{{var}}`。
2. **文档中心**
   - 左右全高分栏浏览多协议接口文档与公共规范，支持按协议能力动态展示同步动作（同步规范 / 同步目录 / 批量同步）。
   - 官方文档批量同步内置错误分类、AIMD 自适应退避与全局冷却限速、失败原因诊断与单条/批量重试（`POST /api/docs/sync/retry-failed`）。
   <img src="docs/images/docs_center.png" alt="文档中心" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
3. **批量调用**
   - 统一的多协议批量执行引擎（`core/batch_protocol.py` + `TaskRunner`），支持 CSV / Excel 导入、字段映射、前 200 行预检、串行或有界并发（1–5）、响应字段提取与失败项重试。
   - 任务状态、事件流（SSE 回放）与幂等键持久化落盘；执行历史支持查看明细回执、重跑「载入到批量调用」与 CSV 导出。
   <img src="docs/images/batch_runner.png" alt="批量调用" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/history.png" alt="执行历史" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
4. **智能助手**
   - 支持多助手会话、长期记忆、知识库 RAG、脚本技能、`SKILL.md` 技能包、外部 MCP 客户端（HTTP / SSE / 受控 stdio 容器）、PDF 报告生成与多助手协同拓扑。
   - 对高危写操作内置人工审批门禁（Consent Gate），并与后端业务调用共用统一的权限评估与凭据脱敏链路。
   <img src="docs/images/agent_workbench.png" alt="智能助手" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/agent_topology.png" alt="多智能体协同拓扑" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
5. **系统配置**
   - 聚合 6 大分区：**服务配置**（与顶栏服务/环境实时双向联动，运行环境与共享凭据列表保持稳定顺序）、**共享凭据**、**MCP 网关**、**模型配置**、**网络代理**、**安全策略**。
   <img src="docs/images/environments.png" alt="系统配置与多环境管理" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
6. **响应式体验**
   - 桌面端顶部 5 项四字主导航与左右可拖拽分栏；移动端自动切换为底部导航栏与抽屉式目录。
   <img src="docs/images/mobile.png" alt="移动端适配" width="320" style="border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.12);" />

### 3. 独立 / 挂载 MCP 网关

`core/mcp_server` 将平台已接入的多协议服务能力封装为脱离内置智能助手依赖的标准 MCP Server，支持 `stdio`、`streamable-http` 独立运行，也随主服务挂载在 `/mcp`，供 Claude Code、Cursor、Codex 等客户端在 `readonly` / `standard` / `full` 三档 Fail-Closed 策略下受控调用。详见 [MCP 网关说明](docs/mcp-server.md)。

---

## 目录结构

```text
.
├── app.py                        # FastAPI 入口、路由挂载、认证中间件与 SPA 托管
├── nova_mcp_server.py              # 独立 MCP Server CLI 入口
├── apis/                         # REST 路由层
│   ├── unified_config_routes.py  # 统一服务 / 环境 / 风险配置 API (/api/config/*)
│   ├── protocol_routes.py        # 协议能力、两级 Vault 与导入 API (/api/protocols/*)
│   ├── openapi_routes.py         # OpenAPI 兼容路由 (/api/openapi/*)
│   ├── workbench_routes.py       # 调试工作台、预设与变量 API
│   ├── mcp_server_routes.py      # MCP 网关管理 API
│   ├── agent*.py                 # 智能助手、会话、文件、知识库与自动化路由
│   └── extensions.py             # 技能包与 MCP 客户端扩展路由
├── core/                         # 领域与执行内核
│   ├── protocols/                # 统一多协议底座
│   │   ├── drivers/              # tc_im_v4 / tc_api3 / aliyun_acs3 / openapi_http / custom_http_rpc
│   │   ├── catalogs/             # 阿里云等动态目录提供者与存储
│   │   ├── models.py             # OperationSpec / CanonicalRequest / InvocationResult
│   │   ├── signers.py            # 统一签名器注册与精确脱敏声明
│   │   ├── tokens.py             # OAuth2 / GCP JWT 令牌换取与缓存
│   │   ├── transport.py          # GuardedHttpTransport (SSRF / Fake-IP / 超时防护)
│   │   ├── vault.py              # 两级 AES-256-GCM 凭据保险库
│   │   └── adapters.py           # 旧接口与统一执行上下文桥接层
│   ├── batch_protocol.py         # 通用多协议批量编译、预检与结果提取
│   ├── task_runner.py            # 持久化批量任务执行器与 SSE 事件流
│   ├── doc_syncer.py             # 文档同步引擎（错误分类、自适应退避、失败重试）
│   ├── registry.py               # 多租户服务与接口注册中心 (SSoT)
│   ├── cloud_client.py           # 统一客户端门面
│   ├── cloud_policy.py           # Fail-Closed 策略评估与高危拦截
│   ├── mcp_server/               # 独立 / 挂载 MCP 网关实现
│   ├── agent/                    # 智能助手引擎、记忆、PDF 报告与代码执行沙箱
│   ├── extensions/               # 技能包、MCP 客户端与受控构建器
│   ├── persistence*.py           # SQLite / PostgreSQL 持久化与任务状态存储
│   └── namespace.py              # NOVA_STUDIO_* 命名空间与展示名常量
├── web/                          # React 19 + Vite + TailwindCSS v4 前端源码
│   ├── src/components/common/    # Header / UnifiedEnvSwitcher / ApiSidebarShell
│   ├── src/components/panels/    # workbench / docs / batch / settings / connect / agent
│   ├── src/lib/                  # 协议适配器与批量工具库
│   ├── src/stores/               # Zustand 状态管理
│   └── tests/                    # 前端单元测试
├── static/                       # 预编译前端产物（由 pnpm run build 输出）
├── scripts/                      # 部署检查、备份恢复、多进程验收与截图脚本
├── tests/                        # 后端 pytest 测试套件
├── docs/                         # 项目文档中心（详见 docs/README.md）
├── Dockerfile & compose.yaml     # 单机容器化部署配置
└── network.example.toml          # 部署级出站网络与 Fake-IP 例外示例
```

---

## 极速上手

### 环境要求

- Python 3.11 – 3.13（推荐 `uv` 管理锁定依赖）
- 仅修改前端源码时需要 Node.js 22+ 与 `pnpm`

### 1. 安装后端依赖

```bash
git clone <repository-url>
cd tim

# 推荐：从 uv.lock 精确安装生产依赖
uv sync --locked --no-dev

# 或使用 pip
pip install -r requirements.txt
```

### 2. 启动本地开发服务

系统对缺失的认证配置默认 fail-closed，启动前必须显式声明运行环境与认证开关：

```bash
export NOVA_STUDIO_APP_ENV=development
export NOVA_STUDIO_AUTH_ENABLED=false

# 可选：用于加密保存服务环境凭据与扩展密钥（32 字节 Base64）
# export NOVA_STUDIO_CREDENTIAL_MASTER_KEY="$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"

uv run --locked --no-dev uvicorn app:app --host 127.0.0.1 --port 8000 --reload
```

或直接运行 `python3 app.py`（会自动为本地启动设置 `development` / `AUTH_ENABLED=false` 默认值），打开 `http://127.0.0.1:8000`。

首次进入后，可以在 **系统配置 → 服务配置** 中配置内置服务凭据，或点击 **接入新服务** 导入阿里云产品、OpenAPI/Swagger/Postman 文档或自定义 HTTP/RPC 网关。

### 3. 容器化单机部署

```bash
docker compose build
docker compose up -d
curl -fsS http://127.0.0.1:8000/healthz
```

### 4. 前后端开发与验证

```bash
# 前端开发与构建（自动输出至 static/）
cd web
pnpm install
pnpm run dev
pnpm run typecheck
node --experimental-strip-types --test tests/*.test.ts
node scripts/run-all-tests.mjs
pnpm run build

# 后端测试
cd ..
.venv/bin/python -m pytest -q
```

---

## 安全、认证与部署边界

### 1. 认证与 RBAC

生产环境必须显式开启 OIDC 认证，推荐前置 `oauth2-proxy` 或企业 SSO 网关注入 `Authorization: Bearer <token>`：

```bash
export NOVA_STUDIO_APP_ENV=production
export NOVA_STUDIO_AUTH_ENABLED=true
export NOVA_STUDIO_AUTH_PROVIDER=oidc
export OIDC_ISSUER_URL=https://sso.example.com/realms/ops
export OIDC_AUDIENCE=tim-studio
export OIDC_CLIENT_ID=tim-studio
export OIDC_JWKS_URL=https://sso.example.com/realms/ops/protocol/openid-connect/certs
```

| 角色 | 权限范围 | 保护机制 |
| :--- | :--- | :--- |
| `admin` / `administrator` | 服务与环境配置、共享凭据、模型/网络/安全策略、MCP 网关策略、管理所有执行历史 | 最高权限；复制未脱敏高权凭据时弹出安全警示 |
| `operator` / `editor` | 接口调试、预览模式、批量调用（本人任务）、文档同步、智能助手与个人扩展 | 服务端自动脱敏响应与 cURL 中的敏感凭据（`<redacted>`） |
| 匿名 / 未授权 | 仅限静态资源访问 | 开启认证时所有 `/api/` 路由严格返回 HTTP 401 |

### 2. 代码执行隔离与持久化边界

- **Linux 生产环境**：CodeAgent 执行必须启用 `nsjail`（`NOVA_STUDIO_CODE_EXECUTOR_MODE=nsjail`，配合只读 rootfs 与 Kafel seccomp 策略）。
- **macOS / Windows**：支持 `spawn` + JSON RPC 执行路径（不提供内核级 namespace/seccomp 隔离，面向公网或多租户生产环境请部署至 Linux `nsjail`）。
- **持久化存储**：单机默认使用 SQLite（`storage/nova_studio.sqlite3`），多主机部署可切换至 PostgreSQL。详见 [SQLite 单机运维手册](docs/operations/sqlite-single-host-runbook.md) 与 [PostgreSQL 部署手册](docs/operations/postgres-deployment-runbook.md)。

---

## 文档导航

完整文档索引见 **[docs/README.md](docs/README.md)**，常用入口：

- [架构决策记录 (ADR 0001–0005)](docs/adr/README.md)（含 [ADR-0005 多协议统一架构](docs/adr/0005-multi-protocol-platform-architecture.md)）
- [批量调用与文档同步持久化契约](docs/api/batch-task-persistence-contract.md)
- [MCP 网关说明](docs/mcp-server.md) · [MCP 使用指南](docs/MCP_SETUP_GUIDE.md) · [MCP 示例](docs/MCP_WORKING_EXAMPLES.md)
- [技能与 MCP 支持范围](docs/SKILLS_AND_MCP_SUPPORT.md) · [沙箱能力与扩展约定](docs/SANDBOX_CAPABILITIES_AND_EXTENSION.md)
- [网络策略参考](docs/NETWORK_POLICY_REFERENCE.md) · [腾讯云 API 3.0 接入指南](docs/TENCENTCLOUD_API3_INTEGRATION_GUIDE.md)

---

## 参与贡献

首次克隆后建议启用仓库内置 Git hook：

```bash
git config --local core.hooksPath .githooks
pnpm --dir web install --frozen-lockfile
```

`.githooks/pre-commit` 会对暂存内容执行 `git diff --cached --check`，并在暂存了 `web/` 改动时自动运行前端类型检查。欢迎提交 Issue 与 Pull Request。

---

## 开源许可证

本项目采用 **MIT License**，详见 [LICENSE](LICENSE)。
