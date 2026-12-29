<div align="center">

# Nova Studio

**多协议接口调试、批量调用、知识库与智能助手平台**

*A unified multi-protocol API workbench, batch execution engine, knowledge base hub, AI agent harness, and MCP gateway.*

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

**Nova Studio** 是一套面向多云服务与内部业务接口的一体化可视化平台。它基于统一的多协议内核（`ProtocolDriver` / `AuthSigner` / `GuardedHttpTransport` / 两级 AES-256-GCM Vault）与新一代智能体 Harness 运行时，将**接口调试、文档中心、批量调用、智能助手、知识库、系统配置与 MCP 网关**收敛在同一套工作台中。

平台默认内置**腾讯云 IM v4（166 项）**与**腾讯云直播 CSS API 3.0（261 项）**作为开箱服务，同时支持在线或离线接入**阿里云 ACS3（RPC/ROA）**、**OpenAPI 3 / Swagger 2 / Postman** 以及**自定义 HTTP / RPC 网关**。

- **开箱即用**：前端生产产物预编译至 `static/`，仅需 Python 3.11+ 即可启动完整 Web 服务，无需 Node.js 环境。
- **统一运行命名空间**：展示名、环境变量、数据库与部署标识统一为 `Nova Studio` / `NOVA_STUDIO_*` / `nova_studio.sqlite3`（见 [ADR-0006](docs/adr/0006-nova-studio-namespace-cutover.md)；腾讯云协议字段与 `OIDC_*` 保持原名）。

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

- **两级凭据保险库（AES-256-GCM Vault）**：支持跨服务复用的云厂商「账号凭据」档案与单服务多环境绑定/覆盖。
- **统一安全传输**：基于 `GuardedHttpTransport` 提供 SSRF / DNS 锁定、Fake-IP 策略、超时与响应体上限控制。

### 2. 六大主工作区

1. **接口调试**
   - 根据后端下发的协议能力动态切换表单 / 分区参数（Path / Query / Header / Cookie / Body）编辑。
   - 支持**临时自由请求（Quick HTTP）**、**预览模式**（模拟执行不发真实网络请求）、响应断言、cURL 导入、多语言代码生成（cURL / Python / JS / Go / Java）、业务变量 `{{var}}` 与**站内只读 Copilot（`AI 填参`）**（基于 Schema 与报错上下文生成参数/断言草稿，绝不自动发包）。
2. **文档中心**
   - 左右全高分栏浏览多协议接口文档与公共规范，支持按协议能力动态展示同步动作（同步规范 / 同步目录 / 批量同步）。
   - 官方文档批量同步内置错误分类、AIMD 自适应退避与全局冷却限速、失败原因诊断与单条/批量重试（`POST /api/docs/sync/retry-failed`）。
   <img src="docs/images/docs_center.png" alt="文档中心" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
3. **批量调用**
   - 统一的多协议批量执行引擎（`core/batch_protocol.py` + `TaskRunner`），支持 CSV / Excel 导入、字段映射、**站内只读 Copilot（`AI 配映射`）**（自动对齐列与常量、推荐提取规则与样例行，绝不自动执行）、前 200 行预检、串行或有界并发（1–5）、响应字段提取与失败项重试。
   - 任务状态、事件流（SSE 回放）与幂等键持久化落盘；执行历史支持查看明细回执、重跑「载入到批量调用」与 CSV 导出。
   <img src="docs/images/batch_runner.png" alt="批量调用" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/history.png" alt="执行历史" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
4. **智能助手（Agent Harness）**
   - **稳定上下文与多协议模型层**：KV Prompt Cache 稳定前缀、分层上下文压缩（`tool_clear` 水位线、安全切点、文件台账、语义摘要缺口修补），原生适配 OpenAI Chat/Responses、Anthropic Messages 与 Google GenAI。
   - **可靠性与长任务容错**：步骤级安全边界检查点（`HANDOFF`「从第 N 步继续」）、429/限流自动延后恢复（`AUTO_AT`）、外部写审批与 Webhook `Idempotency-Key` 幂等账本。
   - **记忆整合与主动巡逻**：睡眠记忆整合支持一键撤销与 14 天防复写（`ReaddGuard`）；只读主动巡逻（`Look Around`）周期生成去重待办建议横幅，绝不污染主会话历史或触发写操作。
   - **隔离协同、双模板沙箱、双模浏览器与双向 IM**：默认隔离会话的多智能体协同（并发扇出 + ≥3 任务批量审批）、双模板隔离容器沙箱（`analytics` / `Dockerfile.sandbox` + `coding` / `Dockerfile.sandbox.coding`、交互式 PTY 终端、`/work/repo` 快照回卷与 Diff 审阅、受控白名单出网代理）、双模浏览器（`Dockerfile.browser` 容器 noVNC + `Nova Browser Bridge` v0.3.0 本机扩展与非阻塞 `page_action`）、企微/飞书/钉钉双向 IM 网关（附件直入工作区、长任务阶段播报与审批口令推送）、`web_search` 与集成 WebXtract 正文抽取的 `web_fetch`、脚本技能、`SKILL.md` 技能包与 PDF 报告生成。详见 [智能体 Harness 架构参考](docs/AGENT_HARNESS_ARCHITECTURE.md) 与 [沙箱能力与扩展约定](docs/SANDBOX_CAPABILITIES_AND_EXTENSION.md)。
   <img src="docs/images/agent_workbench.png" alt="智能助手" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/agent_topology.png" alt="多智能体协同拓扑" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
5. **知识库**
   - 顶层**共享知识库池**与**智能体专属知识库**解耦并存，支持文档库 / FAQ 库（含相似问与负例问题过滤）、文件夹层级上传、手工新建与网页抓取导入、切片查看编辑。
   - **多格式解析与异步索引**：支持 Markdown / TXT / Word (`.docx`) / Excel (`.xlsx`) / PPT (`.pptx`) / HTML / PDF（含逐页扫描件 OCR/VLM 兜底）/ 图片 / CSV / JSON；私有库与共享库均支持大/重文件后台异步索引（`INDEXING/FAILED/重试`）与启动对账。
   - **高质量轻内核 RAG**：结构化切片（H1–H4 面包屑、代码围栏与表格保护）、SQLite FTS5 倒排索引 + Float32 LRU 向量矩阵缓存（PostgreSQL 自动回退）、归一化 RRF 混合融合、复合重排 + MMR 多样性去重、短块邻居扩展与顺序合并、`read_knowledge_doc` 分段精读，以及向量模型失配显性告警。
   - 聊天窗口实时展示已挂载知识库并支持会话内动态勾选切换。
   <img src="docs/images/knowledge_base.png" alt="共享知识库中心" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
6. **系统配置（3 大分组 / 8 项治理页）**
   - **服务与接入**：`服务配置`（含共享云账号凭据）、`MCP 对外网关`
   - **模型与工具**：`模型配置`（渠道 + 模型项分离、默认 Chat/Embedding/Rerank/VLM 角色、会话动态切模型）、`MCP 与技能`（全局管理外部 MCP 与技能包，智能体按需启用）、`沙箱环境`（双模板容器、`Nova Browser Bridge` 本机扩展配对）
   - **安全与运维**：`网络访问`（允许名单 / 公网 + 拒绝名单双模策略）、`安全策略`（高危操作 LLM 风险预审、作用域 API Key、全站限流、租户硬配额与 Token 成本/缓存命中率看板、服务端持久化只读锁、租户审计日志筛选与防公式注入 CSV/JSONL 导出）、`评测追踪`（回放评测 + OTLP / Langfuse 独立导出与测试连接）
   <img src="docs/images/environments.png" alt="系统配置与多环境管理" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/settings_models.png" alt="模型配置与默认角色" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
   <img src="docs/images/settings_security.png" alt="安全策略与租户治理看板" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />
7. **响应式体验**
   - 桌面端顶部 6 项主导航与左右可拖拽分栏；移动端自动切换为底部导航栏与抽屉式目录。
   <img src="docs/images/mobile.png" alt="移动端适配" width="320" style="border-radius: 12px; box-shadow: 0 4px 16px rgba(0,0,0,0.12);" />

### 3. 独立 / 挂载 MCP 网关

`core/mcp_server` 将平台已接入的多协议服务能力封装为脱离内置智能助手依赖的标准 MCP Server，支持 `stdio`、`streamable-http` 独立运行，也随主服务挂载在 `/mcp` 及按团队隔离的独立多端点 `/mcp/{slug}`（独立鉴权、白名单与接入文档），供 Claude Code、Cursor、Codex 等客户端在 `readonly` / `standard` / `full` 三档 Fail-Closed 策略下受控调用；同时支持外部 MCP 客户端透传白名单动态请求头。详见 [MCP 网关说明](docs/mcp-server.md)。

<img src="docs/images/settings_mcp_gateway.png" alt="MCP 对外网关与多端点发布" width="100%" style="border-radius: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.08);" />

---

## 目录结构

```text
.
├── app.py                        # FastAPI 入口、路由挂载、后台调度/保留清理与 SPA 托管
├── nova_mcp_server.py            # 独立 MCP Server CLI 入口
├── nova_sandbox_gateway.py       # 远程代码沙箱 WebSocket 网关入口（含预热池）
├── Dockerfile                    # 主服务镜像
├── Dockerfile.sandbox            # 无网隔离 Python / Shell 数据分析沙箱镜像
├── Dockerfile.sandbox.coding     # 代码开发沙箱镜像（Git / uv / pytest / Node.js / pnpm）
├── Dockerfile.browser            # 隔离浏览器镜像（无头 + Xvfb/x11vnc/noVNC 实时桌面）
├── extensions/nova-browser-bridge/ # 本机 Chrome/Edge MV3 双模桥接扩展（v0.3.0）
├── deploy/production/            # 生产 gVisor/Kata Daemon、env 与多节点 Compose 模板
├── compose.yaml                  # 单机容器化部署配置
├── apis/                         # REST 路由层
│   ├── unified_config_routes.py  # 统一服务 / 环境 / 风险配置 API (/api/config/*)
│   ├── protocol_routes.py        # 协议能力、两级 Vault 与导入 API (/api/protocols/*)
│   ├── openapi_routes.py         # OpenAPI 兼容路由 (/api/openapi/*)
│   ├── workbench_routes.py       # 调试工作台、预设与变量 API
│   ├── mcp_server_routes.py      # 对外 MCP 网关管理 API
│   ├── agent*.py                 # 智能助手、会话、文件、知识库、自动化路由
│   ├── agent_browser_live.py     # 可视化浏览器实时桌面代理与接管路由
│   ├── agent_eval_routes.py      # 评测回放与可观测追踪路由
│   └── extensions.py             # 技能包与外部 MCP 客户端路由
├── core/                         # 领域与执行内核
│   ├── protocols/                # 统一多协议底座（驱动 / 签名 / 令牌 / Transport / Vault）
│   ├── agent/                    # 智能体 Harness 内核
│   │   ├── native_agent.py       # 原生 Tool-Calling 循环、稳定前缀与断点续跑
│   │   ├── engine.py             # 执行编排、能力快照与限流恢复对接
│   │   ├── delegation_runner.py  # 隔离委派执行器与停止屏障
│   │   ├── compaction/           # 分层上下文压缩、水位线清理、文件台账与缺口修补
│   │   ├── collab/               # 隔离委派会话、并发扇出、批量审批与 PrefixCacheGate
│   │   ├── evolution/            # 记忆整合/撤销/ReaddGuard 与零 LLM 门禁评测
│   │   ├── protocols/            # OpenAI Responses / Anthropic Messages / Google GenAI
│   │   ├── sandbox/              # Docker / Remote 沙箱后端、预热池与运行时策略
│   │   ├── browser/              # 浏览器容器、出口代理（egress_proxy）与下载隔离扫描
│   │   ├── checkpoint_store.py   # 步骤检查点存储（HANDOFF / AUTO_AT）
│   │   ├── auto_resume_scheduler.py # 限流自动延后恢复调度器
│   │   ├── mutation_receipts.py  # 写审批与 Webhook 幂等账本
│   │   ├── proactive_patrol.py   # 只读主动巡逻与待办建议存储
│   │   ├── model_registry.py     # 模型渠道、模型项与默认角色注册表
│   │   ├── shared_kb.py          # 顶层共享知识库池服务（含后台异步索引与重试）
│   │   ├── rag_parsers.py        # 多格式文档解析器（XLSX/PPTX/HTML/图片/扫描PDF）
│   │   ├── rag_index.py          # SQLite FTS5 倒排索引与 Float32 向量矩阵缓存
│   │   ├── web_search.py         # 联网搜索适配器（Tavily / 博查 / Brave / SearXNG）
│   │   ├── web_extract.py        # WebXtract 正文 Markdown 抽取
│   │   ├── eval_store.py         # 评测用例与回放结果存储
│   │   ├── risk_reviewer.py      # 高危操作规则快筛与 Fail-Closed LLM 风险预审
│   │   ├── tenant_governance.py  # 租户硬配额、Token 成本/缓存账本与持久化只读锁
│   │   └── tracing.py            # OTLP / Langfuse 独立链路导出
│   ├── extensions/               # 技能包、外部 MCP 客户端、OAuth/撤销与受控构建器
│   ├── mcp_server/               # 对外 MCP 网关与多端点发布实现
│   ├── workbench_copilot.py      # 工作台站内只读 Copilot 草稿引擎（LLM + Schema 兜底）
│   ├── batch_protocol.py         # 通用多协议批量编译、预检与结果提取
│   ├── task_runner.py            # 持久化批量任务执行器与 SSE 事件流
│   ├── doc_syncer.py             # 文档同步引擎（错误分类、自适应退避、失败重试）
│   ├── persistence*.py           # SQLite / PostgreSQL 持久化与任务状态存储
│   └── namespace.py              # NOVA_STUDIO_* 命名空间与展示名常量
├── web/                          # React 19 + Vite + TailwindCSS v4 前端源码
│   ├── src/components/common/    # Header / UnifiedEnvSwitcher / ApiSidebarShell
│   ├── src/components/panels/    # workbench / docs / batch / agent / knowledge / settings
│   ├── src/stores/               # Zustand 状态管理
│   └── tests/                    # 前端单元测试
├── static/                       # 预编译前端产物（由 pnpm run build 输出）
├── scripts/                      # 部署检查、备份恢复、多进程验收与截图脚本
├── tests/                        # 后端 pytest 测试套件
├── docs/                         # 项目文档中心（详见 docs/README.md）
└── network.example.toml          # 部署级出站网络与 Fake-IP 例外示例
```

---

## 极速上手

### 环境要求

- Python 3.11 – 3.13（推荐 `uv` 管理锁定依赖）
- 仅修改前端源码时需要 Node.js 22+ 与 `pnpm`
- 启用代码沙箱 / 可视化浏览器时需要 Docker（Linux 生产环境推荐 gVisor / Kata 运行时）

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

或直接运行 `python3 app.py`，打开 `http://127.0.0.1:8000`。

如需使用智能体代码执行与可视化浏览器，请提前构建对应隔离镜像：

```bash
docker build -f Dockerfile.sandbox -t nova-studio-sandbox:latest .
docker build -f Dockerfile.sandbox.coding -t nova-studio-sandbox-coding:latest .
docker build -f Dockerfile.browser -t nova-studio-browser:latest .
```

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
pnpm run test:all
pnpm run build

# 后端测试
cd ..
.venv/bin/python -m pytest tests/ -n auto -q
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
export OIDC_AUDIENCE=nova-studio
export OIDC_CLIENT_ID=nova-studio
export OIDC_JWKS_URL=https://sso.example.com/realms/ops/protocol/openid-connect/certs
```

| 角色 | 权限范围 | 保护机制 |
| :--- | :--- | :--- |
| `admin` / `administrator` | 服务与环境配置、账号凭据、模型/扩展/沙箱/网络/安全/评测配置、对外 MCP 网关、管理所有执行历史 | 最高权限；复制未脱敏高权凭据时弹出安全警示 |
| `operator` / `editor` | 接口调试、预览模式、批量调用（本人任务）、文档同步、智能助手、知识库与个人扩展 | 服务端自动脱敏响应与 cURL 中的敏感凭据（`<redacted>`） |
| 匿名 / 未授权 | 仅限静态资源访问 | 开启认证时所有 `/api/` 路由严格返回 HTTP 401 |

### 2. 执行隔离、出站防护与持久化

- **双模板代码沙箱与双模浏览器**：`run_python` / `sandbox_shell` / 脚本技能默认运行在无网只读的 `analytics` 模板（`Dockerfile.sandbox`），软件工程任务可按模板切换至 `coding`（`Dockerfile.sandbox.coding`，含 `/work/repo` 仓库快照与受控白名单 HTTPS 出网代理）；均支持 `docker` 与远程 `nova_sandbox_gateway.py` 预热池。浏览器执行支持 `Dockerfile.browser` 隔离容器（`egress_proxy.py` + 下载扫描）及可选本机 `Nova Browser Bridge` v0.3.0 扩展（详见 [本机浏览器扩展指南](docs/LOCAL_BROWSER_BRIDGE.md)）。Linux 生产环境推荐使用 `gVisor` / `Kata` 并执行 `scripts/check_deployment.py --sandbox-only` 预检，详见 [Linux 生产环境沙箱强隔离部署手册](docs/operations/production-sandbox-isolation-runbook.md)。
- **每日自动保留清理**：`app.py:_run_retention_sweep` 每日清理超期运行状态、幂等账本、终态检查点、已处理巡逻建议与超期记忆整合快照（默认 30 天，安全覆盖 14 天防复写窗口）。
- **持久化存储**：单机默认 SQLite（`storage/nova_studio.sqlite3`），多主机部署可切换 PostgreSQL。详见 [SQLite 单机运维手册](docs/operations/sqlite-single-host-runbook.md) 与 [PostgreSQL 部署手册](docs/operations/postgres-deployment-runbook.md)。

---

## 文档导航

完整文档索引见 **[docs/README.md](docs/README.md)**，常用入口：

- [智能体 Harness 架构参考](docs/AGENT_HARNESS_ARCHITECTURE.md) · [本机浏览器扩展指南](docs/LOCAL_BROWSER_BRIDGE.md)
- [架构决策记录 (ADR 0001–0006)](docs/adr/README.md)（含 [ADR-0005 多协议统一架构](docs/adr/0005-multi-protocol-platform-architecture.md) · [ADR-0006 命名空间收口](docs/adr/0006-nova-studio-namespace-cutover.md)）
- [批量调用与文档同步持久化契约](docs/api/batch-task-persistence-contract.md)
- [MCP 网关说明](docs/mcp-server.md) · [MCP 使用指南](docs/MCP_SETUP_GUIDE.md) · [MCP 示例](docs/MCP_WORKING_EXAMPLES.md)
- [技能与 MCP 支持范围](docs/SKILLS_AND_MCP_SUPPORT.md) · [沙箱能力与扩展约定](docs/SANDBOX_CAPABILITIES_AND_EXTENSION.md)
- [网络策略参考](docs/NETWORK_POLICY_REFERENCE.md) · [腾讯云 API 3.0 接入指南](docs/TENCENTCLOUD_API3_INTEGRATION_GUIDE.md)
- [Linux 生产沙箱强隔离手册（gVisor / Kata）](docs/operations/production-sandbox-isolation-runbook.md)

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
