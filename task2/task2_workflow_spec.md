# Task 2: Agent 工作流说明与认证报告 Schema 文档

---

## 一、Agent 工作流状态机

### 1.1 状态转移图

```
                    ┌────────────────────────────────────────────┐
                    │            L9 Interview FSM               │
                    │                                            │
                    │  ┌──────────┐                              │
                    │  │  CREATED │                              │
                    │  └────┬─────┘                              │
                    │       │ candidate confirms start           │
                    │       ▼                                    │
                    │  ┌──────────────┐                          │
                    │  │ PROVISIONING │──[timeout 15s]──┐        │
                    │  └──────┬───────┘                 │        │
                    │         │ success                 ▼        │
                    │         │              ┌─────────────────────┐
                    │         │              │PROVISIONING_FALLBACK│
                    │         │              └──────────┬──────────┘
                    │         │                         │          │
                    │         └──────────┬──────────────┘          │
                    │                    ▼                         │
                    │            ┌──────────────┐                  │
                    │            │ COMBAT_ACTIVE│◄─────────┐       │
                    │            └──┬───┬───┬──┘           │       │
                    │               │   │   │              │       │
                    │       ┌───────┘   │   └──────┐       │       │
                    │       ▼           ▼          ▼       │       │
                    │  ┌──────────┐ ┌────────┐ ┌───────┐  │       │
                    │  │COMBAT_   │ │DEBRIEF │ │FAILED │  │       │
                    │  │PAUSED    │ │-ING    │ │(cheat)│  │       │
                    │  └────┬─────┘ └───┬────┘ └───────┘  │       │
                    │       │           │                  │       │
                    │       └───────────┘                  │       │
                    │               │                      │       │
                    │               ▼                      │       │
                    │         ┌──────────┐                 │       │
                    │         │EVALUATING│                 │       │
                    │         └────┬─────┘                 │       │
                    │              │                       │       │
                    │         ┌────┴────┐                  │       │
                    │         ▼         ▼                  │       │
                    │   ┌──────────┐ ┌─────────────────┐   │       │
                    │   │CERTIFYING│ │EVALUATING_      │   │       │
                    │   └────┬─────┘ │FALLBACK         │   │       │
                    │        │       └────────┬────────┘   │       │
                    │        │                │            │       │
                    │        └────────┬───────┘            │       │
                    │                 ▼                    │       │
                    │           ┌──────────┐               │       │
                    │           │CERTIFIED │               │       │
                    │           └──────────┘               │       │
                    │                                      │       │
                    │  异常终端: CRASHED, ABANDONED         │       │
                    └──────────────────────────────────────────────┘
```

### 1.2 完整状态转换矩阵

| 当前状态 | 合法下一状态 | 转换条件 | 超时/阈值 |
|---------|-------------|---------|----------|
| CREATED | PROVISIONING | 候选人确认开始 | - |
| CREATED | FAILED | concurrency_count >= 3 (并发超限) | - |
| PROVISIONING | COMBAT_ACTIVE | Ingestion + Battlefield 成功 + concurrency OK | 总超时 15s |
| PROVISIONING | FAILED | concurrency_check.exceeds_limit = true | - |
| PROVISIONING | PROVISIONING_RETRYING | 任一 Agent 失败, retry < 3 | 单次 10-15s |
| PROVISIONING | PROVISIONING_FALLBACK | retry >= 3 或总超时 | 15s |
| PROVISIONING | CRASHED | 系统异常 | - |
| PROVISIONING_RETRYING | COMBAT_ACTIVE | 重试成功 | - |
| PROVISIONING_RETRYING | PROVISIONING_FALLBACK | 重试耗尽 | - |
| PROVISIONING_FALLBACK | COMBAT_ACTIVE | Fallback_Blueprint 加载完成 | - |
| COMBAT_ACTIVE | COMBAT_PAUSED | X-RAG 触发条件命中 | 防抖 60s |
| COMBAT_ACTIVE | COMBAT_PAUSED | 候选人沉默超时 (escalation: candidate_unresponsive) | 60s |
| COMBAT_ACTIVE | COMBAT_TIMEOUT_WARNING | 距截止 10min | 170min |
| COMBAT_ACTIVE | DEBRIEFING | 候选人提交 / 总超时 | 180min |
| COMBAT_ACTIVE | FAILED | 作弊标记 >= 3 次 critical | - |
| COMBAT_ACTIVE | ABANDONED | WebSocket 断开 > 5min | 300s |
| COMBAT_PAUSED | COMBAT_ACTIVE | 候选人回应追问 | - |
| DEBRIEFING | EVALUATING | Battle_Log 组装完成 | - |
| DEBRIEFING | FAILED | 数据不足无法评估 | - |
| EVALUATING | CERTIFYING | Oracle Judge 返回 OK | 总超时 30s |
| EVALUATING | EVALUATING_RETRYING | Judge 失败, retry < 3 | 单次 20s |
| EVALUATING | EVALUATING_FALLBACK | retry >= 3 或总超时 | 30s |
| EVALUATING_FALLBACK | CERTIFYING | 统计规则打分完成 | - |
| CERTIFYING | CERTIFIED | 报告签名 + 向量落盘完成 | - |
| CERTIFYING | FAILED | 评分模型不可信 | - |

### 1.3 状态机约束规则

- 使用显式邻接矩阵 `_VALID_TRANSITIONS` 定义所有合法转换
- 非法转换在运行时抛出 `IllegalStateTransitionError`
- 每次转换追加 `state_history` 记录 (from_state, to_state, reason, timestamp)
- 终端状态 (CERTIFIED / FAILED / CRASHED / ABANDONED) 不可再转换
- 状态持久化到 `assessments.interview_state` 和 `state_history` 字段

---

## 二、六层异常熔断机制

| 层级 | 机制 | 核心参数 | 触发条件 | 动作 |
|------|------|---------|---------|------|
| L1 | 单次调用超时 | ingestion:10s, battlefield:15s, xrag:8s, judge:20s | 单次 LLM 调用超时 | 指数退避重试 (2s/4s), 最多 2 次 |
| L2 | Agent 级熔断 | failure_threshold=3, recovery=30s | 同一 Agent 连续失败 3 次 | 熔断开路 (OPEN), 30s 内拒绝请求, 走 fallback |
| L3 | 阶段级总超时 | provisioning:15s, evaluation:30s | 整个阶段超时 | 强制终止, 触发阶段降级 |
| L4 | X-RAG 防抖 | debounce_window=60s | 60s 内重复触发 | 合并为单次介入, 丢弃重复 |
| L4b | 候选人沉默检测 | silence_threshold=60s | 60s 无任何事件 | escalation: candidate_unresponsive, 标记关联能力为 0 |
| L5 | 系统级降级 | Fallback_Blueprint | PROVISIONING 失败 | 加载静态备用蓝图 |
| L6 | 统计规则兜底 | 纯规则引擎 | Oracle Judge 失败 | 使用 scoring_checklist 规则计算 |

### 2.1 CircuitBreaker 状态机

```
CLOSED ──[failure_threshold 次连续失败]──► OPEN
OPEN   ──[recovery_timeout_ms 冷却到期]──► HALF_OPEN
HALF_OPEN ──[success_threshold 次连续成功]──► CLOSED
HALF_OPEN ──[1 次失败]──────────────────► OPEN
```

### 2.2 降级策略表

| Agent | 失败次数 | 降级动作 |
|-------|---------|---------|
| Ingestion | 3 | 使用候选人手动填写的技能标签作为 DNA 快照 |
| Battlefield | 3 | 使用预置 Fallback_Blueprint (静态备用残卷) |
| X-RAG | 5 | 跳过本次追问, 记录 escalation: xrag_unavailable |
| Oracle Judge | 3 | 使用纯统计规则 (scoring_checklist) 打分, 标记 scoring_model: fallback_statistical |

---

## 三、Agent 通信数据流

```
┌─────────────┐     ┌─────────────┐     ┌─────────────┐     ┌─────────────┐
│  Ingestion  │────►│ Battlefield │────►│    X-RAG    │────►│Oracle Judge │
│   Agent     │     │   Agent     │     │   Agent     │     │   Agent     │
└──────┬──────┘     └──────┬──────┘     └──────┬──────┘     └──────┬──────┘
       │                   │                   │                   │
       ▼                   ▼                   ▼                   ▼
  Candidate_DNA       Battlefield        Intervention         Judge_Result
  {                     {                   {                     {
    basic_info,          questions[],        intervention_type,    vector_updates[],
    work_history,        ability_bindings[], target_weakness,      verified_skills[],
    inferred_skills      x_rag_triggers[]    challenge_body        reranker_payload
  }                     }                   }                   }
```

---

## 四、认证报告 JSON Schema

### 4.1 顶层结构

```
CertificationReport
├── report_id: UUID
├── assessment_id: UUID
├── candidate_id: UUID
├── job_cert_id: UUID
├── job_title: string
├── report_version: "v2.0.0"
├── generated_at: datetime (ISO8601)
├── overall_score: float (0.0-1.0)
├── combat_confidence: float (0.0-1.0)
├── scoring_model: "ai_judge" | "fallback_statistical" | "fallback_partial"
├── estimated_level: "junior" | "mid" | "senior"
├── is_certified: boolean
│
├── radar_chart: RadarChartData
│   ├── candidate_dimensions: DimensionScore[] (6)
│   │   ├── dimension_name: string
│   │   ├── dimension_score: float (0.0-1.0)
│   │   ├── dimension_weight: float
│   │   └── top_contributing_atoms: [{atom_id, atom_name, score}] (3)
│   ├── peer_benchmark: float[] (6)
│   ├── top_performer_benchmark: float[] (6)
│   ├── dimension_labels: string[] (6)
│   ├── estimated_level: string
│   └── chart_config: {color_theme, stroke_width, ...}
│
├── top_abilities: AbilityDeepDive[] (≤20)
│   ├── atom_id: int (1-1024)
│   ├── atom_name: string
│   ├── domain: string
│   ├── score: float (-1.0 to 1.0, sentinel=-1.0)
│   ├── confidence: float
│   ├── evidence_snippet: string (≤100 chars)
│   ├── questions_that_assessed: UUID[]
│   └── peer_percentile: float | null
│
├── weakness_abilities: AbilityDeepDive[] (≤5)
│
├── verified_skills: string[]
├── unverified_claimed_skills: string[]
│
├── combat_highlights: CombatHighlight[] (≤10)
│   ├── question_id: UUID
│   ├── highlight_type: enum
│   ├── description: string
│   └── atom_ids_tested: int[]
│
├── reranker_payload: string (100-200 chars, 130-150 words)
│
├── cheat_flags: CheatFlag[]
│   ├── flag_type: enum
│   ├── severity: "low" | "medium" | "high" | "critical"
│   ├── evidence: string
│   └── detected_at: datetime
│
├── clean_record: boolean
│
├── capability_vector_snapshot: CapabilityVectorSnapshot
│   ├── non_zero_dimensions: AbilityDeepDive[]
│   ├── zero_dimensions: [{atom_id, atom_name}]
│   ├── sentinel_dimensions_count: int
│   ├── total_dimensions: 1024
│   └── vec_version: "v2.0.0"
│
├── anti_tamper: AntiTamperProof
│   ├── proof_version: "1.0"
│   ├── proof_algorithm: "HMAC-SHA256"
│   ├── data_hash: string (SHA-256)
│   ├── issuer_signature: string (HMAC-SHA256)
│   ├── certified_at: datetime
│   ├── issuer: "归心 L9 Oracle Judge v2.0"
│   └── blockchain_anchor: string | null
│
├── combat_stats: CombatStats
│   ├── total_questions: int
│   ├── questions_answered: int
│   ├── total_xrag_interventions: int
│   ├── total_combat_duration_seconds: int
│   ├── avg_response_time_seconds: float
│   ├── test_pass_rate: float
│   ├── code_commits: int
│   ├── code_lines_changed: int
│   └── longest_stuck_duration_seconds: int
│
└── render_hints: {color_theme, font_family, accent_color, ...}
```

### 4.2 防伪确权验签流程

```
┌─ 服务端签名 ───────────────────────────────────┐
│                                                   │
│  1. 提取确定性字段:                                │
│     cert_time + assessment_id + candidate_id       │
│     + dimension_scores_digest                      │
│                                                   │
│  2. SHA-256(canonical_string) → data_hash         │
│                                                   │
│  3. HMAC-SHA256(data_hash, GUIXIN_SIGNING_KEY)    │
│     → issuer_signature                             │
│                                                   │
│  4. 写入 report.anti_tamper                        │
└───────────────────────────────────────────────────┘

┌─ 前端验签 ───────────────────────────────────────┐
│                                                   │
│  1. 从 report JSON 提取 anti_tamper.data_hash      │
│                                                   │
│  2. 使用相同算法重算:                               │
│     SHA-256(cert_time + assessment_id             │
│     + candidate_id + scores_digest)               │
│     → recomputed_hash                             │
│                                                   │
│  3. 比对 recomputed_hash == data_hash?            │
│     → 一致: 内容未被篡改                           │
│     → 不一致: 报告已损坏, 触发安全告警             │
│                                                   │
│  4. (可选) 跳转 blockchain_anchor                  │
│     验证链上存证                                    │
└───────────────────────────────────────────────────┘
```

### 4.3 Mock 数据策略

- 所有 Mock 数据由 `MockConfig` 对象参数化生成
- `seed` 控制可复现随机
- `score_range`, `confidence_range` 等区间参数可调
- `AbilityLibraryProvider` 接口注入能力库 (Mock / 真实)
- 零硬编码 magic number — 所有阈值在 MockConfig 中集中管理
- 两个场景示例: Senior AI 后端 + Mid 前端

---

## 五、文件清单

| 文件 | 说明 |
|------|------|
| `task2_agent_orchestrator.py` | FSM 状态机 + CircuitBreaker + Orchestrator + Agent 基类 + 端到端演示 |
| `task2_cert_report_schema.py` | Pydantic 认证报告模型 + MockDataFactory + 自助验证 |
| `task2_workflow_spec.md` | 本文档 — 状态矩阵 + 降级策略 + Schema 概览 + 验签流程 |
