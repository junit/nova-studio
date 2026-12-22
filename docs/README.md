# Nova Studio 文档中心

本目录仅保留现役文档、架构决策、API 契约与运维手册；历史阶段的审查、验收、调研与过程设计稿已归档至 [`archive/`](archive/)。

> **命名说明**：项目对外展示名已统一为 **Nova Studio**（原 `TC Studio`）。为保持部署兼容，运行期环境变量与数据库文件名仍沿用 `TC_STUDIO_*` / `tc_studio.sqlite3`（见 [ADR-0002](adr/0002-tc-studio-namespace-compatibility.md)）。

## 1. 架构决策记录（ADR）

| 编号 | 文档 | 状态 |
| --- | --- | --- |
| 索引 | [adr/README.md](adr/README.md) | 现役 |
| ADR-0001 | [持久化分层与任务后端演进](adr/0001-persistence-and-task-backend.md) | Accepted |
| ADR-0002 | [TC Studio 运行命名空间收口](adr/0002-tc-studio-namespace-compatibility.md) | Completed |
| ADR-0003 | [MCP 包自动准备与个人使用分层](adr/0003-mcp-automatic-package-builds.md) | Accepted |
| ADR-0004 | [脚本技能、技能包与 MCP 的独立契约](adr/0004-script-skills-and-skill-packages.md) | Accepted |
| ADR-0005 | [面向多云与多协议并存的平台统一架构重构](adr/0005-multi-protocol-platform-architecture.md) | Completed |

## 2. 接口契约与接入指南

- [批量调用与文档同步持久化契约](api/batch-task-persistence-contract.md) —— 多协议批量任务、预检、幂等键、SSE 回放、文档同步失败重试与单机边界
- [MCP 网关说明](mcp-server.md) —— 独立 / 挂载 `Nova Studio Cloud MCP Server` 的策略、工具与配置
- [MCP 使用指南](MCP_SETUP_GUIDE.md) —— 用户侧添加、授权、选工具与关联智能助手的操作流程
- [MCP 可试用示例](MCP_WORKING_EXAMPLES.md) —— HTTP 与 stdio 两个免密钥示例
- [技能与 MCP 支持范围](SKILLS_AND_MCP_SUPPORT.md) —— 脚本技能、`SKILL.md` 技能包与 MCP 的契约边界
- [沙箱能力与扩展约定](SANDBOX_CAPABILITIES_AND_EXTENSION.md) —— 受控执行器、能力注册与扩展规范
- [网络策略参考](NETWORK_POLICY_REFERENCE.md) —— 出站域名规则、Fake-IP 例外与部署优先级
- [腾讯云 API 3.0 接入指南](TENCENTCLOUD_API3_INTEGRATION_GUIDE.md) —— 扩展内置腾讯云 API 3.0 服务目录与文档缓存
- [PDF 报告生成说明](PDF_REPORT_GENERATION.md) —— 智能助手 PDF 报告生成与字体配置

## 3. 部署与运维手册

- [SQLite 单机运行与验收手册](operations/sqlite-single-host-runbook.md)
- [PostgreSQL 部署与运行手册](operations/postgres-deployment-runbook.md)
- [Linux 单机多进程验收记录 (2026-11-07)](operations/linux-single-host-acceptance-2026-11-07.md)

## 4. 历史归档（`archive/`）

[`archive/`](archive/) 保存了项目演进过程中的 41 份历史设计、评审、阶段收尾与调研文档（包含扩展平台设计稿、WeKnora 对照、2026-11-16/17 复核与验收记录等），用于溯源历史决策，不再作为日常开发入口维护。
