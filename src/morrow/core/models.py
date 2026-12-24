"""Domain models used by all application layers.

This module deliberately has no dependency on CLI, rendering, YAML, SDK, or OS
integration code.  The models are the boundary at which untrusted provider and
state data becomes typed application data.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from morrow.core.state_schema import (
    WORKSPACE_INDEX_SCHEMA_VERSION,
    WORKSPACE_PROFILE_SCHEMA_VERSION,
)

CURRENT_SCHEMA_VERSION = 1
WORKSPACE_DOCUMENT_SCHEMA_VERSION = WORKSPACE_PROFILE_SCHEMA_VERSION

# Vendor-visible reasoning fragment bound (master plan P3.1): adapters clip
# before emitting; the model contract rejects oversize fragments outright.
REASONING_DELTA_MAX_CHARS = 2048
PROVIDER_EXTRA_MAX_JSON_BYTES = 65_536

TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COST_SOURCE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SECRET_NEEDLES = ("api_key", "authorization", "password", "credential")
SECRET_TOKEN_PATTERN = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}", re.IGNORECASE)


def utc_now() -> datetime:
    return datetime.now(UTC)


class MorrowModel(BaseModel):
    model_config = ConfigDict(extra="ignore", validate_assignment=True)


class ProtocolModel(BaseModel):
    """Wire protocol objects: immutable, extras rejected, ordered tuples."""

    model_config = ConfigDict(extra="forbid", frozen=True)


InputModality = Literal["text", "image", "audio", "document"]


def _require_non_empty(value: str) -> str:
    if not value.strip():
        raise ValueError("value must not be empty")
    return value


def _require_tool_name(value: str) -> str:
    if not TOOL_NAME_PATTERN.match(value):
        raise ValueError("tool name must match [A-Za-z0-9_-]{1,64}")
    return value


class SystemMessage(ProtocolModel):
    role: Literal["system"] = "system"
    content: str

    @field_validator("content")
    @classmethod
    def non_empty_content(cls, value: str) -> str:
        return _require_non_empty(value)


class AttachmentRef(ProtocolModel):
    version: Literal[1] = 1
    attachment_id: str = Field(pattern=r"^att_[A-Za-z0-9_-]+$", max_length=128)
    content_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    representation_id: str = Field(pattern=r"^art_[A-Za-z0-9_-]+$", max_length=128)
    representation_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProviderInputPart(ProtocolModel):
    type: Literal["text", "image"]
    text: str = ""
    media_type: Literal["image/png", "image/jpeg", "image/webp"] = "image/png"
    data: str = Field(default="", repr=False)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def image_dimensions_together(self) -> ProviderInputPart:
        if (self.width is None) != (self.height is None):
            raise ValueError("Image width and height must be provided together")
        return self


class UserMessage(ProtocolModel):
    role: Literal["user"] = "user"
    content: str
    attachments: tuple[AttachmentRef, ...] = Field(default=(), max_length=8)
    input_parts: tuple[ProviderInputPart, ...] = Field(default=(), exclude=True, repr=False)

    @model_validator(mode="after")
    def non_empty_input(self):
        if not self.content.strip() and not self.attachments:
            raise ValueError("Message requires text or attachments")
        if len({a.attachment_id for a in self.attachments}) != len(self.attachments):
            raise ValueError("Duplicate attachment reference")
        return self


@dataclass(frozen=True, repr=False, slots=True)
class ToolReplayMetadata:
    """Opaque in-process data associated with one Provider tool call."""

    identity: str
    payload_json: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.identity, str)
            or not 0 < len(self.identity) <= 512
            or not isinstance(self.payload_json, str)
        ):
            raise ValueError("Invalid Provider tool replay metadata")
        try:
            valid_payload = len(
                self.payload_json.encode("utf-8")
            ) <= PROVIDER_EXTRA_MAX_JSON_BYTES and isinstance(json.loads(self.payload_json), dict)
        except (ValueError, RecursionError):
            valid_payload = False
        if not valid_payload:
            raise ValueError("Invalid Provider tool replay metadata")


class FunctionToolCall(ProtocolModel):
    id: str
    name: str
    arguments: str
    _replay_metadata: ToolReplayMetadata | None = PrivateAttr(default=None)
    _replay_redacted: bool = PrivateAttr(default=False)

    @property
    def replay_metadata(self) -> ToolReplayMetadata | None:
        return self._replay_metadata

    def with_replay_metadata(self, metadata: ToolReplayMetadata) -> FunctionToolCall:
        copy = self.model_copy()
        copy._replay_metadata = metadata
        return copy

    @property
    def replay_redacted(self) -> bool:
        return self._replay_redacted

    def with_redacted_replay(self) -> FunctionToolCall:
        copy = self.model_copy()
        copy._replay_metadata = None
        copy._replay_redacted = True
        return copy

    @field_validator("id")
    @classmethod
    def non_empty_id(cls, value: str) -> str:
        return _require_non_empty(value)

    @field_validator("name")
    @classmethod
    def valid_tool_name(cls, value: str) -> str:
        return _require_tool_name(value)


class AssistantMessage(ProtocolModel):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: tuple[FunctionToolCall, ...] = ()

    @field_validator("content")
    @classmethod
    def non_empty_content(cls, value: str | None) -> str | None:
        if value is not None:
            return _require_non_empty(value)
        return value

    @model_validator(mode="after")
    def content_or_calls_required(self) -> AssistantMessage:
        if self.content is None and not self.tool_calls:
            raise ValueError("assistant message requires content or at least one tool call")
        return self

    @model_validator(mode="after")
    def unique_call_ids(self) -> AssistantMessage:
        ids = [call.id for call in self.tool_calls]
        if len(ids) != len(set(ids)):
            raise ValueError("tool call ids must be unique within one assistant message")
        return self


class ToolVisualRef(ProtocolModel):
    """Immutable observation provenance; image bytes only exist in request hydration."""

    version: Literal[1] = 1
    artifact_id: str = Field(pattern=r"^art_[A-Za-z0-9_-]+$", max_length=128)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    mime: Literal["image/png", "image/jpeg", "image/webp"]
    byte_size: int = Field(strict=True, ge=1, le=8 * 1024 * 1024)
    width: int = Field(strict=True, ge=1, le=1920)
    height: int = Field(strict=True, ge=1, le=1920)
    tool_execution_id: str = Field(pattern=r"^tex_[A-Za-z0-9_-]+$", max_length=128)
    workspace_id: str = Field(pattern=r"^ws_[A-Za-z0-9_-]+$", max_length=128)
    session_id: str = Field(pattern=r"^ses_[A-Za-z0-9_-]+$", max_length=128)
    task_run_id: str = Field(pattern=r"^task_[A-Za-z0-9_-]+$", max_length=128)
    agent_run_id: str = Field(pattern=r"^arun_[A-Za-z0-9_-]+$", max_length=128)
    observation_id: str = Field(pattern=r"^cobs_[A-Za-z0-9_-]+$", max_length=128)


class ToolMessage(ProtocolModel):
    role: Literal["tool"] = "tool"
    tool_call_id: str
    content: str
    visual_refs: tuple[ToolVisualRef, ...] = Field(default=(), max_length=1)
    input_parts: tuple[ProviderInputPart, ...] = Field(default=(), exclude=True, repr=False)

    @field_validator("tool_call_id")
    @classmethod
    def non_empty_call_id(cls, value: str) -> str:
        return _require_non_empty(value)

    @field_validator("content")
    @classmethod
    def non_empty_content(cls, value: str) -> str:
        return _require_non_empty(value)


Message = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolMessage,
    Field(discriminator="role"),
]


class ToolFunction(ProtocolModel):
    name: str
    description: str
    parameters: dict[str, Any]

    @field_validator("name")
    @classmethod
    def valid_tool_name(cls, value: str) -> str:
        return _require_tool_name(value)

    @field_validator("description")
    @classmethod
    def non_empty_description(cls, value: str) -> str:
        return _require_non_empty(value)


class ToolEffect(StrEnum):
    """Local side-effect classification; never serialized to a Provider."""

    NONE = "none"
    SESSION_WRITE = "session_write"
    PERSISTENT_WRITE = "persistent_write"


class ToolApprovalRequest(ProtocolModel):
    """Sanitized local context shown to an approval adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    call_id: str
    effect: ToolEffect
    preview: tuple[str, ...] = ()
    policy_verdict: Literal["require_approval"] = "require_approval"
    reason_codes: tuple[str, ...] = ()
    approval_id: str | None = None

    @field_validator("call_id")
    @classmethod
    def non_empty_call_id(cls, value: str) -> str:
        return _require_non_empty(value)


class ToolApprovalDecision(ProtocolModel):
    """Immutable approval result returned by an injected local adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    approved: bool


class ToolDefinition(ProtocolModel):
    type: Literal["function"] = "function"
    function: ToolFunction


class ProviderToolSupport(ProtocolModel):
    """Exact-Model tool protocol facts used to resolve a RunPolicy."""

    tool_protocol: Literal["none", "openai_function"]
    multiple_tool_calls: bool
    safe_request_chars: int | None = Field(default=None, gt=0)


class CostMetadata(ProtocolModel):
    """Sanitized, time-stamped pricing metadata for one capability snapshot."""

    source: str = Field(min_length=1, max_length=128)
    updated_at: datetime = Field(default_factory=utc_now)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    input_cost_per_million: float | None = Field(default=None, ge=0)
    output_cost_per_million: float | None = Field(default=None, ge=0)

    @field_validator("currency")
    @classmethod
    def currency_code(cls, value: str) -> str:
        if not value.isascii() or not value.isupper():
            raise ValueError("currency must be an uppercase ISO-like code")
        return value

    @field_validator("updated_at")
    @classmethod
    def timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("cost metadata updated_at must be timezone-aware")
        return value

    @field_validator("input_cost_per_million", "output_cost_per_million")
    @classmethod
    def finite_cost(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("cost metadata must be finite")
        return value


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


class ModelCapabilityOverrides(ProtocolModel):
    """Optional per-model restrictions persisted below one ProviderConfig."""

    reasoning_efforts: tuple[ReasoningEffort, ...] | None = Field(default=None, max_length=7)
    streaming_text: bool | None = None
    tool_protocol: Literal["none", "openai_function"] | None = None
    multiple_tool_calls: bool | None = None
    structured_output: bool | None = None
    safe_request_chars: int | None = Field(default=None, gt=0)
    safe_context_chars: int | None = Field(default=None, gt=0)
    context_window_tokens: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    input_types: tuple[InputModality, ...] | None = None
    cost_metadata: CostMetadata | None = None


class RunPolicy(ProtocolModel):
    """Immutable v2 per-AgentRun policy."""

    policy_schema_version: Literal[2] = 2
    tool_timeout_seconds: float = Field(default=300.0, gt=0)
    effective_request_chars: int = Field(default=1, gt=0)
    effective_result_limit: int = Field(default=1, gt=0)
    max_validation_errors: int = Field(default=1, gt=0)
    compaction_enabled: bool = False
    context_window_tokens: int | None = Field(default=None, gt=0)
    reserve_tokens: int = Field(default=16_384, gt=0)
    keep_recent_tokens: int = Field(default=20_000, gt=0)
    retry_enabled: bool = False
    max_retries: int = Field(default=0, ge=0)
    retry_base_delay_seconds: float = Field(default=2.0, gt=0)
    max_provider_retry_delay_seconds: float = Field(default=60.0, gt=0)
    truncation_max_bytes: int = Field(default=50 * 1024, gt=0)
    truncation_max_lines: int = Field(default=2_000, gt=0)
    grep_max_line_chars: int = Field(default=500, gt=0)
    host_stop_source: Literal["none", "provided"] = "none"
    provider_tool_support: ProviderToolSupport

    @model_validator(mode="after")
    def valid_accounting(self) -> RunPolicy:
        if (
            self.context_window_tokens is not None
            and self.reserve_tokens >= self.context_window_tokens
        ):
            raise ValueError("reserve_tokens must be below the context window")
        if self.max_provider_retry_delay_seconds < self.retry_base_delay_seconds:
            raise ValueError("provider retry cap must cover the base retry delay")
        return self


class ModelRef(MorrowModel):
    provider_id: str
    model_id: str

    def __str__(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


class ModelErrorCode(StrEnum):
    AUTH = "auth"
    NETWORK = "network"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    INVALID_RESPONSE = "invalid_response"
    TOOL_REPLAY_UNAVAILABLE = "tool_replay_unavailable"
    CONTEXT_OVERFLOW = "context_overflow"
    INTERNAL = "internal"


class ModelFailureOrigin(StrEnum):
    """Boundary that produced a safe model failure fact."""

    PROVIDER = "provider"
    ADAPTER = "adapter"
    RUNTIME = "runtime"


class ModelFailure(ProtocolModel):
    """One sanitized failure value shared by model events and exceptions."""

    code: ModelErrorCode
    origin: ModelFailureOrigin
    retryable: bool = False
    message: str
    retry_after_seconds: float | None = Field(default=None, ge=0, le=60)

    @field_validator("message")
    @classmethod
    def non_empty_message(cls, value: str) -> str:
        return _require_non_empty(value)


class UsageAvailability(StrEnum):
    """Whether a Provider reported a trustworthy usage or cost fact."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


UsageCount = Annotated[int, Field(strict=True, ge=0)]


class ModelBillingRoute(ProtocolModel):
    """Allowlisted billing facts from a direct API request and its response."""

    requested_model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    served_model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    service_tier: Literal["default", "flex", "priority", "scale", "auto"] | None = None
    text_only: bool

    @field_validator("requested_model", "served_model")
    @classmethod
    def safe_model_name(cls, value: str) -> str:
        if any(
            needle in value.casefold() for needle in SECRET_NEEDLES
        ) or SECRET_TOKEN_PATTERN.search(value):
            raise ValueError("billing model identity is unsafe")
        return value


class ModelUsageDetails(ProtocolModel):
    """One Provider snapshot. Inclusion is unknown unless the adapter can attest it."""

    source: Literal["openai_chat_completions", "openai_compatible"]
    snapshot: Literal["cumulative", "final"]
    cache_read_tokens: UsageCount | None = None
    cache_write_tokens: UsageCount | None = None
    reasoning_tokens: UsageCount | None = None
    input_audio_tokens: UsageCount | None = None
    output_audio_tokens: UsageCount | None = None
    cache_read_in_input: bool | None = None
    cache_write_in_input: bool | None = None
    reasoning_in_output: bool | None = None
    audio_in_input: bool | None = None
    audio_in_output: bool | None = None
    billing_route: ModelBillingRoute | None = None


class ModelUsage(ProtocolModel):
    """Normalized token usage; absent values are explicit, never fabricated zeros."""

    availability: UsageAvailability = UsageAvailability.UNAVAILABLE
    input_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    output_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    total_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None

    details: ModelUsageDetails | None = None

    @model_validator(mode="after")
    def validate_availability(self) -> ModelUsage:
        values = (self.input_tokens, self.output_tokens, self.total_tokens)
        if self.availability is UsageAvailability.UNAVAILABLE:
            if self.details is not None or any(value is not None for value in values):
                raise ValueError("unavailable usage must not contain token counts")
            return self
        if all(value is None for value in values):
            raise ValueError("available usage must contain at least one token count")
        if self.input_tokens is not None and self.output_tokens is not None:
            expected = self.input_tokens + self.output_tokens
            if self.total_tokens is not None and self.total_tokens != expected:
                raise ValueError("usage total_tokens must equal input_tokens + output_tokens")
        if self.total_tokens is not None and self.total_tokens < (
            (self.input_tokens or 0) + (self.output_tokens or 0)
        ):
            raise ValueError("usage total is below known token counts")
        if self.details is not None:
            details = self.details
            input_parts = (details.cache_read_tokens or 0) * (
                details.cache_read_in_input is True
            ) + (details.cache_write_tokens or 0) * (details.cache_write_in_input is True)
            if self.input_tokens is not None and input_parts > self.input_tokens:
                raise ValueError("included cache tokens exceed input")
            if (
                details.reasoning_in_output is True
                and details.reasoning_tokens is not None
                and self.output_tokens is not None
                and details.reasoning_tokens > self.output_tokens
            ):
                raise ValueError("included reasoning tokens exceed output")
        return self

    @classmethod
    def unavailable(cls) -> ModelUsage:
        return cls()


class ModelCost(ProtocolModel):
    """Normalized cost fact with an explicit source and availability marker."""

    availability: UsageAvailability = UsageAvailability.UNAVAILABLE
    amount_minor: Annotated[int, Field(strict=True, ge=0)] | None = None
    currency: Annotated[str, Field(strict=True, min_length=3, max_length=3)] | None = None
    source: Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None = None

    @field_validator("currency")
    @classmethod
    def valid_currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) != 3 or not value.isascii() or not value.isupper():
            raise ValueError("cost currency must be an uppercase three-letter code")
        return value

    @field_validator("source")
    @classmethod
    def valid_source(cls, value: str | None) -> str | None:
        if value is None:
            return None
        lowered = value.casefold()
        if (
            not _COST_SOURCE_PATTERN.fullmatch(value)
            or any(needle in lowered for needle in SECRET_NEEDLES)
            or SECRET_TOKEN_PATTERN.search(value) is not None
        ):
            raise ValueError("cost source must be a safe provider label")
        return value

    @model_validator(mode="after")
    def validate_availability(self) -> ModelCost:
        values = (self.amount_minor, self.currency, self.source)
        if self.availability is UsageAvailability.UNAVAILABLE:
            if any(value is not None for value in values):
                raise ValueError("unavailable cost must not contain cost values")
            return self
        if any(value is None for value in values):
            raise ValueError("available cost requires amount_minor, currency and source")
        return self

    @classmethod
    def unavailable(cls) -> ModelCost:
        return cls()


class ModelProviderError(RuntimeError):
    """Exception transport for model APIs that cannot return a `ModelEvent`."""

    def __init__(
        self,
        failure: ModelFailure,
        *,
        cause_phase: Literal[
            "completion_request", "completion_parse", "summary_request", "summary_parse"
        ]
        | None = None,
        http_status_class: Literal["1xx", "2xx", "3xx", "4xx", "5xx"] | None = None,
        usage: ModelUsage | None = None,
    ) -> None:
        super().__init__(failure.message)
        self.failure = failure
        self.cause_phase = cause_phase
        self.http_status_class = http_status_class
        self.usage = usage or ModelUsage.unavailable()

    @property
    def code(self) -> ModelErrorCode:
        return self.failure.code

    @property
    def retry_after_seconds(self) -> float | None:
        return self.failure.retry_after_seconds


def provider_error_message(code: ModelErrorCode, *, phase: str | None = None) -> str:
    """Return one stable, sanitized user-facing message for a provider failure."""

    if phase == "connect":
        return "连接模型服务超时"
    if phase == "first_token":
        return "等待模型首个响应超时"
    return {
        ModelErrorCode.AUTH: "认证失败，请检查 API Key 或重新配置 Provider",
        ModelErrorCode.NETWORK: "无法连接模型服务，请检查网络或代理设置后重试",
        ModelErrorCode.RATE_LIMIT: "模型服务限流，请稍后重试",
        ModelErrorCode.TIMEOUT: "等待模型响应超时，请稍后重试",
        ModelErrorCode.INVALID_RESPONSE: "模型响应无效，请检查 Provider 地址和模型配置",
        ModelErrorCode.TOOL_REPLAY_UNAVAILABLE: (
            "模型无法续接先前的工具请求。请在执行记录中核对已完成的操作，"
            "再发送一条新消息说明从哪里继续。"
        ),
        ModelErrorCode.CONTEXT_OVERFLOW: "模型上下文长度超过限制",
        ModelErrorCode.INTERNAL: "模型服务暂时不可用，请稍后重试",
    }[code]


class ModelFinishReason(StrEnum):
    """Normalized internal model finish reasons; vendor values never leak."""

    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"


class ModelCompletion(ProtocolModel):
    """Non-streaming response facts, without provider SDK objects."""

    content: str
    finish_reason: ModelFinishReason
    usage: ModelUsage = Field(default_factory=ModelUsage.unavailable)
    cost: ModelCost = Field(default_factory=ModelCost.unavailable)


class FinishReason(StrEnum):
    STOP = "stop"
    STEERED = "steered"
    CANCELLED = "cancelled"
    ERROR = "error"
    # Contract 1.0.0: a user pause interrupts the current turn only; the
    # business task stays resumable. Never reuse CANCELLED for a pause.
    INTERRUPTED = "interrupted"


class AgentStopCode(StrEnum):
    PROVIDER_AUTH = "provider_auth"
    PROVIDER_NETWORK = "provider_network"
    PROVIDER_RATE_LIMIT = "provider_rate_limit"
    PROVIDER_TIMEOUT = "provider_timeout"
    INVALID_RESPONSE = "invalid_response"
    PROVIDER_TOOL_REPLAY = "provider_tool_replay"
    MODEL_OUTPUT_LIMIT = "model_output_limit"
    CONTENT_FILTERED = "content_filtered"
    CONTEXT_BUDGET = "context_budget"
    MODEL_CALL_LIMIT = "model_call_limit"
    TOOL_CALL_LIMIT = "tool_call_limit"
    RUN_TIMEOUT = "run_timeout"
    LOOP_DETECTED = "loop_detected"
    MISSING_REQUIRED_CHANGE = "missing_required_change"
    VALIDATION_MISSING = "validation_missing"
    VALIDATION_FAILED = "validation_failed"
    UNEXPECTED_WORKSPACE_CHANGE = "unexpected_workspace_change"
    FORBIDDEN_WORKSPACE_CHANGE = "forbidden_workspace_change"
    UNRESOLVED_TOOL = "unresolved_tool"
    KNOWN_FAILURE = "known_failure"
    VERIFIER_FAILED = "verifier_failed"
    COMPLETION_INCONCLUSIVE = "completion_inconclusive"
    INTERNAL = "internal"
    # Contract 1.0.0 (TurnInterruptOutcome): the typed reason for a user pause.
    USER_PAUSE = "user_pause"
    PROCESS_INTERRUPTED = "process_interrupted"


class OutputLimitCause(StrEnum):
    """Optional provenance of the existing model output limit stop code."""

    PROVIDER_LENGTH = "provider_length"
    MESSAGE_STORAGE_LIMIT = "message_storage_limit"
    TOOL_CYCLE_RESULT_BUDGET = "tool_cycle_result_budget"


INTERRUPT_STOP_CODES = frozenset(
    {
        AgentStopCode.USER_PAUSE,
        AgentStopCode.PROCESS_INTERRUPTED,
        AgentStopCode.PROVIDER_AUTH,
        AgentStopCode.PROVIDER_NETWORK,
        AgentStopCode.PROVIDER_RATE_LIMIT,
        AgentStopCode.PROVIDER_TIMEOUT,
        AgentStopCode.INVALID_RESPONSE,
        AgentStopCode.PROVIDER_TOOL_REPLAY,
        AgentStopCode.CONTEXT_BUDGET,
        # A length-truncated model response is an uncommitted boundary: the
        # committed facts before it stay valid, so a durable host may park the
        # run for an explicit continuation instead of failing the task.
        # Continuation must stay user-driven — never raise the cap or loop.
        AgentStopCode.MODEL_OUTPUT_LIMIT,
        AgentStopCode.INTERNAL,
    }
)


class ModelEvent(MorrowModel):
    kind: Literal["text_delta", "activity", "reasoning_delta", "completed", "error"]
    text: str | None = None
    # Bounded, content-free progress marker; never carries reasoning or fragments.
    activity: Literal["reasoning", "tool_call"] | None = None
    # Vendor-visible reasoning fragment (kind="reasoning_delta"): a string field
    # the adapter explicitly recognized, size-bounded for transient display.
    # Opaque, encrypted or non-string payloads never enter this field.
    reasoning_text: str | None = None
    reasoning_truncated: bool = False
    finish_reason: ModelFinishReason | None = None
    message: AssistantMessage | None = None
    failure: ModelFailure | None = None
    made_progress: bool = False
    usage: ModelUsage = Field(default_factory=ModelUsage.unavailable)
    cost: ModelCost = Field(default_factory=ModelCost.unavailable)

    @model_validator(mode="after")
    def _reasoning_delta_coherence(self) -> ModelEvent:
        if self.kind == "reasoning_delta":
            if not isinstance(self.reasoning_text, str) or not self.reasoning_text:
                raise ValueError("reasoning_delta requires bounded reasoning_text")
            if len(self.reasoning_text) > REASONING_DELTA_MAX_CHARS:
                raise ValueError("reasoning_text exceeds the fragment bound")
            if self.text is not None or self.activity is not None or self.message is not None:
                raise ValueError("reasoning_delta carries only reasoning_text")
        elif self.reasoning_text is not None or self.reasoning_truncated:
            raise ValueError("reasoning_text requires kind=reasoning_delta")
        return self


class Profile(MorrowModel):
    name: str
    summary: str | None = None
    goals: list[str] = Field(default_factory=list)
    tech_stack: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    conventions: list[str] = Field(default_factory=list)


class CredentialRef(MorrowModel):
    """A versioned reference; the secret itself never enters this model."""

    ref: str
    version: int = 1


class ProviderModelConfig(MorrowModel):
    api_model_id: str
    capabilities: ModelCapabilityOverrides | None = None


class GenerationOptions(ProtocolModel):
    """Allowlisted request controls; None retains the adapter's omission behavior."""

    reasoning_effort: ReasoningEffort | None = None


class ChatSettings(ProtocolModel):
    """None inherits; an explicit empty generation object chooses adapter defaults."""

    model: ModelRef | None = None
    generation: GenerationOptions | None = None
    permission: Literal["manual", "auto-safe", "auto-sandboxed", "full-access-manual"] | None = None


class LastTestResult(MorrowModel):
    model_id: str | None = None
    ok: bool
    tested_at: datetime = Field(default_factory=utc_now)
    error_code: ModelErrorCode | None = None
    message: str | None = None


class ProviderConfig(MorrowModel):
    adapter: str
    base_url: str
    credential_ref: CredentialRef | None = None
    models: dict[str, ProviderModelConfig] = Field(default_factory=dict)
    last_test: LastTestResult | None = None


class WorkspaceIndexEntry(MorrowModel):
    workspace_id: str
    path: str
    display_name: str
    git_root: str | None = None
    last_used_at: datetime | None = None
    removed: bool = False


class WorkspaceIndex(MorrowModel):
    schema_version: Literal[WORKSPACE_INDEX_SCHEMA_VERSION] = WORKSPACE_INDEX_SCHEMA_VERSION
    revision: int = 0
    updated_at: datetime = Field(default_factory=utc_now)
    workspaces: dict[str, WorkspaceIndexEntry] = Field(default_factory=dict)


class StatePresence(StrEnum):
    MISSING = "missing"
    CLEARED = "cleared"
    PRESENT = "present"


class WorkspaceDocument(MorrowModel):
    schema_version: Literal[WORKSPACE_PROFILE_SCHEMA_VERSION] = WORKSPACE_PROFILE_SCHEMA_VERSION
    revision: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=utc_now)
    state: Literal["present", "cleared"] = "present"

    @field_validator("updated_at")
    @classmethod
    def updated_at_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("workspace document updated_at must be timezone-aware")
        return value


class ProfileDocument(WorkspaceDocument):
    profile: Profile | None = None

    @model_validator(mode="after")
    def payload_matches_state(self) -> ProfileDocument:
        if (self.state == "present") != (self.profile is not None):
            raise ValueError("Profile payload must match envelope state")
        return self


class WorkspaceIdentity(MorrowModel):
    workspace_id: str
    path: str
    display_name: str
    git_root: str | None = None


class WorkspaceCandidate(MorrowModel):
    path: str
    display_name: str
    git_root: str | None = None
    similar_workspace_ids: list[str] = Field(default_factory=list)


class WorkspaceResolution(MorrowModel):
    status: Literal["existing", "candidate"]
    identity: WorkspaceIdentity | None = None
    candidate: WorkspaceCandidate | None = None


class AgentEvent(MorrowModel):
    """Public event envelope. Unknown fields are intentionally ignored."""

    schema_version: int = CURRENT_SCHEMA_VERSION
    type: str
    event_id: str
    session_id: str
    turn_id: str
    sequence: int = Field(ge=1)
    timestamp: datetime = Field(default_factory=utc_now)
    payload: dict[str, Any] = Field(default_factory=dict)


class StateLoadStatus(StrEnum):
    OK = "ok"
    CORRUPT = "corrupt"
    UNSUPPORTED_SCHEMA = "unsupported_schema"


class StateWriteStatus(StrEnum):
    OK = "ok"
    REVISION_CONFLICT = "revision_conflict"
    FAILED = "failed"


class StateLoadResult(MorrowModel):
    status: StateLoadStatus
    presence: StatePresence | None = None
    value: Any | None = None
    revision: int | None = None
    error: str | None = None


class StateWriteResult(MorrowModel):
    status: StateWriteStatus
    value: Any | None = None
    revision: int | None = None
    error: str | None = None


def sanitize_text(value: str, max_length: int = 600) -> str:
    value = re.sub(
        r"(?i)(api[_ -]?key|authorization|token|password)\s*[:=]\s*\S+", r"\1=[已隐藏]", value
    )
    value = re.sub(r"sk-[A-Za-z0-9_-]+", "[已隐藏]", value)
    value = " ".join(value.split())
    return value[:max_length]
