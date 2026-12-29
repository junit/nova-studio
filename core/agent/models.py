"""
智能体数据模型定义：智能体实体、自增强提示词规则、长期记忆与自编技能
"""

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ReasoningEffort = Literal["default", "off", "low", "medium", "high"]
REASONING_EFFORT_VALUES: tuple[str, ...] = ("default", "off", "low", "medium", "high")
ApiProtocol = Literal[
    "auto",
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
]
API_PROTOCOL_VALUES: tuple[str, ...] = (
    "auto",
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
)

from .constants import (
    DEFAULT_STREAM_MAX_STEPS,
    DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
    DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
    DEFAULT_WORKING_MEMORY_TURNS,
    MAX_STREAM_MAX_STEPS,
    MAX_TOPIC_IDLE_TIMEOUT_MINUTES,
    MAX_WORKING_MEMORY_CHAR_BUDGET,
    MAX_WORKING_MEMORY_TURNS,
    MIN_STREAM_MAX_STEPS,
    MIN_WORKING_MEMORY_CHAR_BUDGET,
    MIN_WORKING_MEMORY_TURNS,
)
from .providers import DEFAULT_BASE_URL, DEFAULT_MODEL_NAME, DEFAULT_PROVIDER_ID


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class LearnedGuideline(BaseModel):
    """智能体自主增强或学习到的行为准则"""

    id: str = Field(..., description="准则唯一 ID")
    instruction: str = Field(..., description="增强的具体指令内容")
    reason: str = Field(default="", description="自我强化的原因或背景说明")
    created_at: str = Field(default_factory=now_iso)


class MemoryItem(BaseModel):
    """智能体长期事实记忆条目"""

    key: str = Field(..., description="记忆键名或标识")
    content: str = Field(..., description="记忆内容详情")
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ScriptSkillItem(BaseModel):
    """智能体自编并持久化的技能"""

    name: str = Field(..., description="技能名称（字母数字下划线）")
    description: str = Field(..., description="技能功能描述")
    code: str = Field(..., description="技能执行的 Python 脚本代码")
    input_schema: dict[str, Any] = Field(
        default_factory=dict, description="入参模式说明"
    )
    schema_format: str = "description-map"
    revision: int = 1
    validation_status: str = "not_run"
    created_at: str = Field(default_factory=now_iso)
    integrity_status: str = Field(
        default="unknown",
        description="技能源码完整性状态：verified、missing、mismatch 或 unknown",
    )
    integrity_error: str | None = Field(
        default=None,
        description="源码哈希校验失败时的可诊断原因",
    )


class BotCapabilities(BaseModel):
    """单智能体能力开关覆写（None 表示继承全局策略与 service_scope 默认行为）。"""

    cloud: bool | None = Field(default=None, description="云业务接口与文档检索")
    sandbox_shell: bool | None = Field(default=None, description="沙箱工作区 Shell")
    sandbox_coding: bool | None = Field(default=None, description="代码开发沙箱模板")
    sandbox_template: Literal["analytics", "coding"] = Field(
        default="analytics",
        description="默认沙箱模板：analytics（数据分析）或 coding（代码开发）",
    )
    web_search: bool | None = Field(default=None, description="联网搜索")
    web_fetch: bool | None = Field(default=None, description="网页抓取 (web_fetch)")
    browser: bool | None = Field(default=None, description="隔离浏览器沙箱")
    delegation: bool | None = Field(default=None, description="多智能体协同委派")
    memory: bool | None = Field(default=None, description="长期记忆与跨会话检索")
    knowledge: bool | None = Field(default=None, description="知识库检索")
    mcp: bool | None = Field(default=None, description="MCP 外部扩展连接")
    skill_packages: bool | None = Field(default=None, description="SKILL.md 标准技能包")
    script_skills: bool | None = Field(default=None, description="单助手 Python 脚本技能")
    default_read_only: bool = Field(default=False, description="进入会话时默认开启只读安全模式")


class KnowledgeRetrievalConfig(BaseModel):
    """单智能体知识库检索参数配置。"""

    auto_recall_enabled: bool = Field(default=True, description="是否在每轮对话前自动召回知识库")
    top_k: int = Field(default=4, ge=1, le=20, description="search_knowledge 工具默认返回条数")
    min_score: float = Field(default=0.05, ge=0.0, le=1.0, description="search_knowledge 最低相关度阈值")
    auto_recall_top_k: int = Field(default=3, ge=1, le=10, description="自动召回返回条数")
    auto_recall_min_score: float = Field(default=0.15, ge=0.0, le=1.0, description="自动召回最低相关度阈值")


class BotStats(BaseModel):
    """智能体运行与消耗统计数据"""

    total_runs: int = Field(default=0, description="累计对话执行次数")
    total_tokens: int = Field(default=0, description="累计消耗 Token 总量")
    total_code_executions: int = Field(
        default=0, description="累计沙箱 Python 脚本执行次数"
    )
    total_duration_seconds: float = Field(default=0.0, description="累计执行耗时 (秒)")


class BotConfig(BaseModel):
    """智能体实体配置"""

    id: str = Field(..., description="智能体唯一标识符")
    owner_id: str | None = Field(default=None, description="资源所有者 OIDC subject")
    issuer: str = Field(default="", description="资源所有者的 OIDC issuer")
    tenant_id: str = Field(default="", description="资源所属租户")
    visibility: str = Field(default="private", description="智能体可见性：public 或 private")
    is_builtin: bool = Field(default=False, description="是否为系统内置智能体")
    is_default: bool = Field(default=False, description="是否为系统默认主控智能体")
    readonly_definition: bool = Field(default=False, description="基础设定与名称描述是否受系统只读保护")
    can_create_bots: bool = Field(default=False, description="是否具备通过 create_bot 孵化新智能体的权限")
    builtin_revision: int = Field(default=0, description="内置智能体人设模版修订版本号")
    service_scope: str = Field(default="all", description="所属云服务域范围：all / im / live 等")
    name: str = Field(..., description="智能体名称")
    avatar: str = Field(default="🤖", description="头像 Emoji")
    description: str = Field(default="", description="简短功能描述")
    base_prompt: str = Field(
        default="你是一个专业的腾讯云多业务智能架构管家，具备调度腾讯云各业务全量接口（云直播 API 3.0、即时通信 IM REST 等）、编写与执行 Python 脚本、自我沉淀技能以及长期记忆的能力。",
        description="基础人设提示词",
    )
    learned_guidelines: list[LearnedGuideline] = Field(
        default_factory=list, description="自主增强的提示词准则列表"
    )
    suggested_prompts: list[str] = Field(
        default_factory=list, description="根据人格推荐的快捷提问/指令"
    )
    model_override: dict[str, Any] | None = Field(
        default=None, description="专属模型配置（如指定特殊模型），为空则沿用全局配置"
    )
    max_steps: int | None = Field(
        default=None, description="智能体专属最大执行步数覆盖，未设置则使用模型/全局默认"
    )
    context_budget: int | None = Field(
        default=None, description="智能体专属即时工作记忆总字符预算覆盖"
    )
    max_context_turns: int | None = Field(
        default=None, description="智能体专属即时工作记忆最大轮数覆盖"
    )
    capabilities: BotCapabilities = Field(
        default_factory=BotCapabilities,
        description="单智能体能力开关覆写（仅收紧不越权；轻量模式允许豁免全局已启用的能力）",
    )
    knowledge_retrieval: KnowledgeRetrievalConfig = Field(
        default_factory=KnowledgeRetrievalConfig,
        description="知识库检索与每轮自动召回参数",
    )
    stats: BotStats = Field(
        default_factory=BotStats, description="累计执行与 Token 消耗统计"
    )
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ProviderProfile(BaseModel):
    """单个模型厂商独立保存的连接档案。"""

    model_name: str = Field(default="", description="模型名称")
    base_url: str = Field(default="", description="OpenAI 兼容 Base URL")
    api_key: str = Field(default="", description="API 秘钥（对外脱敏展示）")
    summary_model_name: str = Field(
        default="", description="可选：用于后台语义压缩的轻量模型标识，留空则复用主模型"
    )
    fallback_models: list[str] = Field(
        default_factory=list,
        description="可选：同提供商/网关下的备选降级模型列表",
    )
    reasoning_effort: ReasoningEffort = Field(
        default="default",
        description="思考强度：default / off / low / medium / high",
    )
    api_protocol: ApiProtocol = Field(
        default="auto",
        description="模型接口协议：auto 自动识别或显式指定",
    )


class EmbeddingConfig(BaseModel):
    """知识库向量化（Embedding）模型配置；支持复用当前默认/已配厂商档案或自定义。"""

    enabled: bool = Field(default=False, description="是否启用向量语义召回（BM25 + Embedding RRF）")
    provider: str = Field(
        default="",
        description="接入来源：留空复用当前默认厂商、已保存厂商 ID（如 siliconflow/openai/ollama）或 custom 自定义",
    )
    model_name: str = Field(default="", description="Embedding 模型标识，如 text-embedding-3-small / BAAI/bge-m3")
    base_url: str = Field(default="", description="可选：Embedding 服务 Base URL")
    api_key: str = Field(default="", description="可选：Embedding 服务 API Key（对外脱敏展示）")


class RerankConfig(BaseModel):
    """知识库重排（Rerank）模型配置；支持复用当前默认/已配厂商档案或自定义。"""

    enabled: bool = Field(default=False, description="是否启用 Reranker 精排")
    provider: str = Field(
        default="",
        description="接入来源：留空复用当前默认厂商、已保存厂商 ID（如 siliconflow/openai/ollama）或 custom 自定义",
    )
    model_name: str = Field(default="", description="Rerank 模型标识，如 BAAI/bge-reranker-v2-m3")
    base_url: str = Field(default="", description="可选：Rerank 服务 Base URL")
    api_key: str = Field(default="", description="可选：Rerank 服务 API Key（对外脱敏展示）")
    top_n: int = Field(default=4, ge=1, le=20, description="精排返回片段数")


class VisionConfig(BaseModel):
    """视觉旁路读图模型（VLM）配置；支持复用当前默认/已配厂商档案或自定义。"""

    enabled: bool = Field(default=False, description="是否启用 VLM 旁路读图桥接")
    provider: str = Field(
        default="",
        description="接入来源：留空复用当前默认厂商、已保存厂商 ID 或 custom 自定义",
    )
    model_name: str = Field(
        default="",
        description="视觉模型标识，如 gpt-4o-mini / glm-4v-flash / qwen2.5-vl-7b-instruct",
    )
    base_url: str = Field(default="", description="可选：VLM 服务 Base URL")
    api_key: str = Field(default="", description="可选：VLM 服务 API Key（对外脱敏展示）")
    api_protocol: ApiProtocol = Field(
        default="auto",
        description="VLM 接口协议：auto 自动识别或显式指定",
    )


ModelKind = Literal["chat", "embedding", "rerank", "vision"]


class ModelChannel(BaseModel):
    """模型渠道 / 网关凭证（可被多个已注册模型复用，改一次密钥全渠道生效）。"""

    id: str = Field(..., min_length=1, max_length=64, description="渠道唯一 ID（内置厂商 ID 或 gw_xxx）")
    name: str = Field(..., min_length=1, max_length=128, description="渠道显示名称")
    provider_type: str = Field(default="custom", max_length=64, description="协议/厂商类型：deepseek/openai/anthropic/google/ollama/custom 等")
    base_url: str = Field(default="", max_length=2048, description="网关 Base URL")
    api_key: str = Field(default="", max_length=4096, description="API 密钥（持久化加密，对外脱敏）")
    api_protocol: ApiProtocol = Field(default="auto", description="接口协议：auto 或显式指定")
    is_builtin: bool = Field(default=False, description="是否为内置预设厂商渠道")


class RegisteredModel(BaseModel):
    """模型库中的单个独立模型资产。"""

    id: str = Field(..., min_length=1, max_length=96, description="模型条目唯一 ID")
    channel_id: str = Field(..., min_length=1, max_length=64, description="所属渠道 ID")
    model_name: str = Field(..., min_length=1, max_length=256, description="上游真实模型标识")
    display_name: str = Field(default="", max_length=128, description="可选展示别名")
    kind: ModelKind = Field(default="chat", description="模型用途类型：chat / embedding / rerank / vision")
    enabled: bool = Field(default=True, description="是否启用（停用后不在选择器中展示）")
    context_window: int | None = Field(default=None, ge=0, le=10_000_000, description="上下文窗口（Token）")
    supports_vision: bool = Field(default=False, description="是否支持视觉/图片输入")
    supports_reasoning: bool = Field(default=False, description="是否支持推理/思考模式")
    api_protocol: Literal["", "auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="", description="可选：单模型协议覆写，空串表示继承渠道"
    )
    description: str = Field(default="", max_length=512, description="备注说明")


class ModelRoleDefaults(BaseModel):
    """全局各业务角色绑定的默认模型 ID（引用 RegisteredModel.id）。"""

    chat_model_id: str = Field(default="", max_length=96, description="默认对话模型 ID")
    summary_model_id: str = Field(default="", max_length=96, description="摘要压缩模型 ID（留空复用对话模型）")
    fallback_model_ids: list[str] = Field(default_factory=list, description="故障降级模型 ID 池（最多 5 个）")
    embedding_model_id: str = Field(default="", max_length=96, description="知识库向量化模型 ID")
    rerank_model_id: str = Field(default="", max_length=96, description="知识库重排模型 ID")
    vision_model_id: str = Field(default="", max_length=96, description="视觉旁路读图模型 ID")


class LLMConfig(BaseModel):
    """大模型提供商连接配置"""

    provider: str = Field(
        default=DEFAULT_PROVIDER_ID, description="提供商：deepseek, qwen, ollama, openai, custom 等"
    )
    model_name: str = Field(default=DEFAULT_MODEL_NAME, description="模型名称")
    base_url: str = Field(
        default=DEFAULT_BASE_URL, description="OpenAI 兼容 Base URL"
    )
    api_key: str = Field(default="", description="API 秘钥（支持前端脱敏展示）")
    temperature: float = Field(
        default=0.2, ge=0.0, le=2.0, description="采样温度（工具调用与代码执行推荐低温 0.1~0.3）"
    )
    reasoning_effort: ReasoningEffort = Field(
        default="default",
        description="思考强度：default / off / low / medium / high",
    )
    api_protocol: ApiProtocol = Field(
        default="auto",
        description="模型接口协议：auto 自动识别或显式指定",
    )
    max_steps: int = Field(
        default=DEFAULT_STREAM_MAX_STEPS,
        ge=MIN_STREAM_MAX_STEPS,
        le=MAX_STREAM_MAX_STEPS,
        description="单次任务最大执行步数（推荐 20~50 轮）",
    )
    context_budget: int = Field(
        default=DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
        ge=MIN_WORKING_MEMORY_CHAR_BUDGET,
        le=MAX_WORKING_MEMORY_CHAR_BUDGET,
        description="即时工作记忆总字符预算 (如 16000~128000)",
    )
    max_context_turns: int = Field(
        default=DEFAULT_WORKING_MEMORY_TURNS,
        ge=MIN_WORKING_MEMORY_TURNS,
        le=MAX_WORKING_MEMORY_TURNS,
        description="即时高保真工作区保留的最大对话轮数",
    )
    summary_model_name: str = Field(
        default="", description="可选：用于后台语义压缩的轻量模型标识，留空则复用主模型"
    )
    fallback_models: list[str] = Field(
        default_factory=list,
        description="可选：同提供商/网关下的备选降级模型列表，主模型限流或故障时自动切换",
    )
    topic_idle_timeout_minutes: int = Field(
        default=DEFAULT_TOPIC_IDLE_TIMEOUT_MINUTES,
        ge=0,
        le=MAX_TOPIC_IDLE_TIMEOUT_MINUTES,
        description="话题静默自动切段超时（分钟），0 表示关闭",
    )
    provider_profiles: dict[str, ProviderProfile] = Field(
        default_factory=dict,
        description="按厂商保存的独立连接档案",
    )
    embedding: EmbeddingConfig = Field(
        default_factory=EmbeddingConfig,
        description="知识库向量化模型配置",
    )
    rerank: RerankConfig = Field(
        default_factory=RerankConfig,
        description="知识库重排模型配置",
    )
    vision: VisionConfig = Field(
        default_factory=VisionConfig,
        description="视觉旁路读图模型（VLM）配置",
    )
    model_channels: list[ModelChannel] = Field(
        default_factory=list,
        description="模型渠道 / 网关凭证列表（v3 模型库）",
    )
    registered_models: list[RegisteredModel] = Field(
        default_factory=list,
        description="模型库中已注册的独立模型资产（v3 模型库）",
    )
    role_defaults: ModelRoleDefaults = Field(
        default_factory=ModelRoleDefaults,
        description="全局各业务角色绑定的默认模型 ID（v3 模型库）",
    )
