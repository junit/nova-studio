# Architecture Decision Records

本目录记录 Nova Studio（兼容旧 TIM Studio/Nova）的重要架构决策。

## 索引

| ADR | 标题 | 状态 | 日期 |
| --- | --- | --- | --- |
| [0001](0001-persistence-and-task-backend.md) | 持久化分层与任务后端演进 | Accepted（分阶段实施） | 2026-11-07 |
| [0002](0002-tc-studio-namespace-compatibility.md) | TC Studio 运行命名空间收口 | Superseded by ADR-0006 | 2026-12-06 |
| [0003](0003-mcp-automatic-package-builds.md) | MCP 包自动准备与个人使用分层 | Accepted（标准公开 npm / wheel-only PyPI 已实现） | 2026-11-15 |
| [0004](0004-script-skills-and-skill-packages.md) | 脚本技能、技能包与 MCP 的独立契约 | Accepted（已实现，本地验收通过） | 2026-11-17 |
| [0005](0005-multi-protocol-platform-architecture.md) | 面向多云与多协议并存的平台统一架构重构 | Completed（Phase 1-4 已全部完成并通过前后端整体验证） | 2026-12-18 |
| [0006](0006-nova-studio-namespace-cutover.md) | Nova Studio 运行命名空间与外部契约彻底收口 | Completed | 2026-12-22 |

## 状态说明

- **Proposed**：方案讨论中，尚未作为实施约束。
- **Accepted**：方案已经确定，后续实现应遵守。
- **Deprecated**：不再推荐，但历史原因仍保留。
- **Superseded**：被新的 ADR 替代。
- **Rejected**：评估过但明确不采用。
