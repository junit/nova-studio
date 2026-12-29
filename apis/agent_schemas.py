"""Request models and input limits for agent HTTP routes."""

import json
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.agent.commands import CommandInvocation
from core.agent.constants import (
    DEFAULT_STREAM_MAX_STEPS,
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
from core.agent.questions import MAX_OTHER_CHARS, MAX_QUESTIONS, MAX_REPLY_CHARS
from core.agent.tools import MAX_SKILL_CODE_BYTES
from core.agent.browser.policy import BrowserPolicy
from core.agent.models import BotCapabilities
from core.agent.web_policy import WebFetchPolicy
from core.network_rules import WebsiteRules
from core.network_settings import PrivateOrigins

MAX_ATTACHMENT_META_BYTES = 128 * 1024
# The upload endpoint embeds image files up to 3 MiB as a base64 data URL.
# Base64 expands that payload to roughly 4 MiB; leave room for the data URL
# prefix and a small amount of content-type variation at the request boundary.
MAX_ATTACHMENT_DATA_URL_LENGTH = 5 * 1024 * 1024
MAX_PROVIDER_NAME_CHARS = 64
MAX_MODEL_NAME_CHARS = 256
MAX_MODEL_URL_CHARS = 2048
MAX_MODEL_API_KEY_CHARS = 4096
MAX_MODEL_OVERRIDE_BYTES = 32 * 1024
MAX_BOT_NAME_CHARS = 128
MAX_BOT_GOAL_CHARS = 4_096
MAX_BOT_DESCRIPTION_CHARS = 8_192
MAX_BOT_PROMPT_CHARS = 65_536
MAX_BOT_PROMPT_ITEM_CHARS = 1_024
MAX_MEMORY_KEY_CHARS = 256
MAX_MEMORY_CONTENT_CHARS = 16_384
MAX_GUIDELINE_INSTRUCTION_CHARS = 16_384
MAX_GUIDELINE_REASON_CHARS = 4_096
MAX_KNOWLEDGE_QUERY_CHARS = 4_096


def _bound_json_bytes(value: Optional[Dict[str, Any]], *, label: str) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    if len(encoded) > MAX_MODEL_OVERRIDE_BYTES:
        raise ValueError(f"{label}超过 {MAX_MODEL_OVERRIDE_BYTES // 1024} KiB 限制")
    return value


def _validate_model_override(value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    bounded = _bound_json_bytes(value, label="专属模型配置")
    if bounded is None:
        return None
    validated = BotModelOverrideSchema.model_validate(bounded)
    return {
        k: v
        for k, v in validated.model_dump(exclude_unset=True).items()
        if k in bounded
    }


class BotModelOverrideSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: Optional[str] = Field(default=None, max_length=96, description="已注册模型 ID（v3 模型库）")
    provider: Optional[str] = Field(default=None, max_length=MAX_PROVIDER_NAME_CHARS)
    model_name: Optional[str] = Field(default=None, max_length=MAX_MODEL_NAME_CHARS)
    base_url: Optional[str] = Field(default=None, max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    api_key_masked: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    has_api_key: Optional[bool] = None
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    reasoning_effort: Optional[Literal["default", "off", "low", "medium", "high"]] = Field(
        default=None,
        description="思考强度覆写：default / off / low / medium / high",
    )
    api_protocol: Optional[Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"]] = Field(
        default=None,
        description="接口协议覆写",
    )
    max_steps: Optional[int] = Field(
        default=None, ge=MIN_STREAM_MAX_STEPS, le=MAX_STREAM_MAX_STEPS
    )
    context_budget: Optional[int] = Field(
        default=None, ge=MIN_WORKING_MEMORY_CHAR_BUDGET, le=MAX_WORKING_MEMORY_CHAR_BUDGET
    )
    max_context_turns: Optional[int] = Field(
        default=None, ge=MIN_WORKING_MEMORY_TURNS, le=MAX_WORKING_MEMORY_TURNS
    )


class EmbeddingConfigPayload(BaseModel):
    enabled: bool = Field(default=False)
    provider: str = Field(default="", max_length=MAX_PROVIDER_NAME_CHARS)
    model_name: str = Field(default="", max_length=MAX_MODEL_NAME_CHARS)
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)


class RerankConfigPayload(BaseModel):
    enabled: bool = Field(default=False)
    provider: str = Field(default="", max_length=MAX_PROVIDER_NAME_CHARS)
    model_name: str = Field(default="", max_length=MAX_MODEL_NAME_CHARS)
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    top_n: int = Field(default=4, ge=1, le=20)


class VisionConfigPayload(BaseModel):
    enabled: bool = Field(default=False, description="是否启用 VLM 旁路读图桥接")
    provider: str = Field(default="", max_length=MAX_PROVIDER_NAME_CHARS)
    model_name: str = Field(default="", max_length=MAX_MODEL_NAME_CHARS)
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default="", max_length=MAX_MODEL_API_KEY_CHARS)
    api_protocol: Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="auto",
    )


class LLMConfigPayload(BaseModel):
    provider: str = Field(..., max_length=MAX_PROVIDER_NAME_CHARS, description="模型提供商：deepseek, qwen, ollama, openai, custom")
    model_name: str = Field(..., max_length=MAX_MODEL_NAME_CHARS, description="模型名称")
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS, description="Base URL")
    api_key: Optional[str] = Field(default="", max_length=MAX_MODEL_API_KEY_CHARS, description="API Key")
    temperature: float = Field(default=0.2, ge=0, le=2, description="温度")
    reasoning_effort: Optional[Literal["default", "off", "low", "medium", "high"]] = Field(
        default=None,
        description="思考强度：default / off / low / medium / high",
    )
    api_protocol: Optional[Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"]] = Field(
        default=None,
        description="模型接口协议：auto / openai-completions / openai-responses / anthropic-messages / google-generative-ai",
    )
    max_steps: Optional[int] = Field(
        default=DEFAULT_STREAM_MAX_STEPS,
        ge=MIN_STREAM_MAX_STEPS,
        le=MAX_STREAM_MAX_STEPS,
        description="最大执行步数（推荐 20~50 轮）",
    )
    context_budget: Optional[int] = Field(
        default=DEFAULT_WORKING_MEMORY_CHAR_BUDGET,
        ge=MIN_WORKING_MEMORY_CHAR_BUDGET,
        le=MAX_WORKING_MEMORY_CHAR_BUDGET,
        description="即时工作记忆总字符预算",
    )
    max_context_turns: Optional[int] = Field(
        default=DEFAULT_WORKING_MEMORY_TURNS,
        ge=MIN_WORKING_MEMORY_TURNS,
        le=MAX_WORKING_MEMORY_TURNS,
        description="即时工作记忆保留最大轮数",
    )
    summary_model_name: Optional[str] = Field(default=None, max_length=MAX_MODEL_NAME_CHARS, description="可选：后台语义压缩模型")
    fallback_models: Optional[list[str]] = Field(
        default=None,
        max_length=5,
        description="可选：备选降级模型列表（最多 5 个）",
    )
    topic_idle_timeout_minutes: Optional[int] = Field(
        default=None, ge=0, le=MAX_TOPIC_IDLE_TIMEOUT_MINUTES, description="话题静默自动切段超时（分钟）"
    )
    activate: bool = Field(
        default=True,
        description="是否设为全局默认厂商；False 时仅保存该厂商档案而不切换当前默认",
    )
    embedding: Optional[EmbeddingConfigPayload] = Field(
        default=None,
        description="可选：知识库向量化（Embedding）模型配置",
    )
    rerank: Optional[RerankConfigPayload] = Field(
        default=None,
        description="可选：知识库重排（Rerank）模型配置",
    )
    vision: Optional[VisionConfigPayload] = Field(
        default=None,
        description="可选：视觉旁路读图（VLM）模型配置",
    )


class TestLLMConfigPayload(BaseModel):
    provider: Optional[str] = Field(default=None, max_length=MAX_PROVIDER_NAME_CHARS, description="待测试的模型提供商")
    model_name: Optional[str] = Field(default=None, max_length=MAX_MODEL_NAME_CHARS, description="待测试的模型名称")
    base_url: Optional[str] = Field(default=None, max_length=MAX_MODEL_URL_CHARS, description="待测试的 Base URL")
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS, description="待测试的 API Key")
    api_protocol: Optional[Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"]] = Field(
        default=None,
        description="待测试的模型接口协议",
    )


class TestRagModelPayload(BaseModel):
    kind: Literal["embedding", "rerank", "vision"]
    provider: str = Field(default="", max_length=MAX_PROVIDER_NAME_CHARS)
    model_name: str = Field(..., min_length=1, max_length=MAX_MODEL_NAME_CHARS)
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    api_protocol: Optional[Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"]] = Field(
        default=None,
    )


class FetchModelsPayload(BaseModel):
    provider: Optional[str] = Field(default=None, max_length=MAX_PROVIDER_NAME_CHARS, description="模型提供商")
    base_url: Optional[str] = Field(default=None, max_length=MAX_MODEL_URL_CHARS, description="Base URL")
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS, description="API Key")
    api_protocol: Optional[Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"]] = Field(
        default=None,
        description="可选：接口协议提示",
    )
    rag_kind: Optional[Literal["embedding", "rerank", "vision"]] = Field(
        default=None,
        description="可选：用于知识库 Embedding / Rerank / VLM 视觉模型排序与预设回退",
    )


class ModelChannelPayload(BaseModel):
    id: Optional[str] = Field(default=None, max_length=64, description="可选：内置厂商 ID 或自定义渠道 ID")
    name: str = Field(..., min_length=1, max_length=128)
    provider_type: str = Field(default="custom", max_length=MAX_PROVIDER_NAME_CHARS)
    base_url: str = Field(default="", max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    clear_api_key: bool = Field(default=False)
    api_protocol: Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="auto",
    )


class ChannelDiscoverPayload(BaseModel):
    provider_type: str = Field(default="custom", max_length=MAX_PROVIDER_NAME_CHARS)
    base_url: str = Field(..., min_length=1, max_length=MAX_MODEL_URL_CHARS)
    api_key: Optional[str] = Field(default=None, max_length=MAX_MODEL_API_KEY_CHARS)
    api_protocol: Literal["auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="auto",
    )


class ChannelTestPayload(BaseModel):
    model_name: Optional[str] = Field(default=None, max_length=MAX_MODEL_NAME_CHARS)


class RegisteredModelPayload(BaseModel):
    channel_id: str = Field(..., min_length=1, max_length=64)
    model_name: str = Field(..., min_length=1, max_length=MAX_MODEL_NAME_CHARS)
    display_name: str = Field(default="", max_length=128)
    kind: Literal["chat", "embedding", "rerank", "vision"] = Field(default="chat")
    enabled: bool = Field(default=True)
    context_window: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    supports_vision: bool = Field(default=False)
    supports_reasoning: bool = Field(default=False)
    api_protocol: Literal["", "auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="",
    )
    description: str = Field(default="", max_length=512)
    set_as_default_chat: Optional[bool] = Field(default=None)


class BatchRegisterModelItem(BaseModel):
    model_name: str = Field(..., min_length=1, max_length=MAX_MODEL_NAME_CHARS)
    display_name: str = Field(default="", max_length=128)
    kind: Literal["chat", "embedding", "rerank", "vision"] = Field(default="chat")
    context_window: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    supports_vision: bool = Field(default=False)
    supports_reasoning: bool = Field(default=False)
    api_protocol: Literal["", "auto", "openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai"] = Field(
        default="",
    )


class BatchRegisterModelsPayload(BaseModel):
    channel_id: str = Field(..., min_length=1, max_length=64)
    items: List[BatchRegisterModelItem] = Field(..., min_length=1, max_length=200)
    set_as_default_chat: Optional[bool] = Field(default=None)


class ModelDefaultsPayload(BaseModel):
    chat_model_id: Optional[str] = Field(default=None, max_length=96)
    summary_model_id: Optional[str] = Field(default=None, max_length=96)
    fallback_model_ids: Optional[List[str]] = Field(default=None, max_length=5)
    embedding_model_id: Optional[str] = Field(default=None, max_length=96)
    embedding_enabled: Optional[bool] = None
    rerank_model_id: Optional[str] = Field(default=None, max_length=96)
    rerank_enabled: Optional[bool] = None
    rerank_top_n: Optional[int] = Field(default=None, ge=1, le=20)
    vision_model_id: Optional[str] = Field(default=None, max_length=96)
    vision_enabled: Optional[bool] = None
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    reasoning_effort: Optional[Literal["default", "off", "low", "medium", "high"]] = None
    max_steps: Optional[int] = Field(
        default=None, ge=MIN_STREAM_MAX_STEPS, le=MAX_STREAM_MAX_STEPS
    )
    context_budget: Optional[int] = Field(
        default=None, ge=MIN_WORKING_MEMORY_CHAR_BUDGET, le=MAX_WORKING_MEMORY_CHAR_BUDGET
    )
    max_context_turns: Optional[int] = Field(
        default=None, ge=MIN_WORKING_MEMORY_TURNS, le=MAX_WORKING_MEMORY_TURNS
    )
    topic_idle_timeout_minutes: Optional[int] = Field(
        default=None, ge=0, le=MAX_TOPIC_IDLE_TIMEOUT_MINUTES
    )


_VALID_SERVICE_SCOPE_RE = re.compile(r"^(?:auto|none|all|[a-z][a-z0-9_-]{0,31})$")


def _validate_service_scope(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if not normalized:
        return None
    if not _VALID_SERVICE_SCOPE_RE.fullmatch(normalized):
        raise ValueError("service_scope 必须是 'auto'、'none'、'all' 或合法云服务标识")
    return normalized


class ExperienceMemoryItemPayload(BaseModel):
    key: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=4000)


class ExperienceGuidelineItemPayload(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=2000)
    reason: str = Field(default="", max_length=500)


class ExperienceKnowledgeDocPayload(BaseModel):
    filename: str = Field(..., min_length=1, max_length=160)
    content: str = Field(..., min_length=1, max_length=200000)
    tags: list[str] = Field(default_factory=lambda: ["经验复盘"])


class ExperienceDistillPayload(BaseModel):
    user_prompt: str = Field(default="", max_length=20000)
    assistant_content: str = Field(default="", max_length=50000)
    code_blocks: list[dict[str, Any]] = Field(default_factory=list, max_length=30)


class ExperienceCommitPayload(BaseModel):
    memories: list[ExperienceMemoryItemPayload] = Field(default_factory=list, max_length=10)
    guidelines: list[ExperienceGuidelineItemPayload] = Field(default_factory=list, max_length=10)
    knowledge_doc: Optional[ExperienceKnowledgeDocPayload] = None


class CreateBotPayload(BaseModel):
    name: str = Field(..., max_length=MAX_BOT_NAME_CHARS, description="智能体名称")
    goal: Optional[str] = Field(default="", max_length=MAX_BOT_GOAL_CHARS, description="职责与业务目标（希望智能体做什么）")
    service_scope: Optional[str] = Field(default=None, max_length=32, description="能力范围：auto / none(轻量对话) / all(全量云接口) 或指定云服务")
    id: Optional[str] = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
        description="唯一标识 (可选，留空由 AI 自动生成)",
    )
    avatar: Optional[str] = Field(default=None, max_length=32, description="头像 Emoji (可选，留空由 AI 自动匹配)")
    description: Optional[str] = Field(default=None, max_length=MAX_BOT_DESCRIPTION_CHARS, description="功能描述 (可选，留空由 AI 自动生成)")
    base_prompt: Optional[str] = Field(default=None, max_length=MAX_BOT_PROMPT_CHARS, description="基础人设提示词 (可选，留空由 AI 自动生成)")
    suggested_prompts: Optional[List[str]] = Field(default=None, max_length=8, description="个性化推荐快捷指令")
    model_override: Optional[Dict[str, Any]] = Field(default=None, description="专属模型配置")
    max_steps: Optional[int] = Field(default=None, ge=MIN_STREAM_MAX_STEPS, le=MAX_STREAM_MAX_STEPS)
    context_budget: Optional[int] = Field(default=None, ge=MIN_WORKING_MEMORY_CHAR_BUDGET, le=MAX_WORKING_MEMORY_CHAR_BUDGET)
    max_context_turns: Optional[int] = Field(default=None, ge=MIN_WORKING_MEMORY_TURNS, le=MAX_WORKING_MEMORY_TURNS)
    capabilities: Optional[BotCapabilities] = Field(default=None, description="单智能体能力开关覆写")

    @field_validator("suggested_prompts")
    @classmethod
    def bound_suggested_prompts(
        cls,
        value: Optional[List[str]],
    ) -> Optional[List[str]]:
        if value is None:
            return None
        if any(len(str(item)) > MAX_BOT_PROMPT_ITEM_CHARS for item in value):
            raise ValueError(
                f"每条推荐指令不能超过 {MAX_BOT_PROMPT_ITEM_CHARS} 个字符"
            )
        return value

    @field_validator("service_scope")
    @classmethod
    def check_service_scope(cls, value: Optional[str]) -> Optional[str]:
        return _validate_service_scope(value)

    @field_validator("model_override")
    @classmethod
    def bound_model_override(
        cls,
        value: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        return _validate_model_override(value)


class TransferBotOwnershipPayload(BaseModel):
    owner_id: str = Field(..., min_length=1, max_length=256, description="目标用户 subject；关闭认证的本地开发使用 local")

    @field_validator("owner_id")
    @classmethod
    def validate_owner(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("目标用户 subject 不能为空或包含控制字符")
        return value


class GeneratePreviewPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=MAX_BOT_NAME_CHARS, description="智能体名称")
    goal: Optional[str] = Field(default="", max_length=MAX_BOT_GOAL_CHARS, description="职责与业务目标")
    service_scope: Optional[str] = Field(default=None, max_length=32, description="能力范围：auto / none / all")

    @field_validator("service_scope")
    @classmethod
    def check_service_scope(cls, value: Optional[str]) -> Optional[str]:
        return _validate_service_scope(value)


class UpdateBotPayload(BaseModel):
    name: Optional[str] = Field(default=None, max_length=MAX_BOT_NAME_CHARS)
    avatar: Optional[str] = Field(default=None, max_length=32)
    description: Optional[str] = Field(default=None, max_length=MAX_BOT_DESCRIPTION_CHARS)
    base_prompt: Optional[str] = Field(default=None, max_length=MAX_BOT_PROMPT_CHARS)
    service_scope: Optional[str] = Field(default=None, max_length=32)
    suggested_prompts: Optional[List[str]] = Field(default=None, max_length=8)
    model_override: Optional[Dict[str, Any]] = None
    clear_model_override: Optional[bool] = False
    max_steps: Optional[int] = Field(default=None, ge=MIN_STREAM_MAX_STEPS, le=MAX_STREAM_MAX_STEPS)
    context_budget: Optional[int] = Field(default=None, ge=MIN_WORKING_MEMORY_CHAR_BUDGET, le=MAX_WORKING_MEMORY_CHAR_BUDGET)
    max_context_turns: Optional[int] = Field(default=None, ge=MIN_WORKING_MEMORY_TURNS, le=MAX_WORKING_MEMORY_TURNS)
    capabilities: Optional[BotCapabilities] = None

    @field_validator("suggested_prompts")
    @classmethod
    def bound_suggested_prompts(
        cls,
        value: Optional[List[str]],
    ) -> Optional[List[str]]:
        if value is None:
            return None
        if any(len(str(item)) > MAX_BOT_PROMPT_ITEM_CHARS for item in value):
            raise ValueError(
                f"每条推荐指令不能超过 {MAX_BOT_PROMPT_ITEM_CHARS} 个字符"
            )
        return value

    @field_validator("service_scope")
    @classmethod
    def check_service_scope(cls, value: Optional[str]) -> Optional[str]:
        return _validate_service_scope(value)

    @field_validator("model_override")
    @classmethod
    def bound_model_override(
        cls,
        value: Optional[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        return _validate_model_override(value)


class AttachmentItem(BaseModel):
    id: str = Field(..., max_length=256, description="附件唯一标识")
    name: str = Field(..., max_length=512, description="原始文件名")
    size: int = Field(default=0, description="文件大小（字节）")
    type: str = Field(default="file", max_length=64, description="文件格式类型，如 docx, xlsx, csv, txt, pdf, png 等")
    category: Optional[str] = Field(default="file", max_length=64, description="分类：document, table, text, image, code 等")
    path: str = Field(..., max_length=4096, description="服务器本地文件绝对路径")
    url: Optional[str] = Field(default=None, max_length=4096, description="在线访问/下载地址")
    # The server resolves attachments from its uploads directory; accepting a
    # multi-megabyte client supplied data URL only duplicates request/SSE state.
    data_url: Optional[str] = Field(
        default=None,
        max_length=MAX_ATTACHMENT_DATA_URL_LENGTH,
        description="用于图片快速缩略图的 Base64 Data URL（最多 5 MiB）",
    )
    size_formatted: Optional[str] = Field(default=None, max_length=128, description="人性化大小表示")
    summary: Optional[str] = Field(default=None, max_length=65_536, description="结构化摘要")
    preview: Optional[str] = Field(default=None, max_length=65_536, description="预览文本")
    meta: Optional[Dict[str, Any]] = Field(default=None, description="结构元数据")

    @field_validator("meta")
    @classmethod
    def bound_meta_size(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if value is None:
            return None
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        if len(encoded) > MAX_ATTACHMENT_META_BYTES:
            raise ValueError("附件元数据超过 128 KiB 限制")
        return value


class QuestionAnswerItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: str = Field(..., max_length=16)
    selected: List[str] = Field(default_factory=list, max_length=4)
    other: Optional[str] = Field(default=None, max_length=MAX_OTHER_CHARS)


class QuestionFollowupPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: str = Field(..., min_length=1, max_length=200)
    question_id: str = Field(..., min_length=1, max_length=200)
    answers: List[QuestionAnswerItem] = Field(..., min_length=1, max_length=MAX_QUESTIONS)


class ChatPayload(BaseModel):
    message: str = Field(default="", max_length=1_048_576, description="用户输入的指令或问题")
    client_msg_id: Optional[str] = Field(default=None, description="前端指定的消息ID")
    attachments: Optional[List[AttachmentItem]] = Field(default=None, max_length=20, description="随消息发送的附件列表")
    command: Optional[CommandInvocation] = None
    question_followup: Optional[QuestionFollowupPayload] = None
    read_only_mode: bool = False
    browser_backend: Literal["auto", "sandbox", "local"] = "auto"
    pinned_mcp_ids: List[str] = Field(default_factory=list, max_length=8, description="本轮 @ 钉选的 MCP 连接 ID")
    pinned_skill_ids: List[str] = Field(default_factory=list, max_length=8, description="本轮 @ 钉选的技能包 ID")
    selected_shared_kb_ids: Optional[List[str]] = Field(
        default=None,
        max_length=32,
        description="本会话动态选定的共享知识库 ID 列表；为 None 时沿用助手默认挂载",
    )
    include_private_kb: bool = Field(
        default=True,
        description="本会话是否包含当前智能体的私有知识库",
    )
    session_model_id: Optional[str] = Field(
        default=None,
        max_length=96,
        description="本会话临时切换的已注册模型 ID（不改写智能体持久化配置）",
    )
    session_reasoning_effort: Optional[Literal["default", "off", "low", "medium", "high"]] = Field(
        default=None,
        description="本会话临时切换的思考强度（不改写智能体持久化配置）",
    )

    @field_validator("pinned_mcp_ids", "pinned_skill_ids")
    @classmethod
    def validate_pinned_ids(cls, value: List[str]) -> List[str]:
        cleaned: List[str] = []
        seen: set[str] = set()
        for item in value or []:
            text = str(item or "").strip()
            if not text or len(text) > 128 or any(ord(ch) < 32 for ch in text):
                continue
            if text not in seen:
                seen.add(text)
                cleaned.append(text)
        return cleaned

    @field_validator("selected_shared_kb_ids")
    @classmethod
    def validate_selected_shared_kb_ids(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        cleaned: List[str] = []
        seen: set[str] = set()
        for item in value:
            text = str(item or "").strip()
            if not text or len(text) > 128 or any(ord(ch) < 32 for ch in text):
                continue
            if text not in seen:
                seen.add(text)
                cleaned.append(text)
        return cleaned


class TruncateHistoryPayload(BaseModel):
    message_id: str = Field(..., description="截断至此消息 ID（保留该消息及之前内容，丢弃后续内容）")


class RewindHistoryPayload(BaseModel):
    message_id: Optional[str] = Field(default=None, max_length=128, description="回退到此消息之前（移除该消息及后续全部轮次）")
    turns: int = Field(default=1, ge=1, le=50, description="未指定 message_id 时，默认撤回最近 N 轮用户问答")
    restore_workspace: bool = Field(default=False, description="是否尝试同步恢复该轮之前的影子 Git 工作区快照")
    strict_workspace: bool = Field(
        default=True,
        description="当 restore_workspace=True 时，若缺少可用快照或恢复失败则拒绝整个回退请求（避免对话已删而文件未回滚）",
    )


class DeleteTurnPayload(BaseModel):
    message_id: str = Field(..., min_length=1, max_length=128, description="要删除的该轮对话中的任意消息 ID")


class SecureFormSubmitPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["submit", "cancel"] = Field(default="submit", description="submit=加密保存并继续，cancel=取消")
    values: dict[str, str] = Field(default_factory=dict, description="用户直填的敏感凭据键值（直入加密库，不经过大模型）")


class MemoryPayload(BaseModel):
    key: str = Field(..., max_length=MAX_MEMORY_KEY_CHARS, description="记忆标识")
    content: str = Field(..., max_length=MAX_MEMORY_CONTENT_CHARS, description="记忆事实详情")


class GuidelineCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instruction: str = Field(..., max_length=MAX_GUIDELINE_INSTRUCTION_CHARS, description="指令规则内容")
    reason: Optional[str] = Field(default="", max_length=MAX_GUIDELINE_REASON_CHARS, description="强化原因")


class GuidelineReplacePayload(GuidelineCreatePayload):
    expected_instruction: Optional[str] = Field(
        default=None,
        max_length=MAX_GUIDELINE_INSTRUCTION_CHARS,
        description="替换时读取到的旧准则内容，用于并发保护",
    )


class SaveScriptSkillPayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, description="技能名称")
    description: str = Field(..., max_length=MAX_BOT_DESCRIPTION_CHARS, description="功能描述")
    python_code: str = Field(..., max_length=MAX_SKILL_CODE_BYTES, description="Python 代码")
    input_schema: Optional[Dict[str, Any]] = Field(default_factory=dict, description="入参模式说明")
    schema_format: str = Field(default="description-map", pattern="^(description-map|json-schema-2020-12)$")
    expected_revision: int = Field(default=0, ge=0)

    @field_validator("python_code")
    @classmethod
    def bound_python_code_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_SKILL_CODE_BYTES:
            raise ValueError("技能代码超过 64 KiB 限制")
        return value


class RunScriptSkillPayload(BaseModel):
    kwargs: Optional[Dict[str, Any]] = Field(default_factory=dict, description="执行入参")
    expected_revision: int | None = Field(default=None, ge=1)
    confirm_high_risk: bool = Field(default=False, description="明确确认执行高危技能")
    approved_high_risk_paths: List[str] = Field(
        default_factory=list,
        description="本次允许执行的高危 API 路径白名单；每次调用按路径逐项匹配",
    )


class ToggleKnowledgePayload(BaseModel):
    enabled: Optional[bool] = None


class SearchKnowledgePayload(BaseModel):
    query: str = Field(..., max_length=MAX_KNOWLEDGE_QUERY_CHARS, description="检索问题或关键词")
    top_k: Optional[int] = Field(default=4, ge=1, le=50, description="返回最多匹配条数")
    min_score: Optional[float] = Field(default=0.05, ge=0, le=1_000_000, description="最低相关度分数阈值")


class KnowledgeRetrievalSettingsPayload(BaseModel):
    auto_recall_enabled: Optional[bool] = None
    top_k: Optional[int] = Field(default=None, ge=1, le=20)
    min_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    auto_recall_top_k: Optional[int] = Field(default=None, ge=1, le=10)
    auto_recall_min_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class ApprovalDecisionPayload(BaseModel):
    decision: Literal["approve", "always", "reject"] = Field(..., description="决策：'approve'、'always' 或 'reject'")
    modified_args: Optional[Dict[str, Any]] = Field(default=None, description="可选：审批通过时修改后的工具参数对象")
    feedback: str = Field(default="", max_length=2000, description="可选：拒绝或批准时的用户补充反馈")
    cancel_run: bool = Field(default=False, description="可选：拒绝时是否直接取消整个任务")


class CreateSnapshotPayload(BaseModel):
    label: str = Field(default="", max_length=160)


class ForkBranchPayload(BaseModel):
    from_message_id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(default="", max_length=80)
    capture_workspace: bool = True
    include_target: bool = Field(
        default=True,
        description="是否保留目标消息本身（False 表示从该消息之前分叉，适用于改写重发）",
    )


class SwitchBranchPayload(BaseModel):
    restore_workspace: bool = False


class QuestionResponsePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(..., min_length=1, max_length=200)
    action: str = Field(..., description="answer 提交选项；skip 跳过；reply 用一段文字直接回复")
    answers: List[QuestionAnswerItem] = Field(default_factory=list, max_length=MAX_QUESTIONS)
    text: Optional[str] = Field(default=None, max_length=MAX_REPLY_CHARS)



# -------------------------------------------------------------
# LLM 全局模型配置与预设
# -------------------------------------------------------------
class CapabilityPolicyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(..., ge=0)
    catalog_version: str = Field(..., min_length=1, max_length=64)
    disabled_ids: list[str] = Field(..., max_length=128)
    enabled_ids: list[str] | None = Field(default=None, max_length=128)
    web_fetch: WebFetchPolicy | None = None
    extension_network: WebsiteRules | None = None
    browser: BrowserPolicy | None = None


class DeploymentNetworkPayload(PrivateOrigins):
    expected_version: int = Field(..., ge=0)


class SandboxRuntimeSettingsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code_timeout_seconds: float = Field(..., ge=5.0, le=180.0)
    skill_timeout_seconds: float = Field(..., ge=5.0, le=180.0)
    timezone: str = Field(default="", max_length=64)
    browser_display_mode: str = Field(default="auto", max_length=16)
    browser_warm_pool_size: int = Field(default=-1, ge=-1, le=4)
    browser_idle_ttl_seconds: int = Field(default=-1, ge=-1, le=1800)
    coding_egress_domains: Optional[List[str]] = Field(default=None, max_length=64)
    coding_egress_max_mb: Optional[int] = Field(default=None, ge=16, le=4096)


class HighRiskKeywordsPayload(BaseModel):
    keywords: List[str] = Field(..., description="高危接口拦截关键词列表")


class RollbackSkillPayload(BaseModel):
    revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)


class BatchDeleteKnowledgePayload(BaseModel):
    doc_ids: List[str] = Field(..., min_length=1, max_length=100)


class BatchReparseDocsPayload(BaseModel):
    doc_ids: Optional[List[str]] = Field(default=None, max_length=500)


class ChunkerPreviewPayload(BaseModel):
    content: str = Field(..., min_length=1, max_length=200_000)
    filename: str = Field(default="preview.md", max_length=160)
    chunk_size: int = Field(default=650, ge=200, le=2000)
    chunk_overlap_lines: int = Field(default=2, ge=0, le=6)
    kb_type: Literal["document", "faq"] = "document"


class BatchDeleteFilesPayload(BaseModel):
    filenames: List[str] = Field(..., min_length=1, max_length=100)


class BatchDeleteGuidelinesPayload(BaseModel):
    guideline_ids: List[str] = Field(..., min_length=1, max_length=100)


class BatchDeleteMemoriesPayload(BaseModel):
    keys: List[str] = Field(..., min_length=1, max_length=100)


class ScanScriptSkillDraftPayload(BaseModel):
    python_code: str = Field(..., min_length=1, max_length=MAX_SKILL_CODE_BYTES, description="待扫描的 Python 脚本源码")

    @field_validator("python_code")
    @classmethod
    def bound_scan_python_code_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_SKILL_CODE_BYTES:
            raise ValueError("技能代码超过 64 KiB 限制")
        return value


class DistillCodeBlockItem(BaseModel):
    step: Optional[int] = None
    code: str = Field(default="", max_length=32_768)
    status: Optional[str] = Field(default=None, max_length=32)


class DistillScriptSkillPayload(BaseModel):
    user_prompt: str = Field(default="", max_length=8_000)
    assistant_content: str = Field(default="", max_length=16_000)
    code_blocks: List[DistillCodeBlockItem] = Field(default_factory=list, max_length=30)


class WebSearchConfigPayload(BaseModel):
    provider: str = Field(default="tavily", max_length=32)
    base_url: str = Field(default="", max_length=1024)
    api_key: Optional[str] = Field(default=None, max_length=1024)
    clear_api_key: bool = False
    max_results: int = Field(default=5, ge=1, le=10)
    timeout_seconds: int = Field(default=12, ge=3, le=30)


class WebSearchTestPayload(BaseModel):
    query: str = Field(default="Nova Studio", max_length=200)
    provider: Optional[str] = Field(default=None, max_length=32)
    base_url: Optional[str] = Field(default=None, max_length=1024)
    api_key: Optional[str] = Field(default=None, max_length=1024)
    max_results: Optional[int] = Field(default=None, ge=1, le=10)
    timeout_seconds: Optional[int] = Field(default=None, ge=3, le=30)


class TracingConfigPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    otlp_enabled: bool = False
    otlp_endpoint: str = Field(default="", max_length=1024)
    otlp_service_name: str = Field(default="nova-studio", max_length=128)
    otlp_headers: Optional[str] = Field(default=None, max_length=2048)
    clear_otlp_headers: bool = False
    langfuse_enabled: bool = False
    langfuse_host: str = Field(default="", max_length=1024)
    langfuse_public_key: str = Field(default="", max_length=512)
    langfuse_secret_key: Optional[str] = Field(default=None, max_length=512)
    clear_langfuse_secret: bool = False


class TracingTestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: Literal["all", "otlp", "langfuse"] = "all"
    otlp_enabled: bool = False
    otlp_endpoint: str = Field(default="", max_length=1024)
    otlp_service_name: str = Field(default="nova-studio", max_length=128)
    otlp_headers: Optional[str] = Field(default=None, max_length=2048)
    clear_otlp_headers: bool = False
    langfuse_enabled: bool = False
    langfuse_host: str = Field(default="", max_length=1024)
    langfuse_public_key: str = Field(default="", max_length=512)
    langfuse_secret_key: Optional[str] = Field(default=None, max_length=512)
    clear_langfuse_secret: bool = False


class WorkspaceFileWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(..., min_length=1, max_length=512)
    content: str = Field(default="", max_length=10_000_000)
    area: Optional[Literal["notes", "drafts", "scripts", "outputs"]] = Field(default="notes")
