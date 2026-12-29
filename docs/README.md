# Nova Studio 文档中心

本目录仅保留现役文档、架构决策、API 契约与运维手册；历史阶段的审查、验收、调研与过程设计稿已归档至 [`archive/`](archive/)。

> **命名说明**：项目展示名、环境变量前缀、默认数据库与 MCP 入口已统一收口为 **Nova Studio** / `NOVA_STUDIO_*` / `nova_studio.sqlite3` / `nova_mcp_server.py`（见 [ADR-0006](adr/0006-nova-studio-namespace-cutover.md)）。

## 1. 架构决策记录（ADR）

| 编号 | 文档 | 状态 |
| --- | --- | --- |
| 索引 | [adr/README.md](adr/README.md) | 现役 |
| ADR-0001 | [持久化分层与任务后端演进](adr/0001-persistence-and-task-backend.md) | Accepted |
| ADR-0002 | [TC Studio 运行命名空间收口](adr/0002-tc-studio-namespace-compatibility.md) | Superseded by ADR-0006 |
| ADR-0003 | [MCP 包自动准备与个人使用分层](adr/0003-mcp-automatic-package-builds.md) | Accepted |
| ADR-0004 | [脚本技能、技能包与 MCP 的独立契约](adr/0004-script-skills-and-skill-packages.md) | Accepted |
| ADR-0005 | [面向多云与多协议并存的平台统一架构重构](adr/0005-multi-protocol-platform-architecture.md) | Completed |
| ADR-0006 | [Nova Studio 运行命名空间与外部契约彻底收口](adr/0006-nova-studio-namespace-cutover.md) | Completed |

## 2. 接口契约与接入指南

- [智能体 Harness 架构参考](AGENT_HARNESS_ARCHITECTURE.md) —— 上下文/KV 缓存、模型注册表、断点续跑与限流自动恢复、隔离多 Agent 协同、记忆撤销/防复写、只读主动巡逻、可观测与每日保留清理
- [批量调用与文档同步持久化契约](api/batch-task-persistence-contract.md) —— 多协议批量任务、预检、幂等键、SSE 回放、文档同步失败重试与单机边界
- [MCP 网关说明](mcp-server.md) —— 独立 / 挂载 `Nova Studio Cloud MCP Server` 的策略、工具与配置
- [MCP 使用指南](MCP_SETUP_GUIDE.md) —— 在「系统配置 → 扩展技能」全局管理外部 MCP 与在智能体按需启用、认证与排障
- [MCP 可试用示例](MCP_WORKING_EXAMPLES.md) —— HTTP 与 stdio 两个免密钥示例
- [技能与 MCP 支持范围](SKILLS_AND_MCP_SUPPORT.md) —— 脚本技能、`SKILL.md` 技能包、浏览器能力与 MCP 的契约边界
- [沙箱能力与扩展约定](SANDBOX_CAPABILITIES_AND_EXTENSION.md) —— 隔离容器/远程沙箱、可视化浏览器、`web_fetch`/`web_search` 与能力目录规范
- [网络策略参考](NETWORK_POLICY_REFERENCE.md) —— 双模出站策略、SSRF/Fake-IP 防护、浏览器代理与权威资料背景
- [腾讯云 API 3.0 接入指南](TENCENTCLOUD_API3_INTEGRATION_GUIDE.md) —— 扩展内置腾讯云 API 3.0 服务目录与文档缓存
- [PDF 报告生成说明](PDF_REPORT_GENERATION.md) —— 智能助手 PDF 报告生成与字体配置

## 3. 部署与运维手册

- [SQLite 单机运行与验收手册](operations/sqlite-single-host-runbook.md)
- [PostgreSQL 部署与运行手册](operations/postgres-deployment-runbook.md)
- [Linux 生产环境沙箱强隔离部署手册（gVisor / Kata）](operations/production-sandbox-isolation-runbook.md)
- [Linux 单机多进程验收记录 (2026-11-07)](operations/linux-single-host-acceptance-2026-11-07.md)

## 4. 历史归档（`archive/`）

[`archive/`](archive/) 保存了项目演进过程中的 41 份历史设计、评审、阶段收尾与调研文档（包含扩展平台设计稿、WeKnora 对照、2026-11-16/17 复核与验收记录等），用于溯源历史决策，不再作为日常开发入口维护。
