"""
# ============================================================================
# 归心 L9 — Task 2: Agent 工作流编排与异常熔断
#
# 描述:
#   实现 4 个 Agent 的完整状态机流转逻辑与 6 层异常熔断机制。
#   本代码为 Python 伪代码，核心类与方法完整可读，
#   外部依赖 (LLM API / Supabase / Redis) 均以 Mock 函数替代。
#
# 设计理念:
#   - 状态机使用显式邻接矩阵, 非法转换在开发期即报错
#   - 每个 Agent 独立 CircuitBreaker, 故障域隔离
#   - X-RAG Debounce 在 Orchestrator 层, 跨请求感知状态
#   - 所有阈值由 OrchestratorConfig 集中管理, 杜绝硬编码
# ============================================================================
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import Any, Awaitable, Callable, ClassVar, Optional, TypeVar

# ============================================================================
# 第一部分: 核心枚举与数据类
# ============================================================================


class InterviewState(Enum):
    """面试生命周期状态枚举 — 共 16 个状态"""

    CREATED = "created"
    PROVISIONING = "provisioning"
    PROVISIONING_RETRYING = "provisioning_retrying"
    PROVISIONING_FALLBACK = "provisioning_fallback"
    COMBAT_ACTIVE = "combat_active"
    COMBAT_PAUSED = "combat_paused"
    COMBAT_TIMEOUT_WARNING = "combat_timeout_warning"
    DEBRIEFING = "debriefing"
    EVALUATING = "evaluating"
    EVALUATING_RETRYING = "evaluating_retrying"
    EVALUATING_FALLBACK = "evaluating_fallback"
    CERTIFYING = "certifying"
    CERTIFIED = "certified"
    FAILED = "failed"
    CRASHED = "crashed"
    ABANDONED = "abandoned"

    @property
    def is_terminal(self) -> bool:
        return self in {
            InterviewState.CERTIFIED,
            InterviewState.FAILED,
            InterviewState.CRASHED,
            InterviewState.ABANDONED,
        }

    @property
    def is_combat_phase(self) -> bool:
        return self in {
            InterviewState.COMBAT_ACTIVE,
            InterviewState.COMBAT_PAUSED,
            InterviewState.COMBAT_TIMEOUT_WARNING,
        }

    @property
    def is_provisioning_phase(self) -> bool:
        return self in {
            InterviewState.PROVISIONING,
            InterviewState.PROVISIONING_RETRYING,
            InterviewState.PROVISIONING_FALLBACK,
        }

    @property
    def is_evaluating_phase(self) -> bool:
        return self in {
            InterviewState.EVALUATING,
            InterviewState.EVALUATING_RETRYING,
            InterviewState.EVALUATING_FALLBACK,
        }


class TransitionReason(Enum):
    SUCCESS = "success"
    TIMEOUT = "timeout"
    RETRY_EXHAUSTED = "retry_exhausted"
    FALLBACK_TRIGGERED = "fallback_triggered"
    CANDIDATE_ACTION = "candidate_action"
    CHEAT_DETECTED = "cheat_detected"
    SYSTEM_CRASH = "system_crash"
    CANDIDATE_ABANDON = "candidate_abandon"
    DEADLINE_REACHED = "deadline_reached"
    INSUFFICIENT_DATA = "insufficient_data"
    PROVISIONING_DONE = "provisioning_done"
    EVALUATION_DONE = "evaluation_done"
    CERTIFICATION_DONE = "certification_done"
    XRAG_INTERVENTION = "xrag_intervention"
    CANDIDATE_RESPONSE = "candidate_response"


class CircuitState(Enum):
    CLOSED = auto()       # 正常
    OPEN = auto()         # 熔断打开 — 拒绝请求
    HALF_OPEN = auto()    # 半开 — 探测中


@dataclass
class StateTransition:
    """单次状态转换记录 — 写入 state_history"""

    from_state: InterviewState
    to_state: InterviewState
    reason: TransitionReason
    timestamp: datetime = field(default_factory=lambda: datetime.utcnow())
    metadata: dict = field(default_factory=dict)


@dataclass
class CircuitBreakerConfig:
    """单个 Agent 的熔断器参数"""

    failure_threshold: int = 3
    success_threshold: int = 2          # HALF_OPEN → CLOSED 所需连续成功
    timeout_ms: int = 15_000            # 单次调用超时
    recovery_timeout_ms: int = 30_000   # OPEN → HALF_OPEN 冷却时间
    max_retries: int = 2                # 最大重试次数


# ============================================================================
# 第二部分: 熔断器实现
# ============================================================================

T = TypeVar("T")


@dataclass
class CircuitBreakerSnapshot:
    """熔断器运行态快照 — 用于断点恢复与监控"""

    name: str
    state: CircuitState
    failure_count: int
    last_failure_time: Optional[datetime]
    last_success_time: Optional[datetime]
    total_calls: int
    total_failures: int
    current_retry_count: int


class CircuitBreakerOpenError(Exception):
    """熔断器开路时抛出的异常"""

    def __init__(self, name: str, remaining_cooldown_ms: int):
        self.name = name
        self.remaining_cooldown_ms = remaining_cooldown_ms
        super().__init__(
            f"CircuitBreaker [{name}] is OPEN. "
            f"Retry in {remaining_cooldown_ms}ms."
        )


class AgentFailureError(Exception):
    """Agent 调用失败异常"""

    def __init__(
        self,
        agent_name: str,
        attempt: int,
        message: str,
        cause: Optional[Exception] = None,
    ):
        self.agent_name = agent_name
        self.attempt = attempt
        self.cause = cause
        super().__init__(f"[{agent_name}] attempt={attempt}: {message}")


class CircuitBreaker:
    """
    Agent 级熔断器。

    状态机:
        CLOSED ──[failure_threshold 次连续失败]──► OPEN
        OPEN   ──[recovery_timeout_ms 冷却到期]──► HALF_OPEN
        HALF_OPEN ──[success_threshold 次连续成功]──► CLOSED
        HALF_OPEN ──[1 次失败]──────────────────► OPEN

    同时封装: 超时保护 + 指数退避重试 + 降级调用
    """

    def __init__(self, name: str, config: Optional[CircuitBreakerConfig] = None):
        self.name = name
        self.config = config or CircuitBreakerConfig()
        self._state = CircuitState.CLOSED
        self._failure_count: int = 0
        self._last_failure_time: Optional[datetime] = None
        self._last_success_time: Optional[datetime] = None
        self._success_count_in_half_open: int = 0
        self._total_calls: int = 0
        self._total_failures: int = 0
        self._opened_at: Optional[datetime] = None
        self._lock = asyncio.Lock()

    # ── 核心调用入口 ──────────────────────────────────────

    async def call(
        self,
        primary_fn: Callable[..., Awaitable[T]],
        fallback_fn: Optional[Callable[..., Awaitable[T]]] = None,
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """
        统一调用入口 — 自动应用超时 / 重试 / 熔断 / 降级。
        """
        async with self._lock:
            if self._state == CircuitState.OPEN:
                if self._recovery_elapsed():
                    self._transition_to(CircuitState.HALF_OPEN)
                elif fallback_fn is not None:
                    return await fallback_fn(*args, **kwargs)
                else:
                    raise CircuitBreakerOpenError(
                        self.name, self._remaining_cooldown_ms()
                    )

            self._total_calls += 1

        try:
            result = await self._execute_with_retry(primary_fn, *args, **kwargs)
            await self._on_success()
            return result
        except AgentFailureError:
            await self._on_failure()
            if fallback_fn is not None:
                return await fallback_fn(*args, **kwargs)
            raise

    async def _execute_with_retry(
        self,
        fn: Callable[..., Awaitable[T]],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """内部重试循环 — 指数退避"""
        last_error: Optional[Exception] = None
        for attempt in range(self.config.max_retries + 1):
            try:
                return await asyncio.wait_for(
                    fn(*args, **kwargs),
                    timeout=self.config.timeout_ms / 1000.0,
                )
            except asyncio.TimeoutError:
                last_error = TimeoutError(
                    f"Timeout after {self.config.timeout_ms}ms"
                )
            except Exception as exc:
                last_error = exc

            if attempt < self.config.max_retries:
                backoff_ms = self._backoff_ms(attempt)
                await asyncio.sleep(backoff_ms / 1000.0)

        raise AgentFailureError(
            agent_name=self.name,
            attempt=self.config.max_retries + 1,
            message=str(last_error),
            cause=last_error,
        )

    # ── 状态转换 ──────────────────────────────────────────

    async def _on_success(self) -> None:
        async with self._lock:
            self._last_success_time = datetime.utcnow()
            self._failure_count = 0
            if self._state == CircuitState.HALF_OPEN:
                self._success_count_in_half_open += 1
                if self._success_count_in_half_open >= self.config.success_threshold:
                    self._transition_to(CircuitState.CLOSED)

    async def _on_failure(self) -> None:
        async with self._lock:
            self._failure_count += 1
            self._total_failures += 1
            self._last_failure_time = datetime.utcnow()

            if self._state == CircuitState.HALF_OPEN:
                self._transition_to(CircuitState.OPEN)
            elif (
                self._state == CircuitState.CLOSED
                and self._failure_count >= self.config.failure_threshold
            ):
                self._transition_to(CircuitState.OPEN)

    def _transition_to(self, new_state: CircuitState) -> None:
        self._state = new_state
        if new_state == CircuitState.OPEN:
            self._opened_at = datetime.utcnow()
            self._success_count_in_half_open = 0
        elif new_state == CircuitState.CLOSED:
            self._success_count_in_half_open = 0
            self._opened_at = None

    # ── 辅助方法 ──────────────────────────────────────────

    def _recovery_elapsed(self) -> bool:
        if self._opened_at is None:
            return False
        return (
            datetime.utcnow() - self._opened_at
        ).total_seconds() * 1000 >= self.config.recovery_timeout_ms

    def _remaining_cooldown_ms(self) -> int:
        if self._opened_at is None:
            return 0
        elapsed_ms = int(
            (datetime.utcnow() - self._opened_at).total_seconds() * 1000
        )
        return max(0, self.config.recovery_timeout_ms - elapsed_ms)

    def _backoff_ms(self, attempt: int) -> int:
        return self.config.timeout_ms // 4 * (2**attempt)

    def snapshot(self) -> CircuitBreakerSnapshot:
        return CircuitBreakerSnapshot(
            name=self.name,
            state=self._state,
            failure_count=self._failure_count,
            last_failure_time=self._last_failure_time,
            last_success_time=self._last_success_time,
            total_calls=self._total_calls,
            total_failures=self._total_failures,
            current_retry_count=self._failure_count,
        )

    @property
    def state(self) -> CircuitState:
        return self._state


# ============================================================================
# 第三部分: 状态机实现
# ============================================================================


class IllegalStateTransitionError(Exception):
    """非法状态转换异常"""

    def __init__(self, from_state: InterviewState, to_state: InterviewState):
        super().__init__(
            f"Illegal transition: {from_state.value} → {to_state.value}"
        )


@dataclass
class AssessmentStateMachine:
    """
    单次面试的 FSM 实例。

    使用显式邻接矩阵定义所有合法转换。
    每次转换追加 state_history，完整审计链。
    """

    assessment_id: uuid.UUID
    current_state: InterviewState = InterviewState.CREATED
    state_history: list[StateTransition] = field(default_factory=list)
    created_at: datetime = field(default_factory=lambda: datetime.utcnow())
    combat_deadline: Optional[datetime] = None

    # ── 邻接矩阵: 显式定义所有合法转换 ──────────────────

    _VALID_TRANSITIONS: ClassVar[dict[InterviewState, set[InterviewState]]] = {
        InterviewState.CREATED: {
            InterviewState.PROVISIONING,
        },
        InterviewState.PROVISIONING: {
            InterviewState.PROVISIONING_RETRYING,
            InterviewState.PROVISIONING_FALLBACK,
            InterviewState.COMBAT_ACTIVE,
            InterviewState.CRASHED,
        },
        InterviewState.PROVISIONING_RETRYING: {
            InterviewState.PROVISIONING,
            InterviewState.PROVISIONING_FALLBACK,
            InterviewState.COMBAT_ACTIVE,
            InterviewState.CRASHED,
        },
        InterviewState.PROVISIONING_FALLBACK: {
            InterviewState.COMBAT_ACTIVE,
            InterviewState.CRASHED,
        },
        InterviewState.COMBAT_ACTIVE: {
            InterviewState.COMBAT_PAUSED,
            InterviewState.COMBAT_TIMEOUT_WARNING,
            InterviewState.DEBRIEFING,
            InterviewState.FAILED,        # cheat early termination
            InterviewState.ABANDONED,
            InterviewState.CRASHED,
        },
        InterviewState.COMBAT_PAUSED: {
            InterviewState.COMBAT_ACTIVE,
            InterviewState.DEBRIEFING,
            InterviewState.ABANDONED,
            InterviewState.CRASHED,
        },
        InterviewState.COMBAT_TIMEOUT_WARNING: {
            InterviewState.COMBAT_ACTIVE,
            InterviewState.DEBRIEFING,
            InterviewState.CRASHED,
        },
        InterviewState.DEBRIEFING: {
            InterviewState.EVALUATING,
            InterviewState.FAILED,        # insufficient data
            InterviewState.CRASHED,
        },
        InterviewState.EVALUATING: {
            InterviewState.EVALUATING_RETRYING,
            InterviewState.EVALUATING_FALLBACK,
            InterviewState.CERTIFYING,
            InterviewState.FAILED,
            InterviewState.CRASHED,
        },
        InterviewState.EVALUATING_RETRYING: {
            InterviewState.EVALUATING,
            InterviewState.EVALUATING_FALLBACK,
            InterviewState.CERTIFYING,
            InterviewState.CRASHED,
        },
        InterviewState.EVALUATING_FALLBACK: {
            InterviewState.CERTIFYING,
            InterviewState.CRASHED,
        },
        InterviewState.CERTIFYING: {
            InterviewState.CERTIFIED,
            InterviewState.FAILED,
            InterviewState.CRASHED,
        },
        # 终端状态 — 不可再转换
        InterviewState.CERTIFIED: set(),
        InterviewState.FAILED: set(),
        InterviewState.CRASHED: set(),
        InterviewState.ABANDONED: set(),
    }

    # ── 方法 ─────────────────────────────────────────────

    def can_transition(self, to_state: InterviewState) -> bool:
        """验证转换是否合法"""
        return to_state in self._VALID_TRANSITIONS.get(self.current_state, set())

    async def transition(
        self,
        to_state: InterviewState,
        reason: TransitionReason,
        metadata: Optional[dict] = None,
    ) -> None:
        """执行状态转换 + 历史记录"""
        if not self.can_transition(to_state):
            raise IllegalStateTransitionError(self.current_state, to_state)

        t = StateTransition(
            from_state=self.current_state,
            to_state=to_state,
            reason=reason,
            metadata=metadata or {},
        )
        self.state_history.append(t)
        self.current_state = to_state
        await _mock_persist_state(self.assessment_id, to_state, self.state_history)

    @property
    def is_terminal(self) -> bool:
        return self.current_state.is_terminal

    @property
    def is_combat_phase(self) -> bool:
        return self.current_state.is_combat_phase

    def summary(self) -> dict:
        return {
            "assessment_id": str(self.assessment_id),
            "current_state": self.current_state.value,
            "transition_count": len(self.state_history),
            "combat_deadline": (
                self.combat_deadline.isoformat() if self.combat_deadline else None
            ),
        }


# ============================================================================
# 第四部分: Agent 基类
# ============================================================================


class SchemaValidationError(Exception):
    """Agent 输出校验失败"""

    def __init__(self, agent_name: str, message: str):
        super().__init__(f"[{agent_name}] Schema validation failed: {message}")


class BaseAgent(ABC):
    """
    Agent 基类 — 所有 Agent 的抽象父类。

    封装:
      - invoke() 统一入口: CircuitBreaker.call() 包裹
      - 输出 Schema 强校验
      - 降级实现的声明
    """

    def __init__(
        self,
        name: str,
        cb_config: Optional[CircuitBreakerConfig] = None,
        validate_output: bool = True,
    ):
        self.name = name
        self.circuit_breaker = CircuitBreaker(name, cb_config)
        self._validate_output = validate_output

    async def invoke(self, **kwargs: Any) -> Any:
        """统一入口 — 熔断器包裹 + 输出校验"""
        result = await self.circuit_breaker.call(
            primary_fn=self._invoke_impl,
            fallback_fn=self._fallback_impl if hasattr(self, "_fallback_impl") else None,
            **kwargs,
        )
        if self._validate_output and result is not None:
            self._validate(result)
        return result

    @abstractmethod
    async def _invoke_impl(self, **kwargs: Any) -> Any:
        """
        Agent 具体实现 — 子类覆写。
        返回值必须是可 JSON 序列化的 dict。
        """
        ...

    def _validate(self, output: Any) -> None:
        """子类可覆写以执行自定义 Schema 校验"""
        if not isinstance(output, dict):
            raise SchemaValidationError(
                self.name, f"Expected dict, got {type(output).__name__}"
            )

    def snapshot(self) -> CircuitBreakerSnapshot:
        return self.circuit_breaker.snapshot()


# ============================================================================
# 第五部分: 四个 Agent 的骨架实现
# ============================================================================


class IngestionAgent(BaseAgent):
    """
    Agent 1 — 数据解析。

    输入: resume_text (str), job_cert_id (uuid)
    输出: Candidate_DNA dict (见 agent_system_prompts.md)
    """

    def __init__(self) -> None:
        cfg = CircuitBreakerConfig(
            timeout_ms=10_000,
            max_retries=2,
            failure_threshold=3,
        )
        super().__init__(name="ingestion", cb_config=cfg)

    async def _invoke_impl(self, **kwargs: Any) -> dict:
        resume_text: str = kwargs["resume_text"]
        job_cert_id: str = kwargs["job_cert_id"]
        # ─── 实际实现: 调用 LLM，传入 Ingestion System Prompt ───
        return await _mock_llm_call("ingestion", resume_text=resume_text, job_cert_id=job_cert_id)

    async def _fallback_impl(self, **kwargs: Any) -> dict:
        """降级: 从候选人手动填写的技能标签构建 DNA"""
        return {
            "candidate_dna": {
                "basic_info": {
                    "years_of_experience": 0,
                    "education_level": "未知",
                    "current_role": "未知",
                },
                "work_history": [],
                "project_experience": [],
                "self_selected_sub_skills": kwargs.get("manual_skills", []),
                "inferred_skills": [],
                "parsing_confidence": 0.1,
                "data_completeness_warning": "简历解析失败, 使用手动标签作为降级快照",
            }
        }


class BattlefieldAgent(BaseAgent):
    """
    Agent 2 — 场景生成。

    输入: candidate_dna (dict), job_cert_id (uuid), role_schema (dict)
    输出: Battlefield dict (含题目 + ability_bindings + x_rag_triggers)
    """

    def __init__(self) -> None:
        cfg = CircuitBreakerConfig(
            timeout_ms=15_000,
            max_retries=2,
            failure_threshold=3,
        )
        super().__init__(name="battlefield", cb_config=cfg)

    async def _invoke_impl(self, **kwargs: Any) -> dict:
        candidate_dna: dict = kwargs["candidate_dna"]
        job_cert_id: str = kwargs["job_cert_id"]
        role_schema: dict = kwargs.get("role_schema", {})
        return await _mock_llm_call(
            "battlefield",
            candidate_dna=candidate_dna,
            job_cert_id=job_cert_id,
            role_schema=role_schema,
        )

    async def _fallback_impl(self, **kwargs: Any) -> dict:
        """降级: 加载预置 Fallback_Blueprint"""
        return await _load_fallback_blueprint(kwargs.get("job_cert_id", "unknown"))


class XRAGAgent(BaseAgent):
    """
    Agent 3 — 动态追问。

    输入: trigger (dict), question_id (uuid), battle_log_snapshot (dict)
    输出: Intervention dict (见 agent_system_prompts.md)
    """

    def __init__(self) -> None:
        cfg = CircuitBreakerConfig(
            timeout_ms=8_000,
            max_retries=1,            # X-RAG 对延迟敏感，少重试
            failure_threshold=5,      # 追问失败容忍度更高
        )
        super().__init__(name="xrag", cb_config=cfg)

    async def _invoke_impl(self, **kwargs: Any) -> dict:
        trigger: dict = kwargs["trigger"]
        question_id: str = kwargs["question_id"]
        battle_log_snapshot: dict = kwargs.get("battle_log_snapshot", {})
        return await _mock_llm_call(
            "xrag",
            trigger=trigger,
            question_id=question_id,
            battle_log_snapshot=battle_log_snapshot,
        )

    async def _fallback_impl(self, **kwargs: Any) -> dict:
        """降级: 跳过此次追问, 记录 escalation"""
        return {
            "intervention": None,
            "escalation": "xrag_unavailable",
            "ability_confidence_reduced": True,
        }


class OracleJudgeAgent(BaseAgent):
    """
    Agent 4 — 确权决策。

    输入: battle_log (dict), role_schema (dict), candidate_dna (dict)
    输出: Judge_Result dict (含 vector_updates + verified_skills + reranker_payload)
    """

    def __init__(self) -> None:
        cfg = CircuitBreakerConfig(
            timeout_ms=20_000,
            max_retries=2,
            failure_threshold=3,
        )
        super().__init__(name="oracle_judge", cb_config=cfg)

    async def _invoke_impl(self, **kwargs: Any) -> dict:
        battle_log: dict = kwargs["battle_log"]
        role_schema: dict = kwargs["role_schema"]
        candidate_dna: dict = kwargs.get("candidate_dna", {})
        return await _mock_llm_call(
            "oracle_judge",
            battle_log=battle_log,
            role_schema=role_schema,
            candidate_dna=candidate_dna,
        )

    async def _fallback_impl(self, **kwargs: Any) -> dict:
        """降级: 纯统计规则打分 (不依赖 LLM)"""
        return await _statistical_scoring(
            battle_log=kwargs.get("battle_log", {}),
            role_schema=kwargs.get("role_schema", {}),
        )


# ============================================================================
# 第六部分: Orchestrator 编排器 — 主入口
# ============================================================================


@dataclass
class OrchestratorConfig:
    """
    集中管理所有超时 / 重试 / 降级参数。
    杜绝硬编码分散在各处。
    """

    # PROVISIONING 阶段
    provisioning_total_timeout_ms: int = 15_000
    fallback_blueprint_id: str = "00000000-0000-0000-0000-000000000001"

    # COMBAT 阶段
    combat_total_duration_ms: int = 10_800_000   # 180 min
    combat_timeout_warning_at_ms: int = 10_200_000  # 170 min 预警
    xrag_debounce_ms: int = 60_000
    xrag_max_interventions: int = 3
    xrag_candidate_silence_threshold_ms: int = 60_000

    # 作弊检测
    max_cheat_flags_before_terminate: int = 3

    # EVALUATING 阶段
    evaluation_total_timeout_ms: int = 30_000

    # WebSocket
    websocket_disconnect_abandon_ms: int = 300_000  # 5 min


@dataclass
class BattleLog:
    """战役日志 — 累计所有事件 / 回答 / 追问"""

    events: list[dict] = field(default_factory=list)
    interventions: list[dict] = field(default_factory=list)
    question_answers: dict[str, dict] = field(default_factory=dict)
    xrag_intervention_count: int = 0
    last_xrag_at: Optional[datetime] = None
    last_event_at: Optional[datetime] = None
    cheat_flags: list[dict] = field(default_factory=list)

    def append(self, event: dict) -> None:
        self.events.append(event)
        self.last_event_at = datetime.utcnow()

    def add_intervention(self, intervention: dict) -> None:
        self.interventions.append(intervention)
        self.xrag_intervention_count += 1
        self.last_xrag_at = datetime.utcnow()

    def recent_snapshot(self, window_seconds: int = 300) -> dict:
        """取最近 N 秒的日志快照"""
        cutoff = datetime.utcnow() - timedelta(seconds=window_seconds)
        recent = [
            e for e in self.events
            if e.get("_ts", datetime.min) > cutoff
        ]
        return {"recent_events": recent, "intervention_count": self.xrag_intervention_count}


@dataclass
class Orchestrator:
    """
    L9 面试全生命周期编排器。

    职责:
      1. 按 FSM 顺序驱动 Agent
      2. 异常捕获 → 熔断判断 → 降级执行
      3. X-RAG Debounce / Checkpoint 协调
      4. WebSocket 事件分发
    """

    assessment_id: uuid.UUID
    candidate_id: uuid.UUID
    job_cert_id: uuid.UUID
    config: OrchestratorConfig = field(default_factory=OrchestratorConfig)

    # ── Agent 实例 ──
    ingestion: IngestionAgent = field(default_factory=IngestionAgent)
    battlefield: BattlefieldAgent = field(default_factory=BattlefieldAgent)
    xrag: XRAGAgent = field(default_factory=XRAGAgent)
    oracle_judge: OracleJudgeAgent = field(default_factory=OracleJudgeAgent)

    # ── 核心状态 ──
    fsm: AssessmentStateMachine = field(init=False)
    candidate_dna: Optional[dict] = None
    battlefield_data: Optional[dict] = None
    battle_log: BattleLog = field(default_factory=BattleLog)
    judge_result: Optional[dict] = None

    def __post_init__(self) -> None:
        self.fsm = AssessmentStateMachine(assessment_id=self.assessment_id)

    # ═══════════════════════════════════════════════════════
    # 阶段 1: PROVISIONING
    # ═══════════════════════════════════════════════════════

    async def run_provisioning(
        self,
        resume_text: str,
        manual_skills: Optional[list[str]] = None,
    ) -> None:
        """
        PROVISIONING 阶段: Ingestion → Battlefield (串行, 各自有熔断器)。

        总超时由 provisioning_total_timeout_ms 控制。
        超时或失败 → _handle_provisioning_fallback()
        """
        await self.fsm.transition(
            InterviewState.PROVISIONING, TransitionReason.CANDIDATE_ACTION
        )

        try:
            dna, battlefield_data = await asyncio.wait_for(
                self._provisioning_pipeline(resume_text, manual_skills),
                timeout=self.config.provisioning_total_timeout_ms / 1000.0,
            )
            self.candidate_dna = dna
            self.battlefield_data = battlefield_data

            # 并发检查: Ingestion 输出的 concurrency_check 若超限则拒绝
            concurrency = dna.get("candidate_dna", {}).get("concurrency_check", {})
            if concurrency.get("exceeds_limit"):
                await self.fsm.transition(
                    InterviewState.FAILED,
                    TransitionReason.INSUFFICIENT_DATA,
                    {"reason": "concurrency_limit_exceeded", "concurrency_check": concurrency},
                )
                return

            await self.fsm.transition(
                InterviewState.COMBAT_ACTIVE, TransitionReason.PROVISIONING_DONE
            )
            self.fsm.combat_deadline = datetime.utcnow() + timedelta(
                milliseconds=self.config.combat_total_duration_ms
            )

        except asyncio.TimeoutError:
            await self._handle_provisioning_fallback("timeout", manual_skills or [])
        except AgentFailureError as exc:
            await self._handle_provisioning_fallback(exc.agent_name, manual_skills or [])

    async def _provisioning_pipeline(
        self,
        resume_text: str,
        manual_skills: Optional[list[str]] = None,
    ) -> tuple[dict, dict]:
        """PROVISIONING 内部串行流水线 — role_schema 先于 Ingestion 加载"""
        role_schema = await _mock_load_role_schema(self.job_cert_id)
        dna = await self.ingestion.invoke(
            resume_text=resume_text,
            job_cert_id=str(self.job_cert_id),
            role_schema=role_schema,
            manual_skills=manual_skills or [],
        )
        battlefield_data = await self.battlefield.invoke(
            candidate_dna=dna,
            job_cert_id=str(self.job_cert_id),
            role_schema=role_schema,
        )
        return dna, battlefield_data

    async def _handle_provisioning_fallback(
        self,
        failed_source: str,
        manual_skills: list[str],
    ) -> None:
        """PROVISIONING 降级策略"""
        await self.fsm.transition(
            InterviewState.PROVISIONING_FALLBACK,
            TransitionReason.FALLBACK_TRIGGERED,
            {"failed_source": failed_source},
        )

        role_schema = await _mock_load_role_schema(self.job_cert_id)

        # Ingestion 失败 → 手动标签构建 DNA
        if failed_source in ("ingestion", "timeout") or self.candidate_dna is None:
            self.candidate_dna = await self.ingestion._fallback_impl(
                manual_skills=manual_skills,
                role_schema=role_schema,
            )

        # Battlefield 失败 → Fallback_Blueprint
        if failed_source in ("battlefield", "timeout") or self.battlefield_data is None:
            self.battlefield_data = await self.battlefield._fallback_impl(
                job_cert_id=str(self.job_cert_id)
            )

        # 并发检查 (降级路径同样需要)
        concurrency = self.candidate_dna.get("candidate_dna", {}).get("concurrency_check", {})
        if concurrency.get("exceeds_limit"):
            await self.fsm.transition(
                InterviewState.FAILED,
                TransitionReason.INSUFFICIENT_DATA,
                {"reason": "concurrency_limit_exceeded", "concurrency_check": concurrency},
            )
            return

        await self.fsm.transition(
            InterviewState.COMBAT_ACTIVE, TransitionReason.PROVISIONING_DONE
        )
        self.fsm.combat_deadline = datetime.utcnow() + timedelta(
            milliseconds=self.config.combat_total_duration_ms
        )

    # ═══════════════════════════════════════════════════════
    # 阶段 2: COMBAT — WebSocket 事件驱动
    # ═══════════════════════════════════════════════════════

    async def handle_candidate_event(self, event: dict) -> Optional[dict]:
        """
        COMBAT_ACTIVE 阶段的事件处理器。

        处理流程:
          1. 检查是否仍在 COMBAT 阶段
          2. 检查 combat_deadline
          3. 检查作弊标记
          4. Debounce 检查
          5. Checkpoint 匹配 trigger_condition
          6. X-RAG 介入 (如果满足条件)
          7. 返回 intervention (如有) → 推送到前端

        返回: intervention dict or None
        """
        if not self.fsm.is_combat_phase:
            return None

        # 超时检查
        if self._combat_deadline_exceeded():
            await self._force_debriefing()
            return None

        # 临近超时预警 (170min)
        if self._near_combat_deadline() and self.fsm.current_state != InterviewState.COMBAT_TIMEOUT_WARNING:
            await self.fsm.transition(
                InterviewState.COMBAT_TIMEOUT_WARNING,
                TransitionReason.DEADLINE_REACHED,
            )

        # 作弊检测
        if self._detect_cheat(event):
            self.battle_log.cheat_flags.append(event)
            if self._cheat_flags_critical_count >= self.config.max_cheat_flags_before_terminate:
                await self.fsm.transition(
                    InterviewState.FAILED, TransitionReason.CHEAT_DETECTED
                )
                return None

        # 追加事件
        event["_ts"] = datetime.utcnow()
        self.battle_log.append(event)

        # Debounce: 距上次 X-RAG 不足 60s → 跳过
        if self._xrag_cooldown_active():
            return None

        # Checkpoint: 匹配 trigger_condition
        triggers = self._match_xrag_triggers(event)
        if not triggers:
            return None

        # 介入次数上限
        if self.battle_log.xrag_intervention_count >= self.config.xrag_max_interventions:
            return None

        # 执行 X-RAG 介入
        await self.fsm.transition(
            InterviewState.COMBAT_PAUSED, TransitionReason.XRAG_INTERVENTION
        )

        try:
            intervention = await self.xrag.invoke(
                trigger=triggers[0],
                question_id=event.get("question_id", ""),
                battle_log_snapshot=self.battle_log.recent_snapshot(),
            )
        except AgentFailureError:
            intervention = await self.xrag._fallback_impl()

        if intervention and intervention.get("intervention") is not None:
            self.battle_log.add_intervention(intervention)

        return intervention

    async def handle_candidate_response(self, event: dict) -> None:
        """候选人回应追问后, 恢复 COMBAT_ACTIVE"""
        if self.fsm.current_state == InterviewState.COMBAT_PAUSED:
            await self.fsm.transition(
                InterviewState.COMBAT_ACTIVE, TransitionReason.CANDIDATE_RESPONSE
            )
        self.battle_log.append(event)

    async def check_candidate_silence(self) -> Optional[dict]:
        """
        沉默检测 — 由外部定时器周期性调用 (建议每 30s)。
        若候选人无任何事件超过 silence_threshold，触发 escalation。

        返回: escalation dict or None
        """
        if not self.fsm.is_combat_phase:
            return None
        if self.battle_log.last_event_at is None:
            return None

        elapsed_ms = (
            datetime.utcnow() - self.battle_log.last_event_at
        ).total_seconds() * 1000

        if elapsed_ms < self.config.xrag_candidate_silence_threshold_ms:
            return None

        # 候选人沉默超时 → 判定为回避
        await self.fsm.transition(
            InterviewState.COMBAT_PAUSED, TransitionReason.TIMEOUT
        )

        escalation = {
            "escalation": "candidate_unresponsive",
            "silence_duration_ms": elapsed_ms,
            "ability_marked_zero": self._active_question_atom_ids(),
            "on_silence_action": "简化问题并再次发问，若继续沉默则直接标记对应能力为0",
        }

        self.battle_log.add_intervention(escalation)
        return escalation

    def _active_question_atom_ids(self) -> list[int]:
        """获取当前活跃题目的所有 atom_id (用于沉默检测能力清零)"""
        if not self.battlefield_data:
            return []
        questions = self.battlefield_data.get("battlefield", {}).get("questions", [])
        atom_ids: list[int] = []
        for q in questions:
            for ab in q.get("ability_bindings", []):
                aid = ab.get("atom_id")
                if aid is not None:
                    atom_ids.append(aid)
        return atom_ids

    async def handle_candidate_submit(self) -> None:
        """候选人提交所有答案 → 进入 DEBRIEFING"""
        if self.fsm.is_combat_phase:
            await self.fsm.transition(
                InterviewState.DEBRIEFING, TransitionReason.CANDIDATE_ACTION
            )

    async def _force_debriefing(self) -> None:
        """超时强制收卷"""
        if self.fsm.is_combat_phase:
            await self.fsm.transition(
                InterviewState.DEBRIEFING, TransitionReason.DEADLINE_REACHED
            )

    # ═══════════════════════════════════════════════════════
    # 阶段 3: EVALUATING → CERTIFYING → CERTIFIED
    # ═══════════════════════════════════════════════════════

    async def run_evaluation(self) -> dict:
        """
        EVALUATING → CERTIFYING → CERTIFIED 阶段。

        包括 Oracle Judge 评分 + 认证报告生成 + 向量落盘。
        """
        # DEBRIEFING → EVALUATING
        if self.fsm.current_state != InterviewState.DEBRIEFING:
            await self.fsm.transition(
                InterviewState.DEBRIEFING, TransitionReason.DEADLINE_REACHED
            )

        await self.fsm.transition(
            InterviewState.EVALUATING, TransitionReason.SUCCESS
        )

        role_schema = await _mock_load_role_schema(self.job_cert_id)

        try:
            self.judge_result = await asyncio.wait_for(
                self.oracle_judge.invoke(
                    battle_log=self._build_battle_log_dict(),
                    role_schema=role_schema,
                    candidate_dna=self.candidate_dna or {},
                ),
                timeout=self.config.evaluation_total_timeout_ms / 1000.0,
            )
            scoring_model = self.judge_result.get("scoring_model", "ai_judge")

        except (asyncio.TimeoutError, AgentFailureError):
            await self.fsm.transition(
                InterviewState.EVALUATING_FALLBACK,
                TransitionReason.FALLBACK_TRIGGERED,
            )
            self.judge_result = await self.oracle_judge._fallback_impl(
                battle_log=self._build_battle_log_dict(),
                role_schema=role_schema,
            )
            scoring_model = "fallback_statistical"

        await self.fsm.transition(
            InterviewState.CERTIFYING, TransitionReason.EVALUATION_DONE
        )

        # 生成认证报告
        report = await _build_cert_report(
            assessment_id=self.assessment_id,
            candidate_id=self.candidate_id,
            job_cert_id=self.job_cert_id,
            judge_result=self.judge_result,
            battle_log=self._build_battle_log_dict(),
            fsm_summary=self.fsm.summary(),
            scoring_model=scoring_model,
        )

        # 向量落盘
        await _mock_persist_capability_vector(
            self.candidate_id, self.judge_result.get("vector_updates", [])
        )

        # 防伪签名
        signed_report = await _anti_tamper_sign(report)
        await _mock_persist_report(self.assessment_id, signed_report)

        await self.fsm.transition(
            InterviewState.CERTIFIED, TransitionReason.CERTIFICATION_DONE
        )

        return signed_report

    # ── 辅助判定 ──────────────────────────────────────────

    def _combat_deadline_exceeded(self) -> bool:
        if self.fsm.combat_deadline is None:
            return False
        return datetime.utcnow() > self.fsm.combat_deadline

    def _near_combat_deadline(self) -> bool:
        if self.fsm.combat_deadline is None:
            return False
        remaining_ms = (
            self.fsm.combat_deadline - datetime.utcnow()
        ).total_seconds() * 1000
        return 0 < remaining_ms <= self.config.combat_total_duration_ms - self.config.combat_timeout_warning_at_ms

    def _xrag_cooldown_active(self) -> bool:
        if self.battle_log.last_xrag_at is None:
            return False
        elapsed_ms = (
            datetime.utcnow() - self.battle_log.last_xrag_at
        ).total_seconds() * 1000
        return elapsed_ms < self.config.xrag_debounce_ms

    def _match_xrag_triggers(self, event: dict) -> list[dict]:
        """
        匹配预设的 X-RAG trigger_condition。

        策略: 将 event type 映射为中文关键词，然后在 trigger_condition 文本中做关键词子串匹配。
        生产环境应替换为 embedding 相似度计算。
        """
        if not self.battlefield_data:
            return []

        # event type → trigger_condition 关键词映射
        event_type = event.get("type", "")
        keyword_map = {
            "code_diff": ["代码", "提交", "修改", "变更", "未配对", "未处理", "缺少"],
            "test_pass": ["测试通过", "测试用例", "运行通过", "Happy Path"],
            "stuck_60s": ["60秒", "停留", "无有效", "无响应", "无操作"],
            "answer_submitted": ["方案", "回答", "输出", "给出"],
            "error_log": ["异常日志", "错误", "上线后", "失败"],
            "silence": ["沉默", "无响应"],
        }
        keywords = keyword_map.get(event_type, [])

        question_id = event.get("question_id", "")
        questions = self.battlefield_data.get("battlefield", {}).get("questions", [])
        matched = []
        for q in questions:
            if q.get("question_id") != question_id:
                continue
            for trigger in q.get("x_rag_triggers", []):
                condition = trigger.get("trigger_condition", "")
                # 关键词匹配: event type 关键词出现在 trigger_condition 中则触发
                if any(kw in condition for kw in keywords):
                    matched.append(trigger)
        return matched

    def _detect_cheat(self, event: dict) -> bool:
        return event.get("cheat_flag") is not None

    @property
    def _cheat_flags_critical_count(self) -> int:
        return sum(
            1 for f in self.battle_log.cheat_flags
            if f.get("severity") == "critical"
        )

    def _build_battle_log_dict(self) -> dict:
        return {
            "events": self.battle_log.events,
            "interventions": self.battle_log.interventions,
            "question_answers": self.battle_log.question_answers,
            "cheat_flags": self.battle_log.cheat_flags,
        }

    def agent_health_report(self) -> dict:
        """所有 Agent 的熔断器健康报告 — 用于监控面板"""
        return {
            "ingestion": vars(self.ingestion.snapshot()),
            "battlefield": vars(self.battlefield.snapshot()),
            "xrag": vars(self.xrag.snapshot()),
            "oracle_judge": vars(self.oracle_judge.snapshot()),
            "fsm": self.fsm.summary(),
        }


# ============================================================================
# 第七部分: Mock 函数 — 替代外部依赖
# ============================================================================


async def _mock_llm_call(agent_name: str, **kwargs: Any) -> dict:
    """
    模拟 LLM API 调用。
    生产环境替换为实际的 Anthropic / OpenAI API 调用。
    """
    # 模拟 500ms-2s 的 LLM 延迟
    import random

    delay = random.uniform(0.5, 2.0)
    await asyncio.sleep(delay)

    # 10% 概率模拟超时 (触发重试逻辑)
    if random.random() < 0.10:
        raise asyncio.TimeoutError(f"[{agent_name}] LLM timeout")

    return {
        "_mock": True,
        "agent": agent_name,
        "generated_at": datetime.utcnow().isoformat(),
        "input_keys": list(kwargs.keys()),
    }


async def _mock_load_role_schema(job_cert_id: uuid.UUID) -> dict:
    """模拟从 role_schemas 表加载岗位维度定义"""
    return {
        "job_cert_id": str(job_cert_id),
        "dimensions": [
            {"name": "系统架构能力", "atom_ids": [1, 2, 3, 4, 5], "weight": 0.25},
            {"name": "并发编程", "atom_ids": [101, 102, 103, 104, 105], "weight": 0.20},
            {"name": "数据工程", "atom_ids": [201, 202, 203], "weight": 0.15},
            {"name": "工程效能", "atom_ids": [301, 302, 303], "weight": 0.15},
            {"name": "业务理解", "atom_ids": [401, 402, 403], "weight": 0.10},
            {"name": "安全与韧性", "atom_ids": [501, 502, 503], "weight": 0.15},
        ],
    }


async def _load_fallback_blueprint(job_cert_id: str) -> dict:
    """加载预置 Fallback_Blueprint — PROVISIONING 降级用"""
    return {
        "battlefield": {
            "battlefield_id": str(uuid.uuid4()),
            "generation_mode": "hybrid",
            "is_fallback": True,
            "context_blueprint": {
                "framework_name": "归心标准评估框架 (Fallback)",
                "framework_description": "Battlefield Agent 生成超时, 使用预置静态蓝图",
                "core_trap": "标准陷阱: 异常处理缺失检查",
            },
            "questions": [
                {
                    "question_id": str(uuid.uuid4()),
                    "question_type": "system_design",
                    "question_text": "请设计一个高并发场景下的限流系统。要求: 支持滑动窗口 + 令牌桶, 并说明在分布式环境下的一致性保证方案。",
                    "difficulty": "hard",
                    "estimated_time_minutes": 30,
                    "ability_bindings": [
                        {"atom_id": 1, "weight": 0.6},
                        {"atom_id": 101, "weight": 0.4},
                    ],
                    "x_rag_triggers": [
                        {
                            "trigger_condition": "候选人未提及分布式一致性方案",
                            "injection_type": "requirement_shift",
                            "injection_payload": "如果限流服务本身宕机, 如何保证不丢失窗口计数?",
                        }
                    ],
                }
            ],
            "total_questions": 1,
            "total_ability_coverage": 2,
            "ability_weight_sum": 1.0,
        }
    }


async def _statistical_scoring(battle_log: dict, role_schema: dict) -> dict:
    """纯统计规则打分 — Oracle Judge 降级方案"""
    return {
        "judge_result": {
            "assessment_id": "",
            "vector_updates": [],
            "verified_skills": [],
            "reranker_payload": "评估采用统计规则兜底, 置信度有限。",
            "combat_confidence": 0.4,
            "scoring_model": "fallback_statistical",
            "cheat_flags": [],
        }
    }


async def _build_cert_report(
    assessment_id: uuid.UUID,
    candidate_id: uuid.UUID,
    job_cert_id: uuid.UUID,
    judge_result: dict,
    battle_log: dict,
    fsm_summary: dict,
    scoring_model: str,
) -> dict:
    """生成认证报告 — 生产实现见 task2_cert_report_schema.py"""
    return {
        "report_id": str(uuid.uuid4()),
        "assessment_id": str(assessment_id),
        "candidate_id": str(candidate_id),
        "job_cert_id": str(job_cert_id),
        "overall_score": 0.0,
        "combat_confidence": judge_result.get("judge_result", {}).get("combat_confidence", 0.0),
        "scoring_model": scoring_model,
        "fsm_transitions": fsm_summary.get("transition_count", 0),
    }


async def _anti_tamper_sign(report: dict) -> dict:
    """
    防伪签名 — 对报告核心数据做 HMAC-SHA256。
    signing_key 从环境变量 GUIXIN_SIGNING_KEY 读取。
    """
    import os

    signing_key = os.environ.get("GUIXIN_SIGNING_KEY", "dev-secret-key")
    # 提取确定性字段做 hash
    canonical = json.dumps({
        "assessment_id": report.get("assessment_id"),
        "candidate_id": report.get("candidate_id"),
        "overall_score": report.get("overall_score"),
    }, sort_keys=True)
    data_hash = hashlib.sha256(canonical.encode()).hexdigest()
    signature = hmac.new(
        signing_key.encode(), data_hash.encode(), hashlib.sha256
    ).hexdigest()

    report["anti_tamper"] = {
        "proof_version": "1.0",
        "proof_algorithm": "HMAC-SHA256",
        "data_hash": data_hash,
        "issuer_signature": signature,
        "certified_at": datetime.utcnow().isoformat(),
        "issuer": "归心 L9 Oracle Judge v2.0",
        "blockchain_anchor": None,
    }
    return report


async def _mock_persist_state(
    assessment_id: uuid.UUID,
    state: InterviewState,
    history: list[StateTransition],
) -> None:
    """持久化 FSM 状态到 assessments 表"""
    # 生产: UPDATE assessments SET interview_state=$1, state_history=$2 WHERE id=$3
    pass


async def _mock_persist_capability_vector(
    candidate_id: uuid.UUID, vector_updates: list[dict]
) -> None:
    """持久化 1024 维能力向量到 candidates.capability_vector"""
    # 生产: UPDATE candidates SET capability_vector=$1, last_certified_at=NOW() WHERE id=$2
    pass


async def _mock_persist_report(assessment_id: uuid.UUID, report: dict) -> None:
    """持久化认证报告到 assessments.final_report_structured"""
    # 生产: UPDATE assessments SET final_report_structured=$1 WHERE id=$2
    pass


# ============================================================================
# 第八部分: 端到端演示
# ============================================================================


async def demo_full_lifecycle() -> None:
    """
    完整的一次 L9 面试生命周期演示。
    展示 4 个 Agent 的状态流转和异常处理。
    """

    assessment_id = uuid.uuid4()
    candidate_id = uuid.uuid4()
    job_cert_id = uuid.uuid4()

    orch = Orchestrator(
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        job_cert_id=job_cert_id,
    )

    print("=" * 60)
    print("归心 L9 面试生命周期演示")
    print(f"Assessment: {assessment_id}")
    print(f"Candidate:   {candidate_id}")
    print(f"Job:         {job_cert_id}")
    print("=" * 60)

    # ── 阶段 1: PROVISIONING ──
    print("\n[1/4] PROVISIONING ...")
    resume_text = "5年Go后端开发经验，熟悉Redis/K8s/微服务架构，主导过日均亿级请求的网关系统设计。"
    await orch.run_provisioning(resume_text=resume_text)
    print(f"  State: {orch.fsm.current_state.value}")
    print(f"  DNA generated: {orch.candidate_dna is not None}")
    print(f"  Battlefield generated: {orch.battlefield_data is not None}")

    # ── 阶段 2: COMBAT — 模拟候选人与 X-RAG 交互 ──
    print("\n[2/4] COMBAT PHASE ...")
    combat_events = [
        {"question_id": "q1", "type": "code_diff", "cheat_flag": None},
        {"question_id": "q1", "type": "test_pass", "cheat_flag": None},
        {"question_id": "q2", "type": "answer_submitted", "cheat_flag": None},
        {"question_id": "q2", "type": "stuck_60s", "cheat_flag": None},
    ]
    for i, event in enumerate(combat_events):
        intervention = await orch.handle_candidate_event(event)
        if intervention:
            print(f"  X-RAG介入 #{orch.battle_log.xrag_intervention_count}: {intervention.get('_mock', '')}")
            await orch.handle_candidate_response({"type": "candidate_replied"})

    await orch.handle_candidate_submit()
    print(f"  State: {orch.fsm.current_state.value}")
    print(f"  Battle events: {len(orch.battle_log.events)}")
    print(f"  X-RAG interventions: {orch.battle_log.xrag_intervention_count}")

    # ── 阶段 3: EVALUATING → CERTIFYING ──
    print("\n[3/4] EVALUATING → CERTIFYING ...")
    signed_report = await orch.run_evaluation()
    print(f"  State: {orch.fsm.current_state.value}")
    print(f"  Signed: {'anti_tamper' in signed_report}")

    # ── 最终汇总 ──
    print("\n[4/4] CERTIFIED [OK]")
    print(f"  Final state: {orch.fsm.current_state.value}")
    print(f"  Total transitions: {len(orch.fsm.state_history)}")
    print(f"  Agents health:")
    for name, health in orch.agent_health_report().items():
        if name != "fsm":
            print(f"    {name}: state={health['state']}, failures={health['total_failures']}")

    # ── 完整状态历史 ──
    print("\n─── State Transition Timeline ───")
    for i, t in enumerate(orch.fsm.state_history):
        print(f"  {i+1}. {t.from_state.value} → {t.to_state.value}  [{t.reason.value}]")


if __name__ == "__main__":
    asyncio.run(demo_full_lifecycle())
