# Nova Studio 能力目录、沙箱策略与动态扩展

核对日期：2026-12-29。支持单机（SQLite）与无状态多节点（PostgreSQL + 远程沙箱/浏览器网关，零 Redis/etcd 依赖）部署。

## 1. 这次解决什么问题

以前，主会话、协同子任务和保存技能各自组装工具。新增一个 PDF 或文件函数，需要改多个执行入口；
技能和主会话的能力也容易不一致。现在用一个能力目录声明名称、适用上下文、依赖和宿主工厂，
执行入口只创建一个 `CapabilitySession`。管理员的开关持久化在数据库（SQLite / PostgreSQL），服务实例按任务读取，不靠进程内缓存同步。

这次没有引入 Redis，也没有增加一套 JSON 配置文件。复用现有 `app_settings` 表，设置键由
`core/agent/capabilities.py:POLICY_KEY` 定义，主键维度为设置键 + issuer + tenant。

| 模块 | 责任 |
|---|---|
| `core/agent/capabilities.py` | 能力定义、目录冻结、依赖解析、策略快照、数据库 CAS（SQLite / PostgreSQL）和每次任务的资源会话 |
| `core/agent/sandbox/` | 统一容器/远程沙箱后端（`docker`/`remote`）、协议通道隔离、生产运行时校验与预热池网关 |
| `web_policy.py / web_access.py / web_extract.py / web_search.py` | 不可变网页与搜索策略、精确/公网双模校验、固定地址连接、WebXtract 正文抽取与可终止网络进程 |
| `core/agent/browser/` | 双模浏览器执行层：隔离浏览器容器会话（无头 / `Xvfb + x11vnc + noVNC` 实时桌面、`egress_proxy.py` 出口代理与下载隔离扫描）及本机 Chrome/Edge MV3 扩展反向连接枢纽（`local_hub.py`、`local_store.py`、`local_session.py`） |
| `SqliteWebRequestLimiter` | 同一数据库内跨服务进程的并发租约与自然分钟配额 |
| `core/agent/tools.py:build_bot_tools` | 兼容原有调用者，转交目录工厂组装工具 |
| `AgentEngine.run_agent_stream / execute_subtask` | 使用同一个会话装配逻辑，持有任务资源生命周期 |
| `RunSkillTool` | 使用同一目录的 skill 上下文，生成受控 RPC 代理；不注入真实客户端 |
| `/api/agent/capabilities` | 管理员读取目录和更新当前认证范围内的启用策略 |
| 前端“模型与能力配置” | 模型连接、能力权限、网页访问分区编辑，共用底部“保存更改”；范围和部分失败语义见[配置交互约定](archive/AGENT_SETTINGS_UX.md) |

## 2. 当前能力目录

| ID | 功能 | 主会话 | 协同任务 | 保存技能 |
|---|---|---|---|---|
| `cloud` | 云调用、文档检索和已注册服务别名 | 是 | 是 | 是 |
| `live_urls` | 推拉流地址生成 | 是 | 是 | 是 |
| `files` | 统一持久化工作区（支持 `local/db/s3`）、`read_file`、`list_files`、`write_workspace_file`、`edit_workspace_file`、`delete_workspace_file`、`grep_files`、`read_file_lines`、`inspect_image`、`query_table` 与用户级产物发布 | 是 | 是 | 是 |
| `sandbox_shell` | 隔离容器 `/work` 内受控非交互式 Shell 命令（无外网、只读根文件系统） | 是 | 是 | 否 |
| `sandbox_coding` | 独立 `Dockerfile.sandbox.coding` 模板的软件工程工具集（`/work/repo` 文件读写/编辑/diff、仓库快照与专属 HTTPS 白名单出口代理）；默认关闭，依赖 `files` | 是 | 是 | 否 |
| `pdf` | 中文 PDF 报告；依赖 `files` | 是 | 是 | 是 |
| `charts` | 图表描述生成 | 是 | 是 | 是 |
| `prompt` | 当前用户提示词改进 | 是 | 是 | 否 |
| `memory` | 当前用户长期记忆、跨会话检索与经验三库联动（`save_memory`、`recall_memory`、`delete_memory`、`search_sessions`、`search_experience`） | 是 | 是 | 否 |
| `script_skills` | 脚本技能保存、列举和隔离运行 | 是 | 是 | 否，避免递归启动技能 |
| `skill_packages` | 读取和使用已安装的 `SKILL.md` 多文件包 | 是 | 是 | 否 |
| `skill_package_scripts` | 在受控运行时中执行包内脚本；依赖 `skill_packages` | 是 | 是 | 否 |
| `mcp` | 使用已配置的外部 MCP 工具、资源和提示 | 是 | 是 | 否 |
| `delegation` | 同范围内的隔离态智能体协同（支持并发扇出、批量审批与续聊） | 是 | 是 | 否 |
| `knowledge` | 知识库检索（共享知识库与智能体专属知识库） | 是 | 是 | 否 |
| `ask_user` | 缺少关键信息时向发起人发起结构化选择题确认 | 是 | 否 | 否 |
| `planning` | 复杂多步任务中维护用户可见的实时任务清单 | 是 | 是 | 否 |
| `bot_creation` | 创建 BOT，仍仅内建全能助手可用 | 是 | 是 | 否 |
| `web_fetch` | 抓取批准域名或公网策略允许的网页、JSON/RSS 与在线 PDF，经 WebXtract 抽取干净 Markdown；默认关闭 | 是 | 是 | 是 |
| `web_search` | 通过已配置搜索引擎（Tavily / 博查 / Brave / SearXNG）检索公开网页线索；默认关闭 | 是 | 是 | 否 |
| `browser` | 双模浏览器访问：隔离浏览器容器（无头 / noVNC 实时桌面）或本机 Chrome/Edge MV3 扩展（`Nova Browser Bridge` v0.3.0），支持快照、截图、多标签页、借用确认、非挂起轻量页面交互 `page_action` 与受审批交互；默认关闭，依赖 `files` | 是 | 是 | 否 |

“是”表示目录支持该执行上下文，不代表授予新的用户权限。operator、所有权、租户范围、
高风险审批、知识库和文件隔离规则仍在原有业务入口执行。公共 BOT 仍然是共享定义 + 用户独立运行资源。
能力开关按当前 issuer/tenant 生效，作用于此认证范围内的 BOT；不是某个公共 BOT 的全局用户状态。

关闭 `cloud` 会同时移除命名工具、`cloud_call`、各服务 `*_call`，
以及技能内的兼容客户端代理。URL 生成属于独立的 `live_urls` 能力，有单独开关。
关闭 `files` 时，即使 `pdf` 自身勾选，PDF 也因依赖不满足而不可用。

## 3. 动态管理的准确含义

### 已部署能力：可在线启用/停用

管理员打开左侧“配置”，在“能力权限”或“网页访问”中修改，点击底部“保存更改”。策略变更写入数据库（SQLite / PostgreSQL）。

- 新任务从数据库读取最新策略；另一个已运行的服务实例也在其下一任务读取，不需重启。
- 一次任务及其协同子任务、技能调用使用同一份不可变快照，避免任务中途工具集突然变化。
- 运行中的任务不会立即撤权；紧急情况应同时停止对应任务。此开关不承诺全进程即时熔断。
- 目录和依赖版本变化由部署完成；策略只选择已审查的能力，不接受模块路径、Python 源码或 pip 命令。
- 原有基础能力保持默认启用。`web_fetch`、`web_search` 与 `browser` 声明 `default_enabled=False`，没有明确授权时不绑定入口。
- 新的外部资源能力应显式声明默认关闭。注册不会自动扩大 Python 模块白名单。

### 多进程并发更新

GET 返回 `version`、`catalog_version` 和能力清单。PUT 必须带上读取时的两个版本：

```json
{
  "expected_version": 0,
  "catalog_version": "从 GET 原样取得的版本",
  "disabled_ids": ["cloud"],
  "enabled_ids": [],
  "web_fetch": {"allowed_domains": [], "allowed_ports": [443]}
}
```

`expected_version` 在数据库事务内原子比较（SQLite `BEGIN IMMEDIATE` / PostgreSQL 事务）；过期写入返回 HTTP 409，防止互相覆盖。
目录指纹不匹配也返回 409，避免使用旧目录编辑新设置。非法 ID、重复 ID、额外字段或错误数据类型返回 422。
持久化策略损坏、包含当前目录不认识的禁用项时拒绝启动任务；不会静默恢复全部权限。
更新写入现有审计存储，不记录密钥。

策略 schema 6（`CAPABILITY_POLICY_SCHEMA_VERSION = 6`）将开关与 `web_fetch`、`extension_network`、`browser` 参数一起原子保存。`enabled_ids` 用于明确授权默认关闭的能力，
与 `disabled_ids` 不能交叉；启用 `web_fetch` 或 `browser` 还必须配置对应批准域名策略。
向后兼容读取历史 schema 4/5 并在保存时升级；旧客户端省略新字段时保留既有网页策略，不会自动授予新能力。
若旧客户端明确把网页能力加入禁用列表，则同时撤去该能力的显式授权。

租户管理员只能修改自身 issuer/tenant 的策略；另一个 issuer 即使 tenant/subject 相同也不共享设置。
在 PostgreSQL 多节点部署下，能力策略、运行状态（`agent_runs` 及跨节点 `stop`/`steer`/`follow_up` 控制命令）、统一 HITL 挂起恢复（`agent_step_checkpoints`）、后台子代理任务与工作区云同步均已通过数据库持久化支持无状态多 Pod 协同，无需引入 Redis（详见第 9 节与 `scripts/acceptance_pg_docker_multinode.py`）。单机 SQLite 模式继续面向本地与单节点部署；单节点 SSE 长连接仍依赖常规负载均衡会话保持或断线重连拉取快照。

## 4. 新增能力只注册一次

新增宿主代码和依赖仍需要代码审查、锁文件更新和部署，不提供“不受信 Python 插件热加载”。
适合模型直接导入的小型纯计算库才扩展 Python 白名单；文件、网络、原生文档库优先封装成受控宿主能力。

示例：新增一个按规则检查记录数量的纯数据函数：

```python
from core.agent.capabilities import CAPABILITY_CATALOG, CapabilityDefinition


def bind_record_check(context):
    def check_records(records):
        if not isinstance(records, list) or len(records) > 10000:
            raise ValueError("records 必须是最多 10000 项的列表")
        return {"count": len(records)}
    return {"check_records": check_records}


# 在应用 bootstrap 中导入本模块；必须早于第一次读取目录/创建任务。
CAPABILITY_CATALOG.register(CapabilityDefinition(
    id="record_check",
    title="记录检查",
    description="检查有界记录列表并返回数量。",
    exports=("check_records",),
    contexts=("agent", "delegate", "skill"),
    scope=bind_record_check,
))
```

目录首次使用后冻结，重复名称、保留名称、未知依赖和循环依赖都会被拒绝。
能力接口或安全语义发生变化时需递增定义的 `version`。目录指纹覆盖声明和版本，不是源代码哈希，不能替代部署版本一致性检查。
工厂返回的函数名必须已声明；常量必须是有界可序列化数据，拒绝真实客户端、连接池、manager 和任意宿主对象。
受信函数内部仍要校验身份、数据大小、网络目的地、超时和副作用；注册表不会替代这些业务防护。

- 需要给模型提供参数 schema 的命名 Tool：在定义的 `tool_names` 声明名称，通过 `tools(context)` 工厂返回 Tool 列表。
- 需要会话文件：声明 `requires=("files",)`，通过 `context.files` 复用会话并发布产物。
- `context.kind` 区分主会话、协同和技能；只声明实际支持的上下文，避免给保存技能开放递归调度。
- 技能上下文的函数和命名工具自动生成 RPC 代理，无需再手工修改 worker 的分发名单。
- 若能力需要可取消的昂贵原生计算，应在受控专用 worker 执行；不能把无限计算留在服务主线程。
- 不把密钥、真实客户端或 context 本身写入模型 state。敏感工具依赖继续保存在宿主 `_TOOL_DEPS`。
- 新增第三方依赖必须同步 `pyproject.toml`、兼容依赖声明、三份锁文件以及 `Dockerfile.sandbox` 沙箱镜像。

## 5. 统一容器沙箱执行模型（零语言层白名单阉割）

| 项目 | 主会话 / 协同任务 | 保存技能 |
|---|---|---|
| 实现 | 统一容器/远程沙箱（`Dockerfile.sandbox`，`docker` 或 `remote` 网关，零 AST 阉割） | 同一套容器/远程沙箱（`execute_skill`，无宿主机 `fork`/`spawn` 执行） |
| 模块 | 完整原生 Python 3.13 标准库 + 预装 `pandas`/`numpy`/`openpyxl`/`pillow`/`pypdf`/`reportlab`/`python-docx`/`matplotlib` | 同左 |
| 成员限制 | 容器级隔离（`--network=none`、`--read-only`、`--cap-drop=ALL`、`--user=65534:65534`、CPU/内存/PID 限额），不再做语言层白名单限制 | 同左 |
| 代码预算 | 默认每段 30 秒，宿主工具/审批等待不计入该预算 | 默认 25 秒，人工审批等待补偿 |
| OS 隔离 | 本地/自建 Docker（支持 `runsc`/`kata` runtime）或远程 WebSocket 沙箱网关 `nova_sandbox_gateway.py` | 与主执行器完全统一 |

主会话与保存技能统一运行在 `Dockerfile.sandbox` 容器镜像内，通过 `create_sandbox_executor` 调度。
不再维护宿主机进程白名单执行器；容器隔离强度、网络禁连、只读根文件系统与运行时校验对主会话与技能完全一致。

文件/PDF/图表能力现在可在三个上下文中使用，例如：

```python
create_pdf_report("报告.pdf", "报告标题", "# 结论\n\n报告正文")
save_file("统计.xlsx", [["项目", "数量"], ["A", 3]], publish=True)
save_file("说明.docx", "# 使用说明\n正文内容", publish=True)
```

技能内的 `open` 也是受限 RPC 文件能力，绝不是 Python 原始内置 `open`。
同时打开 32 个文件、单次读取 512 Ki、累计读取 64 Mi 和现有写入配额继续生效；
二进制通过有界 JSON 编码传输，禁止 pickle。技能最终结果若含 bytes，以显式 `{encoding: "base64", data: "..."}` 返回，
避免 HTTP JSON 编码失败；内部文件调用仍传递原始字节。

技能在主会话中生成的文件共用主会话产物列表，进入该轮 SSE done 和历史附件；
手工运行技能则拥有独立资源会话，返回 `files`。正式发布文件在结束后保留，临时工作区和打开句柄会清理。
同名正式产物仍使用独立存储名，既有文件不会被覆盖。

## 6. 防御证伪与自动化验证

`tests/test_sandbox_capability_policy.py` 使用真实 spawn evaluator 验证：
`random._os`、`re.enum.sys`、动态拼接 getattr、私有属性和未授权 import 被拒绝；公开计算和合成 RPC 正常。
这些具体绕过向量被已有解释器防御阻断，不应当作已经证实的逃逸漏洞。

`tests/test_capability_registry.py` 覆盖：

- 主会话、协同、技能三个上下文的能力绑定与动态禁用。
- 云能力关闭后的服务别名/旧客户端代理拒绝；关闭 files 后 PDF 依赖停用。
- 独立常驻进程重新读取 SQLite 策略、CAS 冲突和 issuer/tenant 隔离。
- 嵌套协同/技能继承旧快照，新任务读取新策略；禁用能力不从跨轮 callable 状态复活。
- 新增受信能力不改执行器即可进入真正的 spawn/RPC 路径。
- 技能二进制文件/PDF 发布、主会话附件归属和临时目录清理。
- Agent 初始化失败的资源释放、未知能力/保留名称/循环依赖/宿主对象拒绝。
- HTTP 管理员权限、额外字段拒绝和过期版本 409。

`scripts/verify_public_bot_ui.py --capabilities` 用合成 API 回放检查能力保存、依赖提示、版本冲突和网络失败恢复，
同时验证标题没有齿轮及其预留间距、桌面/移动端点击名称仍打开详情。不会修改真实 BOT 或真实设置。
其余隔离、侧栏状态、SSE 错误场景继续使用原有浏览器回归命令。

以下为 2026-11-12 初期单机基线证据，不能替代 Linux/nsjail、真实 OIDC 或生产公网验收；PostgreSQL 多节点与真实容器网关验收见第 9.4 节。

### 历史基线验收记录（2026-11-12）

| 项目 | 结果与证据范围 |
|---|---|
| 完整 Python 套件 | **456 passed in 89.12s**，在独立源码/配置/数据副本中运行，包含新增能力目录回归 29 项 |
| SSE 解码与终态单测 | **6 passed**，覆盖任意字节分片、错误、EOF、取消和 reader 释放 |
| 前端生产构建 | TypeScript + Vite 通过；仍有既存的大 bundle 告警，不代表已完成拆包优化 |
| 能力管理浏览器回放 | 保存、依赖、版本冲突、网络失败恢复、标题无齿轮/空隙、桌面/手机点击名称通过 |
| 既有浏览器回归 | BOT 切换与身份刷新、侧栏五阶段状态、5 种 SSE 成功/错误/截断场景通过 |
| 本地运行服务只读检查 | `/healthz`、`/api/agent/capabilities` 均返回 200；目录 11 项，主/技能导入集合分别 13/7 项；未写入真实策略 |
| 静态检查 | 新增/修改 Python 模块 compile 检查及 `git diff --check` 通过 |

没有把本地回归写成 Linux/nsjail 或真实 OIDC 验收通过，也没有修改线上能力开关。本轮改动未提交、未推送。

## 7. 以网络访问为例：后续怎么扩展

### 7.1 已有接口与扩展能力

当前已实现 `web_fetch`（导出 `web_fetch(url)`）、`web_search` 与 `browser`（`browser_open` / `browser_snapshot` / `browser_screenshot` / `browser_click` / `browser_type` / `browser_download` / `browser_request_help` / `browser_console` / `browser_network` / `browser_close`）；三者均**默认关闭**。
Python 白名单仍不开放 `requests`、`httpx`、`socket`，真实网络请求和凭据均留在宿主侧受控执行器或浏览器出口代理内。

管理员可在 **系统配置 → 网络访问** 配置网页抓取、联网搜索与浏览器的域名模式（允许名单或公网 + 拒绝名单）、端口及限额，并在 **系统配置 → 安全策略** 与对应智能体设置中开关具体能力；策略变更通过 SQLite CAS 原子保存，下一任务立即生效。

启用 `web_fetch` 后的任务可调用：

```python
page = web_fetch("https://docs.python.org/3/library/ssl.html")
print(page["title"])
print(page["text"])
```

返回值包含 `url/title/text/content_type/status/bytes_read/truncated/untrusted`（`untrusted` 固定为 `true`），正文经过 WebXtract（DOM 裁剪与 GBDT 规则）抽取为干净 Markdown，支持安全重定向、防压缩炸弹解压、并行调用与短时缓存。

### 7.2 调用链和能力划分

调用链：模型调用函数 → 沙箱 RPC → 宿主身份/快照校验 → SQLite 配额 → 独立网络进程 / 浏览器出口代理 → 有界结果。
真实 HTTP 客户端、认证头、Cookie、密钥和连接器配置留在宿主；不得注入模型 state，也不得作为函数结果或客户端实例返回。
网页正文与浏览器页面内容均视为不可信外部数据，不能替代用户授权或跳过原有业务鉴权/审批。

| 能力 | 状态与允许操作 | 额外约束 |
|---|---|---|
| `web_fetch` | 已实现，抓取网页、JSON/RSS 与在线 PDF 并抽取干净 Markdown | 受网络访问策略、DNS 固定、安全重定向与防压缩炸弹校验约束 |
| `web_search` | 已实现，通过 Tavily / 博查 / Brave / SearXNG 检索公开网页线索 | 默认关闭，返回结果固定标注不可信 |
| `browser` | 已实现，独立容器浏览器访问、无障碍快照、截图与 noVNC 实时接管 | 依赖 `files`；独立 `Dockerfile.browser` 容器与 `egress_proxy.py` 出口代理；下载经过 `quarantine.py` 扫描 |
| 业务 API 连接器 | 通过 MCP 或多协议服务接入实现 | 固定服务、参数 schema 与宿主凭据隔离 |

内网 API 应作为指定连接器授权，不能通过一个“允许内网”选项同时开放全部内网地址。
HTTP GET 也可能触发业务副作用，是否需要审批取决于具体接口语义，不能仅根据方法名决定。
因此批准域名是管理员授予出站读取权限的动作，应选择确认可供读取的站点；不能把通用网页工具当成有副作用的业务连接器。

### 7.3 已实现的网络出口边界

1. **目的地**：仅 HTTPS/443，最多 64 个精确完整域名，IDNA 规范化后精确匹配，不支持通配符或自动包含子域名。
   拒绝 IP 字面量、账号密码、控制字符、反斜线、片段及非 ASCII 请求路径（需 URL 百分号编码）。
   DNS 最多 32 项，全部结果均须通过公网地址检查；任一结果为私网、环回、链路本地、保留、
   元数据或不支持的 IPv6 转换地址时，整次请求拒绝，尚未建立 HTTP 连接。
2. **实际连接**：对已批准的数值 sockaddr 直接调用 socket.connect，不再次用域名解析。
   HTTP Host、TLS SNI 和证书主机名检查仍使用批准域名；核对实际对端地址。
   只选择本次已校验集合的第一个地址，不自动重试 HTTP 请求，不跟随任何 3xx，不读取环境 HTTP 代理。
3. **响应**：仅接受明确声明的 HTML/纯文本类型，不接收 Content-Disposition、压缩编码或未知传输编码。
   响应头总长超过 32 KiB 拒绝；正文按块读，超过字节上限立即终止。
   拒绝 Content-Length/分块编码冲突、提前断开的定长响应和未支持字符编码。
   只返回文本，移除 script/style/template/noscript/svg 内容，不执行 JavaScript，也不渲染远程页面。
4. **生命周期**：DNS、TLS、响应头、正文和文本提取均在可终止的独立 spawn 进程内。
   父进程负责整体截止时间，超时/取消后 terminate、必要时 kill 并回收进程；主动关闭响应和连接。
   主/协同执行器的 close 和 terminate 都向宿主调用传播取消；技能同时继承外层取消及自身预算。
   网络 worker 通过专用 liveness pipe 监视宿主，宿主退出后自行退出，避免只杀沙箱仍留网络工作。
5. **身份和审计**：宿主函数每次核对绑定的 issuer/tenant/subject、任务快照与 operator 权限。
   公共 BOT 使用当前调用用户的身份。审计只保存域名、策略版本、结果、耗时和字节数等元数据，
   不保存 URL 路径/查询、正文或凭据。
6. **策略**：严格拒绝额外字段、错误类型、重复域名、不支持端口和超出上限的限额。
   旧策略、空域名和新部署不会自动开启网络；持久化策略损坏时拒绝启动任务。
   新任务读取新版本，已运行任务继续使用旧快照；管理员关掉开关不等于全进程即时撤权，
   紧急情况仍需停止对应任务。没有实现所有正在运行任务的一键出口熔断。

`core/agent/model_url_guard.py` 服务于模型 Base URL，包含本地模型和显式私网模型的例外。
网页工具没有复用这些放宽项。配置私网模型不授予网页工具访问该私网的权限；
这说明两者策略边界，不是在宣称已复现现有模型调用漏洞。

| 网页参数 | 默认 | 可配置范围 |
|---|---|---|
| 域名 | 空 | 最多 64 个完整域名；启用前至少一个 |
| 端口 | 443 | 首版固定 443，其他值拒绝 |
| 连接/TLS 超时 | 3 秒 | 1–10 秒，且不得大于整体超时 |
| 整体超时 | 10 秒 | 2–30 秒；包含 DNS、读取和提取 |
| 响应正文 | 524288 字节 | 1024–2097152 字节 |
| 返回文本 | 40000 字符 | 100–100000 字符 |
| 认证范围并发 | 2 | 1–8 |
| 每分钟请求 | 20 | 1–120；范围与用户分别计数 |

### 7.4 多进程与多节点落地说明

- 各服务实例部署相同的目录和代码版本，新任务从共享数据库（SQLite / PostgreSQL）读取设置，沿用 CAS 更新机制。
- 域名、限额与开关存在既有 `app_settings`，配额存 `web_request_rates`、并发租约存 `web_request_leases`，
  审计存既有 `audit_events`。没有新增 JSON 状态文件；网页正文不进入这些表。
- 并发准入通过短 `BEGIN IMMEDIATE` 事务完成，提交并关闭连接后才联网，不持锁等待网络。
  完成或失败时释放租约；异常退出后通过“整体超时 + 5 秒”的过期时间回收。
- 配额采用自然分钟固定窗口，边界两侧可分别使用各自窗口额度，不是滑动窗口。
  同一数据库硬上限 8 个并发、240 次/分钟；认证范围和用户还有各自配置的额度。
  拒绝请求不自动重试；已准入后失败的请求仍消耗本分钟额度，防止以失败重试绕过限流。
- 该表结构已同时支持 SQLite 与 PostgreSQL（`core/db_backend.py`），多节点部署无需引入 Redis。
- 本能力只使用已声明的 Pydantic 与 Python 标准库，没有新增第三方依赖，无需扩大沙箱导入集合。
- 部署时先升级全部服务实例，再保存最新策略 schema 设置。旧代码读到新 schema 会拒绝任务，
  不能在共享数据库中长期混跑新旧版本；目录指纹不是部署协调器，也不负责回滚数据库设置。
- 出口需能解析并连接真实公网地址。使用 Fake-IP DNS 的环境会因保留地址被拒绝，不能继承模型端点例外放宽。
  本工具不借用 HTTP_PROXY/HTTPS_PROXY；需要代理出口时应另行实现并验收受控出口适配器。

### 7.5 定向自动化验收

`tests/test_web_access.py` 使用临时 SQLite、真实本地 TLS 服务和真实 spawn/RPC 覆盖：

- 新库/旧 schema 默认关闭、显式授权、域名/端口/类型/上限严格校验和策略损坏拒绝。
- 私网、元数据、IPv6/转换地址、混合 DNS、域名后缀与 URL 混淆拒绝；私网模型例外不影响网页策略。
- 固定连接地址，Host/SNI/证书主机名保留；设置 HTTPS_PROXY 不改变连接；不携带 Cookie/认证头。
- HTML 活动内容移除、正文截断标记、重定向/压缩/下载/非文本/超大响应/断流/错误字符编码拒绝。
- DNS 阻塞和慢响应的进程级超时、取消、父进程 liveness 丢失回收；真实 Agent 停止入口传播取消。
- 三种执行上下文的实际 RPC、跨用户/issuer 拒绝、不可变旧快照与新任务读取新域名。
- 四个真实进程竞争 SQLite 并发槽、全局硬上限、分钟配额、租约过期和联网期间无数据库写锁。
- HTTP 管理员门禁、参数 422、版本冲突 409、跨 issuer 策略隔离和审计不含敏感查询参数。

真实 TLS 测试的本地域名解析与 CA 由受信测试代码注入；生产策略没有放行私网或自定义 CA 的隐藏开关。
浏览器合成 API 回放另验证默认未勾选、空域名/超限参数拒绝、保存、版本冲突、失败恢复及桌面/移动端布局。
测试结果见后续验收记录；以下为初期单机本地 TLS 夹具验证，不代表真实公网、Linux/nsjail 或生产 OIDC 已验收（多节点 PG + 容器网关验收见第 9.4 节）。

### 7.6 历史基线：网页能力验收记录（2026-11-12）

| 项目 | 结果与证据范围 |
|---|---|
| 完整 Python 回归 | **553 passed in 91.78s**，在独立源码/配置/数据副本运行，未直接对真实工作目录数据执行 pytest |
| 新增网页用例 | 完整套件内包含 **97 项**；真实本地 TLS、真实 spawn/RPC、真实 SQLite 多进程竞争，覆盖第 7.5 节边界 |
| 停止链路证据 | 已实测“只观察 close 会漏掉 AgentRun 的 terminate”先失败，补齐进程代际取消后同一用例通过，不把仅取消 Future 当成停止网络工作 |
| 分块元数据证据 | 超大元数据在读取时被拒绝；避免被 http.client 的 ValueError 包装吞掉明确限额原因，定向 3 项分块用例通过 |
| SSE 单测 | **6 passed**；成功、错误、截断、取消及 reader 释放保持通过 |
| 前端构建 | TypeScript + Vite 通过，静态入口引用的 JS/CSS 均存在；仍有既存约 3.66 MB bundle 告警 |
| 配置浏览器回放 | 默认关闭、空域名/超限参数拦截、策略保存、依赖、409、网络失败恢复、桌面/手机表单通过；合成 API，不写真实设置 |
| 本地服务只读检查 | `/healthz` 与 `/api/agent/capabilities` 均 200；目录 12 项，策略版本 0，网页能力在 3 个上下文均关闭，批准域名数 0 |
| 静态检查 | 10 个涉及 Python 文件 AST/空白检查与 `git diff --check` 通过 |

多主机 PostgreSQL + 远程沙箱/浏览器网关已于第 9 节实现并完成实机验收；运行中任务的一键全局撤权、真实公网出口、
Linux/nsjail 与真实 OIDC IdP 仍属于按部署环境单独验收项。
不把本地 TLS 夹具替换目的地的测试写成生产网络验收。

如果扩展新的第三方计算库，仍需审查依赖、更新锁文件及 `Dockerfile.sandbox` 沙箱镜像；
网络、数据库、原生文件库等外部资源能力则优先通过受控宿主 RPC 入口提供。

## 8. 生产沙箱三大加固与低延迟机制

面向多租户与高频代码执行场景，统一容器/远程沙箱（`core/agent/sandbox/` + `nova_sandbox_gateway.py`）落地了三项关键工程设计：

1. **协议通道与用户输出物理隔离（防 C 扩展冲烂帧边界）**
   - `worker.py` 启动第一时间用 `os.dup(0)` / `os.dup(1)` 将双向 length-prefixed JSON-RPC 协议通道迁移到独立描述符，并调用 `os.set_inheritable(fd, False)`（`O_CLOEXEC`），确保用户子进程即使显式传入 `close_fds=False` 也无法读取或污染协议帧。
   - 随后创建捕获管道并把 fd `1` / `2` 重定向到管道写端（fd `0` 指向 `/dev/null`），由后台守护线程 `_FdCapturePump` 持续读取原生 C 库告警及子进程输出，实时回传 `stdout_chunk` 并在每次执行结束前通过随机排水标记（drain marker）完整落入 `logs`，彻底杜绝 `print()` 或 C 扩展日志破坏 JSON-RPC 帧边界。

2. **Linux 生产环境默认禁止裸跑 `runc`（fail-closed）**
   - `validate_docker_runtime_policy()` 在 `linux` + `NOVA_STUDIO_APP_ENV=prod|production` 下默认拒绝空 runtime 或 `runc`，必须显式配置内核隔离运行时 `NOVA_STUDIO_SANDBOX_DOCKER_RUNTIME=runsc`（gVisor）或 `kata`（Kata Containers）。
   - macOS（自带 Linux VM 层）及开发/测试环境默认放行；若生产部署在单租户独立 VM 节点确需使用默认 `runc`，需显式设置 `NOVA_STUDIO_SANDBOX_ALLOW_RUNC_IN_PRODUCTION=true`（会输出明确告警日志）。

3. **远程沙箱网关预热池（Warm Pool）与库预导入**
   - `SandboxWarmPool` 在远程网关启动时预创建若干已完成 `NOVA_STUDIO_SANDBOX_PREIMPORT`（默认 `numpy,pandas,matplotlib,openpyxl,PIL`）并进入 `ready` 待命态的容器；会话到达后直接认领并立即下发缓存的 `ready` 帧，后台异步补池，用完即毁（严格单会话单容器，不跨会话复用状态）。
   - 网关关闭时通过 FastAPI `lifespan` 统一终止并 `docker rm -f` 全部就绪与启动中容器，确保零残留。
   - 相关环境变量：
     - `NOVA_STUDIO_SANDBOX_WARM_POOL_SIZE`（网关默认 `2`，`0` 表示按需冷启动）
     - `NOVA_STUDIO_SANDBOX_WARM_POOL_TTL_SECONDS`（默认 `600`，过期容器自动回收重建）
     - `NOVA_STUDIO_SANDBOX_PREIMPORT`（逗号分隔模块名，网关开启预热池时默认 `numpy,pandas,matplotlib,openpyxl,PIL`）
   - `GET /healthz` 暴露 `warm_pool_size`、`warm_pool_ready` 与 `preimport` 便于监控与就绪探针观察。

## 9. 无状态多实例部署：网关自注册、按余量调度与远程浏览器

面向多副本无状态业务实例（`app.py`），`nova_sandbox_gateway.py` 同时承接**代码/Shell 持久沙箱**与**隔离浏览器 + noVNC**（`/v1/browser/*`），零新增 Redis / etcd 依赖：

### 9.1 推荐模式：纯 PostgreSQL 自注册发现

每台 `nova_sandbox_gateway` 节点启动时配置：

```bash
NOVA_STUDIO_DATABASE_URL=postgresql://...
NOVA_STUDIO_SANDBOX_GATEWAY_HOST=0.0.0.0
NOVA_STUDIO_SANDBOX_GATEWAY_PORT=8765
NOVA_STUDIO_SANDBOX_GATEWAY_TOKEN=<shared-secret>
NOVA_STUDIO_SANDBOX_GATEWAY_ADVERTISE_URL=http://<内网IP或PodIP>:8765
# 可选：
# NOVA_STUDIO_SANDBOX_GATEWAY_ID=gw-node-1
# NOVA_STUDIO_SANDBOX_GATEWAY_CAPABILITIES=code,browser
# NOVA_STUDIO_SANDBOX_GATEWAY_HEARTBEAT_INTERVAL=5
```

每台业务实例 `tim` 启动时无需填写网关地址：

```bash
NOVA_STUDIO_DATABASE_URL=postgresql://...
NOVA_STUDIO_SANDBOX_BACKEND=remote
NOVA_STUDIO_SANDBOX_REMOTE_TOKEN=<shared-secret>
# 可选显式写法：NOVA_STUDIO_SANDBOX_REMOTE_URL=auto
# 若在某实例强制关闭远程浏览器：NOVA_STUDIO_BROWSER_REMOTE_URL=local
```

核心行为（`core/agent/sandbox/gateway_registry.py`）：
- **自注册与心跳**：网关启动写入 `sandbox_gateway_nodes`（含代码/浏览器实时槽位与 `active`/`draining` 状态），退出时自动注销；心跳超过 `NOVA_STUDIO_SANDBOX_GATEWAY_HEARTBEAT_TTL_SECONDS`（默认 `30` 秒）自动摘除。
- **老会话 0 漂移 + 新会话按余量调度**：`sandbox_session_routes` 固化 `(kind, session_key) -> gateway_id` 绑定，扩容新增网关不影响存量会话；新会话按真实剩余容量与负载率挑选最优节点；故障转移后会改绑新节点避免恢复后横跳。
- **优雅排空（发版/缩容）**：携带 `Bearer` Token 调用 `POST /v1/gateway/drain` 停止接新会话（已有会话继续执行完）；`POST /v1/gateway/activate` 恢复接流。

### 9.2 兼容模式：静态多网关地址（HRW 一致性哈希）

未启用数据库注册表时，仍支持在环境变量中直接逗号分隔填写多个网关地址（自动按 `session_key` 执行 HRW 一致性哈希并支持故障转移与删除广播）：

```bash
NOVA_STUDIO_SANDBOX_REMOTE_URL=ws://gw1:8765/v1/sandbox/sessions,ws://gw2:8765/v1/sandbox/sessions
NOVA_STUDIO_BROWSER_REMOTE_URL=http://gw1:8765,http://gw2:8765
```

### 9.3 跨节点工作区与影子 Git 快照

PostgreSQL 下默认自动启用 `SharedBlobStore`（也可通过 `NOVA_STUDIO_WORKSPACE_STORAGE=db|s3` 显式配置）。工作区文件与影子 Git `git bundle`（单包上限 20 MiB）均按需写穿云端与跨节点水合，支持无共享存储卷场景下的 `/rewind --workspace`、快照对比与分支工作区恢复。

### 9.4 真实 PostgreSQL + Docker 多节点验收记录（2026-12-29）

使用 `scripts/acceptance_pg_docker_multinode.py`（支持 `--skip-browser` 与 `--browser-image`，默认 `nova-studio-browser:latest`）在真实 PostgreSQL 16 + 2 个 `nova_sandbox_gateway` 节点（`gw-1`、`gw-2`）+ 2 个 `tim` 业务实例（`node_a`、`node_b`）+ 真实 Docker 沙箱与浏览器镜像上实测 **8/8 检查通过**，退出后无残留容器：

| 检查项 | 结果 |
|---|---|
| `gateway_auto_discovery` | 双业务实例均自动发现 `["gw-1", "gw-2"]`，`browser_gateway_count: 2` |
| `remote_sandbox_smoke_test` | `node_a`（617ms）与 `node_b`（557ms）均通过，`uid: 65534`，Python `3.13.18`，`has_pandas: true` |
| `persistent_session_and_bg_shell` | 路由至 `gw-1`，跨轮持久会话与异步后台 Shell 正常完成 |
| `gateway_drain_and_activate` | `gw-1` 排空期间新会话自动路由至 `gw-2` |
| `cross_node_workspace_and_snapshots` | 跨节点文件改动、快照 diff 与回滚立即可见 |
| `cross_node_background_subagents` | 跨节点 `steer` 落库与取消同步，取消后再 `steer`/`cancel` 均返回 `409` |
| `cross_node_remote_browser_novnc` | 真实浏览器容器经 WebSocket 隧道返回 `rfb_banner: "RFB 003.008"` |
| `gateway_shutdown_deregistration` | 网关优雅退出后自动注销，剩余 `gw-1` |

验收同步暴露并修复了 3 个真实 PostgreSQL / 多节点缺陷：冷启动并发 DDL 竞争（`affbb17`，PG advisory lock 串行化）、跨节点回滚后本地工作区缓存陈旧（`1b9c5ad`，读时校验 manifest `sha256`）、以及含 `\x00` 字节的 `browser_scope_key` 导致 PG `TEXT` 报错（`cc7a434`，`_normalize_route_key` 哈希归一化）。

## 10. 交互式 PTY 终端与 `/work` 双向增量同步（阶段 ⑤）

在原有非交互 `run_python` / `sandbox_shell` 持久容器之上，新增人机共进的交互式 PTY 终端与工作区闭环（继续保持零 Redis、零新增第三方容器引擎）：

- **PTY 会话管理器**（`core/agent/sandbox/pty_manager.py`）：
  - 基于 `pty.openpty()` + `docker exec -it <container> /bin/bash --norc --noprofile -i`（`TERM=xterm-256color`，工作目录 `/work`），完整继承非 root `65534:65534`、只读根文件系统、`--network=none`、`--cap-drop=ALL`、`--pids-limit` 等加固边界；
  - 使用独立守护线程读取 PTY `master_fd` 并经 `loop.call_soon_threadsafe` 投递到 `asyncio.Queue`（规避 macOS `kqueue` 对 PTY fd 的 `EINVAL`），支持 `64 KiB` 有界 scrollback 重连回放与 `TIOCSWINSZ` + `SIGWINCH` 实时窗口尺寸同步；
  - 容器在被 PTY 附着期间通过 `pty_pin_count` 防止 reaper 误驱逐，同时显式 reset / `/rewind` / 删除会话时会联动销毁 PTY 与容器。
- **跨节点单次票据**（`core/agent/sandbox/terminal_tickets.py`）：
  - SQLite/PostgreSQL 表 `sandbox_terminal_tickets` 仅存 `sha256` 票据哈希，原子单次核销（`used_at IS NULL AND expires_at > now`），支持 Node A 签发、Node B 建立 WebSocket 并防重放。
- **容器 `/work` 双向增量同步与自动回写**（`core/agent/sandbox/work_sync.py`）：
  - 经 `docker exec -i <container> python3 -I -c ...` 执行自包含标准库脚本，无需重建现有 `nova-studio-sandbox:latest` 镜像；
  - 跳过 `inputs/`、点文件、符号链接与 `__pycache__/`，严格校验路径穿越与大小上限（单文件 `10 MiB`、总量 `25 MiB`、最多 `200` 个文件）；
  - `GET /api/agent/bots/{bot_id}/sandbox/workspace/status` 与网关 `GET /v1/sandbox/sessions/{session_key}/work/manifest` 仅返回 `sha256` 元数据清单（不唤醒容器）；`workspace/status` 在保留 `unsynced_count` / `unsynced_files` 兼容字段的同时，拆出 `auto_sync_files`（4 个标准目录内，断开自动回写）、`manual_only_files`（`/work` 根目录等，需手动点「同步到工作区」）与 `host_only_count` / `host_only_files`（宿主标准可写区有但容器 `/work` 无，排除 `inputs/`，仅提示不自动删），支撑前端精确角标、关闭提示与重置告警；
  - **严格 manifest 优先自动增量同步**（可通过 `NOVA_STUDIO_SANDBOX_AUTO_SYNC_WORK=false` 关闭）：
    - 仅同步 4 个标准可写目录（`notes/`、`drafts/`、`scripts/`、`outputs/`），绝不自动拉回 `/work` 根目录临时文件（手动 `POST /workspace/pull` 仍将根目录文件映射至 `drafts/`）；
    - 先比对 `sha256` 清单再按 `only_paths` / 网关 `paths` 精确拉取变更文件（无变更时零文件读取、零 base64、零快照）；
    - 仅在 3 个边界触发：Agent 沙箱工具步骤结束（`WorkspaceSnapshotHook` + `container_sync_fn`，`run_python` 与即使未传 `publish_files` 的 `sandbox_shell` `run` / `poll_bg` 均会触发检查，无变更时跳过冗余 `post_step` 快照；只读任务跳过绑定）、可写 PTY WebSocket 断开（含远程多节点）、以及本地容器**被动回收**（`prune_idle` / LRU 驱逐 / `close_all` 的 `on_before_evict`）；主动销毁（`close_session`、`close_prefix`、`/rewind`、reset）绝不触发保底回写；
    - **已知有意边界**：远程网关空闲 TTL 回收不做跨节点反向回调宿主工作区（网关不持有用户权限/污染态，长跑后台任务请在对话或终端中确认完成后再离开）；容器内删除文件绝不自动删除宿主工作区权威文件（仅通过 `host_only_files` 差异提示）。
    - 4 道安全闸门：只读模式 / 非 `operator`、不可信网页污染（`is_untrusted_web_tainted()`）、`files` 能力关闭或环境变量关闭时一律禁止自动写回；`read_only_mode` 或受污染任务退出时会主动清除该容器的 `on_before_evict` 回调。
  - `POST /api/agent/bots/{bot_id}/sandbox/workspace/pull` 按 `sha256` 增量写回宿主工作区并自动生成 `kind="sandbox_sync"` 的 `ShadowGitRepo` 快照；新建本地持久容器或无既有 PG 路由的新远程持久容器首次就绪时，自动按 `ensure_standard_dirs=True` 推送宿主工作区进 `/work`，与 `/rewind --workspace` 形成闭环。
- **服务端硬只读安全边界与 API Key 作用域**：
  - 非 `operator` 角色用户（`not user.is_operator`）由服务端强制判定 `forced_read_only=true`，即使请求体传入 `read_only: false` 仍签发只读票据、跳过首次工作区推送，并在 `reset`、`workspace/push`、`workspace/pull` 返回 `403`；
  - `files` 能力关闭时 `workspace/push` 与 `workspace/pull` 返回 `403`，首次推送与自动回写同步跳过；
  - PTY 只读模式在本地 WebSocket、远程代理与远程网关三层同时强制拦截（二进制输入与非 `resize`/`ping` 控制帧均返回 `code="read_only"`）；前端 `SandboxTerminalDrawer.tsx` 锁定 `serverReadOnly` 并同步禁用输入与写操作按钮；
  - API Key 作用域映射（`core/api_keys.py`）：`/api/agent/bots/{id}/sandbox/*` 归属 `"chat"`，系统级 `/api/agent/sandbox` 与 `/api/agent/sandbox/*` 归属 `"admin:system"`。
- **远程网关端点**（`core/agent/sandbox/gateway.py`）：
  - `POST /v1/sandbox/terminal/ensure`、`WS /v1/sandbox/terminal`（支持 `read_only=1`）、`POST /v1/sandbox/sessions/{session_key}/work/push`（支持 `ensure_standard_dirs`）、`GET /v1/sandbox/sessions/{session_key}/work/manifest`、`POST /v1/sandbox/sessions/{session_key}/work/pull`（支持可选 `paths` 精确拉取）；全部沿用 Bearer 鉴权与 PG `sandbox_session_routes` 亲和路由；`/healthz` 新增 `pty_sessions`。
- **前端面板**：
  - `SandboxTerminalDrawer.tsx` 基于 `@xterm/xterm` + `@xterm/addon-fit`，支持明暗双主题自适应、断线重连回放、内联二次确认重置容器、一键同步到工作区 / 从工作区拉入、未同步文件角标与服务端 `read_only` 强制锁定；
  - `AgentExtensionsTab.tsx` 新增 `BotSecretsSection.tsx`，接入既有 `GET/DELETE /api/agent/bots/{bot_id}/secrets`（仅显示字段名与更新时间，不回显明文）。
- **实机验收（2026-12-29）**：`scripts/acceptance_pg_docker_multinode.py` 在真实 PostgreSQL 16 + 双网关 + 双业务实例 + 真实 Docker 容器上 **10/10 检查全绿**（含扩展后的 `cross_node_pty_terminal_and_workspace_sync`：写入 `/work/scripts/pty_check.py` 与 `/work/root_scratch.txt`、断开前 `GET /workspace/status` 报出 `scripts/pty_check.py` 未同步、重放票据拒绝、断开后 `scripts/pty_check.py` 自动同步至 PG 工作区且 `node_b` 可读而 `drafts/root_scratch.txt` 未被自动拉回返回 `404`、手动 `pull` 拉回 `drafts/root_scratch.txt` 且 `unchanged_count=1` 并生成快照 `snap_5bce556961fb41c4`、`workspace/status` 归零、跨节点只读 PTY 拦截二进制输入并返回 `code="read_only"` 且放行 `ping→pong`、实时 API Key 作用域校验 `bots:read`→`403` / `chat` 对 `workspace/status`→`200` 对 `sandbox/status`→`403`、退出零残留容器）；Chrome DevTools 此前实机走查确认桌面深/浅色（xterm 主题实时切换、真实敲命令输出 `LIVE_PTY_UID=65534` / `18 107` / `/work`）与移动端（`390×844`）布局无溢出且零 Console Error。

## 11. 本机 Chrome/Edge 扩展双模连接（`Nova Browser Bridge` v0.2.0）与可靠性加固

在隔离容器浏览器（Docker / 远程 Playwright 网关 + `noVNC`）之外，新增可选的**本机浏览器双模执行通道**，复用同一套 `browser_*` 工具面、策略审批与统一 HITL 挂起恢复机制：

### 11.1 扩展架构与多节点反向 WS 转发

- **零构建 MV3 扩展**（`extensions/nova-browser-bridge/`，`v0.2.0`）：仅声明 `debugger`、`tabs`、`storage`、`alarms` 权限；通过反向 WebSocket `WS /api/agent/local-browser/ws`（`Sec-WebSocket-Protocol` 携带设备令牌）主动连回业务后端。
- **配对、租约与多节点转发**（`core/agent/browser/local_store.py`、`local_hub.py`、`apis/agent_local_browser.py`）：
  - 设备配对信息与在线租约持久化在数据库（SQLite / PostgreSQL）；多节点部署下，未直连扩展的业务实例通过内部端点 `POST /api/agent/local-browser/_internal/forward` 将工具指令转发至持有该 WebSocket 的节点执行。
  - **重启与断线重连加固**：修复单节点下 `is_owner_connected()` 仅凭过期 DB 租约误判“在线”的问题；服务启动（`app.py`）调用 `LocalBrowserStore.mark_stale_devices_offline()` 清理残留离线态；优雅关闭时通过 `LocalBrowserHub.close_all()` 下发 WS 关闭码 `1012`（`server restart`），扩展端 `lib/ws-client.js` 收到 `1012` 触发 `500ms` 快速重连；后端对近期（120 秒内）活跃设备保留最长 4 秒重连宽限窗口 `_wait_for_reconnect()`。

### 11.2 核心工具直通、V2 多标签页与非破坏性借用边界

- **核心浏览器工具免延迟检索**：将 `browser_open`、`browser_snapshot`、`browser_screenshot`、`browser_click`、`browser_type`、`browser_scroll`、`browser_press`、`browser_hover`、`browser_select`、`browser_navigate`、`browser_tabs`、`browser_request_help`、`browser_console`、`browser_network` 纳入 `_CORE_TOOL_NAMES`（`core/agent/native_tools.py`），避免多步网页任务反复调用 `search_tools`。
- **V2 交互与穿透能力**：在本地扩展、Docker Playwright worker 与远程网关三端补齐 `browser_hover`、`browser_select`、`browser_navigate`（`back`/`forward`/`reload`）与多标签页管理 `browser_tabs`（`list`/`create`/`select`/`close`/`borrow`/`return`）；快照与点击遍历支持开放 Shadow DOM 与同源 `iframe` 并累加 frame 坐标偏移。
- **非破坏性 `browser_tab_borrow` 安全边界**：借用用户已有标签页前先核实浏览器实际回报的 URL 与标题，并发起统一 HITL 卡片（`kind="browser_tab_borrow"`）等待用户确认；归还或清理会话时严格执行铁律，**绝不对借用标签页调用 `chrome.tabs.remove`**。

### 11.3 真实会话稳定性与 Prompt Cache 前缀加固

- **纯导航标签页点击分级**（`core/agent/browser/policy.py`）：将不含敏感词的 `action="click"`、`target_role="tab"` 归类为 `"read"`，含敏感词仍保持 `"high_risk"` 审批拦截。
- **审批恢复免重复截图与内部预览隔离**：`runtime_preapproved_call_id`（`core/runtime_context.py`）在已批准恢复执行时跳过冗余前置截图；`GeneratedFileSession.save_internal_preview()`（`core/agent/generated_files.py`）将审批/求助预览截图单独保存供 `ConsentGateCard` 展示，不污染 `self.files` 与 `workspace/outputs/`。
- **连续 HITL 恢复提示去重**：避免多次挂起恢复时嵌套包裹多层 `【用户当前需求】` / `【本轮任务边界】`（同时保留命令版本钉选所需的 `capabilities.load_command` 副作用）。
- **截图字体超时兜底**（`core/agent/browser/worker.py`）：`page.screenshot()` 配置 8 秒快速超时并在超时后自动回退 CDP `Page.captureScreenshot`，防止外网/自定义字体加载阻塞。
- **单调批量折叠水位线 `fold_watermark` 与窗口缩放上限**（`core/agent/context_runtime.py`、`native_agent.py`、`checkpoint_store.py`、`engine.py`）：
  - 新增 `compute_intra_run_fold_char_cap(context_window)`：`<= 64k` 保持 `36,000` 字符，`> 64k` 按窗口线性缩放并封顶 `120,000` 字符（`128k` 模型为 `72,000` 字符）；
  - 用 `fold_native_tool_rounds_with_watermark()` 替代无状态滑窗折叠，按单调批次推进并随 `agent_step_checkpoints` / HITL 恢复持久化，且与 `tool_clear_watermark`（`min_watermark`）联动；在未触发批量推进前历史轮次保持字节级不变，避免每步触发 `prefix_diverged_at` 打穿模型 KV Prompt Cache，同时保留 `data:image/` 媒体内容不被截断。

## 12. 双模板 Coding 沙箱（`analytics` / `coding`）与 13/13 PG16 多节点验收

在原有数据分析沙箱镜像（`analytics` / `Dockerfile.sandbox`）之外，新增独立的软件工程模板（`coding` / `Dockerfile.sandbox.coding`），两者按模板灵活切换而不破坏现有数据分析环境：

### 12.1 双模板切换、镜像工具链与安全边界

- **三层模板解析**：支持全局配置、BOT 级能力开关（`sandbox_coding` / `sandbox_template`）以及会话/终端请求级覆盖（`TerminalTicketPayload.template`）；未显式开启 `sandbox_coding` 时保持默认 `analytics` 模板。
- **离线工具链（`nova-studio-sandbox-coding:latest`）**：在 `--read-only --network=none --cap-drop=ALL` 加固条件下实测运行：`uid=65534`、Python `3.13.18`、Node `v22.24.0`、npm `10.9.9`、pnpm `12.15.0`（离线独立安装，不依赖 corepack 联网）、uv `0.13.7`、git `2.47.3`、ripgrep `14.1.1`、fdfind `10.2.0`、jq `1.7`、pytest `8.4.2`、ruff `0.17.8`、GNU patch `2.8`。
- **`/work/repo` 隔离与 PG 仓库快照**：`/work/repo` 严格排除于 `/work` 自动增量同步与 `workspace/status` 之外（`notes/` 等标准目录仍正常自动同步）；仓库状态通过 `CodingRepoSnapshotStore` 持久化在 SQLite/PostgreSQL，支持容器重置后自动恢复 `.git/` 历史与未提交改动，并提供非阻塞 `GET /sandbox/coding/diff` 与 `POST /sandbox/coding/export-patch`。
- **Coding 专属 HTTPS 白名单出口代理**：默认 `--network=none` 断网隔离；仅在显式配置 `egress_allowed_domains` 时按会话注入受控 HTTPS 出口代理，阻断未授权域名与私网/环回/元数据地址（DNS 重绑定防护与流量上限）。

### 12.2 真实 PostgreSQL 16 + 双网关 + 双节点 13/13 实机验收（2026-12-29）

使用 `scripts/acceptance_pg_docker_multinode.py --timeout 120` 在真实 PostgreSQL 16 + 2 个 `nova_sandbox_gateway`（`gw-1`、`gw-2`）+ 2 个业务实例（`node_a`、`node_b`）+ 真实 `analytics` / `coding` / `browser` Docker 镜像上实测 **13/13 全绿**，退出后 `docker ps -a --filter "name=nova-"` 无任何残留容器：

| 检查项 | 实测结果 |
|---|---|
| `gateway_auto_discovery` | 双节点自动发现 `["gw-1", "gw-2"]`，`browser_gateway_count: 2` |
| `remote_sandbox_smoke_test` | `node_a`（`713ms`）/ `node_b`（`599ms`），`uid: 65534`，Python `3.13.18`，`has_pandas: true` |
| `persistent_session_and_bg_shell` | 路由至 `gw-2`，后台 Shell `bg_d72d954e3ac9` 正常 `completed` |
| `gateway_drain_and_activate` | `gw-1` 排空期间新会话自动路由至 `gw-2` |
| `cross_node_workspace_and_snapshots` | 跨节点同步 `notes/release.md` 并生成快照 `snap_67cac579f38440d1` |
| `cross_node_background_subagents` | 跨节点 `steer` 与取消同步（`bgsub_cbaea735279b4706`），取消后再次 `steer`/`cancel` 均返回 `409` |
| `cross_node_remote_browser_novnc` | 远程浏览器容器（`bsess_1929ccae_22f36f8e5a8c`）经 WebSocket 隧道返回 `RFB 003.008` |
| `cross_node_api_keys_rate_limit_secure_secrets_and_strict_rewind` | 跨节点 scoped API Key（`ak_7fca8d0773cf4d7e`）限流/吊销、`secure_form`（`sform_pg_ab9b2474c39a`）PG BYTEA 密文与严格回卷 `409` 通过 |
| `cross_node_pty_terminal_and_workspace_sync` | 自动同步 `scripts/pty_check.py`、手动拉取 `drafts/root_scratch.txt`（`unchanged_count: 1`）、快照 `snap_9331db9ad2ca492a`、只读 PTY 拦截、重放拒绝与 API Key 作用域校验全通过 |
| `cross_node_local_browser_pause_and_version` | 跨节点观察扩展暂停/恢复，`recommended_extension_version: "0.3.0"` |
| `cross_node_coding_sandbox_repo_snapshot_and_diff` | `nova-studio-sandbox-coding:latest` 实测 `CODING_META:65534\|v22.24.0\|2.47.3\|14.1.1`、默认断网、`/work/repo` 隔离、`notes/coding_note.md` 自动同步、`diff` 识别 `app.py`、导出 `coding_accept.patch`、PG 仓库快照 `rsnap_fc7f34a4fa444449` 重置后完整恢复 `.git` `HEAD`（`init`）与脏文件 |
| `cross_node_tenant_quota_readonly_lock_and_mcp_endpoints` | 跨节点租户配额与用量账本（`usage_total_tokens: 120000`、`usage_cache_hit_ratio: 0.6`）；跨节点持久化只读锁拦截 `work/push`（`403`）并强制终端票据只读（`read_only_ticket_forced: true`）；`/mcp/pg-ops` 多端点鉴权（会话 `403`、未授权 Key `403`、授权 Key `200`、删除后 `404`）全通过 |
| `gateway_shutdown_deregistration` | 网关优雅退出后自动注销，剩余 `gw-1` |

本轮实机验收额外暴露并修复了 **4 个真实缺陷**：
1. **`Dockerfile.sandbox.coding` 离线 `pnpm` 不可用**：原 `corepack` 软链在 `--network=none` 下无法使用且输出 `0.37.0`；已改为独立安装 `pnpm@12.15.0` 并直接链接原生二进制 `../lib/node_modules/pnpm/pnpm`。
2. **远程终端建票据 503 `TypeError`**：`core/agent/sandbox/remote_backend.py` 的 `ensure_remote_terminal_session()` 缺失 `template` 形参，导致 `POST /sandbox/terminal/ticket` 传参报错；已补齐并透传模板参数。
3. **跨节点 PTY 建连默认模板误驱逐 `coding` 容器**：`core/agent/sandbox/gateway.py` 的 `WS /v1/sandbox/terminal` 在无 `?template=` 时按默认 `analytics` 校验并驱逐刚建好的 `coding` 容器，且 `apis/agent_sandbox_terminal.py` / `remote_backend.py` 未完整透传模板与复用已有本地容器；已修复三处链路并补充回归单测（`test_sandbox_coding_snapshots_and_diff.py`）。
4. **跨节点租户配额策略 5 秒进程内缓存陈旧**：`node_a` 调用 `PUT /api/auth/tenant-quota` 更新后，`node_b` 立即调用 `GET /api/auth/tenant-quota` 或 `resolve_effective_read_only()` 会命中 5 秒本地 TTL 缓存读到旧策略；已在 `core/agent/tenant_governance.py` 为 `load_tenant_quota_policy()` 增加 `use_cache: bool = True`，并在 `resolve_effective_read_only()` 以及 `apis/auth_governance_routes.py` 的 `GET/PUT /tenant-quota` 传入 `use_cache=False`（`tests/test_tenant_quota_cost_and_readonly_lock.py` 回归全通过）。

#### Stage 3D/3E 真实浏览器 UI 走查（Chrome DevTools MCP）

在隔离临时服务（`http://127.0.0.1:18765`，临时库已清理）上逐屏验证 4 个新增界面，全程零 `console.error`：
- **安全策略（`TenantQuotaAndCostCard`）**：`1440×900` 深浅色模式与 `500×844` 窄屏均无横向溢出；「保存配额策略」触发 `PUT /api/auth/tenant-quota [200]`；统计视图切至「按智能体」正常显示 `default_assistant`。
- **MCP 对外网关（`McpPublishedEndpointsSection`）**：正常渲染 `/mcp/demo-ops` 与展开后的「新建端点」表单，无溢出。
- **聊天页持久化「只读」锁（`AgentChatComposer`）**：点击开启后提示已持久化到服务端；执行忽略缓存的硬刷新（`ignoreCache=true`）后仍保持 `pressed`（`GET /api/agent/bots/default_assistant/read-only-lock [200]`）；再次点击成功关闭（`PUT /api/agent/bots/default_assistant/read-only-lock [200]`）。
- **MCP 动态上下文请求头（`McpAuthSection` / `ExtensionDrawer`）**：展开「动态上下文请求头（可选）」后点击 `{{principal.subject}}` 快捷标签，正常插入 `X-Nova-User: {{principal.subject}}`。

### 12.3 Linux 生产强隔离预检与部署套件

Linux 生产环境启用 `gVisor (runsc)` / `Kata` 与 `--internal` 隔离网络时，请参阅 [production-sandbox-isolation-runbook.md](operations/production-sandbox-isolation-runbook.md) 及 `deploy/production/`、`deploy/systemd/nova-sandbox-gateway.service` 模板。独立沙箱网关节点启动前可执行 `scripts/check_deployment.py --sandbox-only --check-coding-sandbox --check-browser-sandbox` 做 fail-closed 预检（支持 `--skip-docker-inspect` 供无 Docker socket 的 API 节点使用）。
