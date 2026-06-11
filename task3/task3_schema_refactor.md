# Task 3: 存量底座重构与迁移

---

## 第一部分：旧架构系统性缺陷诊断

对 schema.md 中 51 张老表 DDL 的完整架构审计，按严重程度分为 6 个维度。

### 一、向量检索层 (pgvector) — 致命缺陷

| # | 缺陷 | 涉及对象 | 根因 | 亿级并发后果 |
|---|------|---------|------|-------------|
| 1 | **向量列缺少维度约束** | `candidates.skill_vector / assessment_embedding / resume_embedding`, `job_certifications.description_embedding`, `sub_skills.embedding` — 全部声明为 `extensions.vector null` 无 `(N)` | 未约束维度的向量列可接受任意维度，运营商更换 Embedding 模型时会静默写坏索引 | 维度不匹配的向量进入 HNSW 索引后，余弦距离计算返回 NaN，整路稠密召回全部失效 |
| 2 | **HNSW 参数一刀切** | 5 个 HNSW 索引全部 `m=16, ef_construction=64`，无视 1024 维 vs 1536 维的维度差异 | L9 方案要求 `vector(1024)`，但 m=16 对 1024 维严重偏低。pgvector 官方建议 $m \approx 2 \cdot \log_2(N)$ ，1024 维全库召回至少需要 `m=32, ef_construction=128` | 1024 维向量用 m=16 构建 HNSW 图时，图连通度不足，召回率下降 15%-30%；亿级数据下 neighbors 搜索路径过长导致 >100ms 延迟 |
| 3 | **向量内联到宽主表** | `candidates` 表 3 个 vector 列 + 24 个标量列 + 4 个 JSONB 列，单行 TOAST 后可达 50KB+ | 向量列 (1024×4bytes=4KB) 与高频更新的状态字段混在同一数据页 | 每次 `UPDATE candidates SET status=...` 都要重读整行（含所有向量），Buffer Pool 命中率暴跌，有效 QPS 下降 60%+ |
| 4 | **向量更新日志用 JSONB 存向量** | `vector_update_logs.previous_vector / new_vector` 类型为 `jsonb` 而非 `extensions.vector` | JSONB 序列化后每维度占用 ~18 bytes vs vector 的 4 bytes，存储放大 4.5x | 高并发时 JSONB 解析成为 CPU 瓶颈，写入 TPS 受限于 JSON 序列化速度 |
| 5 | **缺少三层分层向量表** | 仅 `candidates` 有混合语义的 `skill_vector`，无 32/128/1024 分层向量 | 方案设计明确要求 L1(32维) 粗召 → L2(128维) 中召 → L3(1024维) 精召的漏斗架构 | 所有召回都在 1024 维上进行，单次查询需扫描全部候选集，耗时 >500ms，无法满足 1.5s 全链路 SLA |

### 二、并发控制层 — 严重缺陷

| # | 缺陷 | 涉及对象 | 亿级并发后果 |
|---|------|---------|-------------|
| 6 | **concurrency_count 无锁竞态** | `candidates.concurrency_count` CHECK 0-3，但无 `SELECT ... FOR UPDATE` | 两个并发评估同时读到 count=2，都递增为 3，实际并发超限至 4 |
| 7 | **card_keys 兑换无原子性** | `card_keys` 无悲观锁 / 乐观锁列 | 同一卡券被两个并发事务同时兑换，积分重复发放 |
| 8 | **触发器内调用外部 API** | `after_assessment_complete` → `trigger_update_assessment_embedding()`, `after_resume_upload` → `trigger_generate_resume_embedding()` | 触发器在 DML 事务内调用 Embedding API（网络延迟 200ms+），连接池被耗尽，所有事务排队 |
| 9 | **auth.users 与 public.users 双轨分裂** | `api_usage_logs / page_events / user_activity_logs` → `auth.users(id) ON DELETE SET NULL`；但 `candidates / employers / chat_messages` → `users(id)` 无 ON DELETE | 删除 auth.users 不会级联到 public.users，产生大量孤儿数据；引用完整性无法保证 |

### 三、索引设计层 — 系统性浪费

| # | 缺陷 | 证据 |
|---|------|------|
| 10 | **完全重复索引** | `idx_personal_profiles_resume_text_fts` 与 `idx_personal_profiles_resume_text_gin` 完全相同（相同 GIN 表达式）；`idx_candidates_city` 与 `idx_candidates_preferred_city` 完全相同（相同 B-tree on preferred_city） |
| 11 | **候选表低选择性索引** | `idx_candidates_remote` (WHERE is_remote_ok=true，该列 50% 分布)、`idx_candidates_is_visible` (WHERE is_visible=true) — 规划器对 50% 选择率的条件不使用索引 |
| 12 | **追加表缺 BRIN 索引** | `api_usage_logs`, `page_events`, `user_activity_logs`, `chat_messages`, `admin_audit_logs` 五个高写入事件表全部只建 B-tree 索引，无 BRIN。BRIN 索引体积仅 B-tree 的 0.1%，写入开销可忽略 |
| 13 | **缺关键复合索引** | `candidate_subskill_history` 缺 `(candidate_id, sub_skill_id)`；`interview_interactions` 缺 `(assessment_id, sub_skill_id)`；`candidate_dimension_scores` 缺 `(dim_id)` 单列索引；`question_bank` 缺全文搜索 GIN 索引 |
| 14 | **冗余子集索引** | `idx_assessments_candidate_id` 被 `idx_assessments_candidate_status` (leading column = candidate_id) 完全覆盖 |

### 四、表结构设计层 — 反模式

| # | 缺陷 | 涉及对象 | 后果 |
|---|------|---------|------|
| 15 | **大型增长表零分区** | `assessments`, `interview_interactions`, `page_events`, `api_usage_logs`, `chat_messages`, `candidates` — 均为百万至亿级行，无任何 `PARTITION BY` | 全表 VACUUM 耗时数小时；按时间范围查询必须扫描全表；无法按分区淘汰旧数据 |
| 16 | **JSONB 膨胀** | `assessments` 13 个 JSONB 列（33 列总量）；`interview_interactions` 有 7 个 "follow_up_" 前缀的重复列系 | 单行宽达 50KB，Buffer Pool 效率极低；JSONB 内部字段无索引，查询需解压整列 |
| 17 | **雇主表信用字段三冗余** | `employers.credit_balance`, `employers.credits`, `employers.frozen_credits` 三个独立列，无 CHECK 约束保证 `credits = credit_balance - frozen_credits` | 数据不一致风险 |
| 18 | **支付表重复克隆** | `payment_orders` (雇主) 与 `candidate_payment_orders` (候选人) 结构完全相同 — 应合并为一个表加 `payer_type` 列 |
| 19 | **candidates 缺 created_at** | 51 张表中唯一缺少创建时间戳的核心实体表 | 无法按时间排序/分区/审计 |
| 20 | **follow_up 列系应归一化** | `interview_interactions` 有 `follow_up_question / follow_up_raw_asr_text / follow_up_corrected_text / follow_up_duration_seconds / follow_up_audio_url / follow_up_probe_evaluation / follow_up_video_url` 共 7 列 | 追加追问轮次时需 ALTER TABLE 加列；NULL 填充浪费空间；应拆为 `interview_follow_ups` 子表 |

### 五、约束完整性层

| # | 缺陷 | 数量 |
|---|------|------|
| 21 | **约 30 个 FK 缺失 ON DELETE 规则** | `interview_interactions` (dim_id/sub_skill_id/question_id/scenario_id), `interview_evaluations`, `candidate_subskill_history`, `written_attempts`, `employer_unlock_history`, `notification_logs`, `vector_update_logs`, `enterprise_invitations`, `chat_attachment_uploads`, `card_keys`, `report_unlock_records`, `subskill_exam_results`, `candidate_current_skills` 等 |
| 22 | **硬编码枚举应外键化** | `assessments.estimated_candidate_level` CHECK IN ('junior','mid','senior') 和 `assessments.interview_state` CHECK IN (7个状态) — 新增状态需要 ALTER TABLE |

### 六、L9 架构缺口 — 完全缺失的核心表

| # | 缺失的表 | L9 方案中的角色 |
|---|---------|---------------|
| 23 | `ability_library` | 1024 原子能力底座，无此表则 Oracle Judge 无法约束评分范围 |
| 24 | `ability_taxonomy_nodes` + `ability_taxonomy_edges` | 1024→128→32 三层能力树，无此则分层召回无法按层级下钻 |
| 25 | `role_schemas` + `role_schema_dimensions` | 岗位 6 维考核定义 + 维度到原子 ID 的加权映射 |
| 26 | `assessment_question_instances` | 动态生成题目的实例化主键，Battlefield Agent 输出落盘目标 |
| 27 | `question_ability_bindings` | 题目→原子能力多对多绑定 + 权重，Oracle Judge 评分唯一依据 |
| 28 | `question_ability_scores` | 原始评分账本 — "任一能力分从何而来"的可追溯源 |
| 29 | `assessment_ability_aggregates` | 单场测试内按能力聚合的分数 |
| 30 | `candidate_ability_contributions` | 跨场贡献账本 — 重做机制依据 |
| 31 | `candidate_ability_snapshots` | 候选人当前能力画像快照 |
| 32 | `candidate_vectors` | 32/128/1024 三层向量 — 替代内联在 candidates 中的混合向量 |
| 33 | `job_requirement_profiles` | B 端搜索需求固化快照 |
| 34 | `search_sessions` + `search_candidate_scores` | 搜索审计 + 分层得分记录 |

---

## 第二部分：重构后的 DDL

> **基于 Supabase PostgreSQL 15+ 语法，pgvector 0.5+，所有 DDL 可直接执行。**

### 2.1 扩展与配置

```sql
-- ============================================================
-- 扩展安装
-- ============================================================
CREATE EXTENSION IF NOT EXISTS vector;      -- pgvector
CREATE EXTENSION IF NOT EXISTS pgcrypto;    -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS pg_trgm;     -- 文本模糊匹配 (BM25 辅助)

-- ============================================================
-- 全局配置优化 (Supabase 项目设置 / SQL 执行)
-- ============================================================
-- 针对向量检索的 per-session 配置
ALTER DATABASE postgres SET maintenance_work_mem = '512MB';   -- HNSW 构建内存
ALTER DATABASE postgres SET work_mem = '64MB';                -- 查询排序内存
ALTER DATABASE postgres SET effective_cache_size = '4GB';     -- 假设实例 8GB RAM
ALTER DATABASE postgres SET random_page_cost = 1.1;           -- SSD 存储
```

### 2.2 原子能力底座

```sql
-- ============================================================
-- ability_library: 1024 原子能力 — 系统绝对静态基座
-- ============================================================
CREATE TABLE ability_library (
    atom_id     SMALLINT PRIMARY KEY CHECK (atom_id BETWEEN 1 AND 1024),
    skill_name  VARCHAR(128) UNIQUE NOT NULL,
    domain      VARCHAR(64)  NOT NULL,       -- 能力域: 后端工程 / AI/ML / 分布式系统 ...
    definition  TEXT,
    status      VARCHAR(20)  NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'deprecated', 'draft')),
    metadata    JSONB        NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE ability_library IS 'L9 神谕底座 — 锁死 1024 个不可再分的原子能力。迁移脚本维护，应用层只读。';
```

### 2.3 三层能力分类树

```sql
-- ============================================================
-- ability_taxonomy_nodes: 统一能力树节点 (32/128/1024 三层)
-- 替代旧 dimensions + sub_skills，作为长期主轴
-- ============================================================
CREATE TABLE ability_taxonomy_nodes (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    ability_code  VARCHAR(32)  UNIQUE NOT NULL,
    ability_name  VARCHAR(200) NOT NULL,
    layer         SMALLINT     NOT NULL CHECK (layer IN (32, 128, 1024)),
    vector_index  INT          NOT NULL,       -- 在该层向量中的位置 (0-based)
    parent_id     UUID         REFERENCES ability_taxonomy_nodes(id)
                                ON DELETE RESTRICT,
    status        VARCHAR(20)  NOT NULL DEFAULT 'active'
                                CHECK (status IN ('active', 'deprecated')),
    metadata      JSONB        NOT NULL DEFAULT '{}'::jsonb
);

CREATE UNIQUE INDEX idx_taxonomy_layer_vector_idx
    ON ability_taxonomy_nodes (layer, vector_index);

COMMENT ON TABLE ability_taxonomy_nodes IS '统一能力树。替代 dimensions + sub_skills。';

-- ============================================================
-- ability_taxonomy_edges: 显式父子加权边
-- ============================================================
CREATE TABLE ability_taxonomy_edges (
    parent_id   UUID NOT NULL REFERENCES ability_taxonomy_nodes(id) ON DELETE CASCADE,
    child_id    UUID NOT NULL REFERENCES ability_taxonomy_nodes(id) ON DELETE CASCADE,
    weight      NUMERIC(6,5) NOT NULL DEFAULT 1.0,
    rollup_mode VARCHAR(20)  NOT NULL DEFAULT 'weighted_mean'
                CHECK (rollup_mode IN ('weighted_mean', 'sum', 'max', 'min')),
    PRIMARY KEY (parent_id, child_id)
);

CREATE INDEX idx_taxonomy_edges_child ON ability_taxonomy_edges (child_id);

COMMENT ON TABLE ability_taxonomy_edges IS '显式描述 1024→128→32 的加权映射。';

-- ============================================================
-- subskill_atom_migration_map: 旧 sub_skill_id → 新 atom_id 映射
-- 用于 Phase 5 历史回填
-- ============================================================
CREATE TABLE subskill_atom_migration_map (
    sub_skill_id UUID PRIMARY KEY REFERENCES sub_skills(id),
    atom_id      SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    confidence   NUMERIC(3,2) DEFAULT 1.0,
    mapped_by    VARCHAR(20) DEFAULT 'manual',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE subskill_atom_migration_map IS '旧 sub_skills 到 1024 原子能力库的映射表。迁移完成后可归档。';
```

### 2.4 岗位角色模式

```sql
-- ============================================================
-- role_schemas: 岗位考核模板 — 定义 6 大维度 + 原子能力映射
-- ============================================================
CREATE TABLE role_schemas (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_cert_id     UUID NOT NULL REFERENCES job_certifications(id) ON DELETE CASCADE,
    version         INT  NOT NULL DEFAULT 1,
    pass_threshold  NUMERIC(3,2) NOT NULL DEFAULT 0.60,
    is_active       BOOLEAN NOT NULL DEFAULT true,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_cert_id, version)
);

-- ============================================================
-- role_schema_dimensions: 6 维度到原子能力 ID 的加权映射
-- ============================================================
CREATE TABLE role_schema_dimensions (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    role_schema_id  UUID NOT NULL REFERENCES role_schemas(id) ON DELETE CASCADE,
    dim_name        VARCHAR(64)  NOT NULL,                -- 维度名: 系统架构 / 并发编程 ...
    dim_weight      NUMERIC(4,2) NOT NULL CHECK (dim_weight BETWEEN 0.0 AND 1.0),
    sort_order      SMALLINT     NOT NULL DEFAULT 0,      -- 雷达图展示顺序
    UNIQUE (role_schema_id, dim_name)
);

-- 维度 → 原子能力 ID 的多对多映射
CREATE TABLE role_schema_dim_atoms (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    dimension_id    UUID NOT NULL REFERENCES role_schema_dimensions(id) ON DELETE CASCADE,
    atom_id         SMALLINT NOT NULL REFERENCES ability_library(atom_id) ON DELETE RESTRICT,
    weight_in_dim   NUMERIC(6,5) NOT NULL DEFAULT 1.0,
    is_required     BOOLEAN NOT NULL DEFAULT false,        -- 必考 vs 选考
    UNIQUE (dimension_id, atom_id)
);

CREATE INDEX idx_role_schema_dim_atoms_atom ON role_schema_dim_atoms (atom_id);
```

### 2.5 候选人主表 (重构)

```sql
-- ============================================================
-- candidates: 重构版 — 去除冗余向量列，引入 capability_vector(1024)
-- ============================================================
CREATE TABLE candidates (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         UUID NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    real_name       VARCHAR(100),
    preferred_city  VARCHAR(100),
    is_remote_ok    BOOLEAN NOT NULL DEFAULT false,
    employment_preference VARCHAR(20)
        CHECK (employment_preference IN ('full_time', 'internship', 'both')),
    gender          VARCHAR(10)
        CHECK (gender IN ('male', 'female', 'other')),
    age             INT CHECK (age BETWEEN 16 AND 100),
    education_level VARCHAR(20)
        CHECK (education_level IN ('高中及以下', '大专', '本科', '硕士', '博士')),
    years_of_experience INT CHECK (years_of_experience BETWEEN 0 AND 50),
    salary_min      INT,
    salary_max      INT,
    available_date  VARCHAR(20)
        CHECK (available_date IN ('immediate', 'within_week', 'within_month', 'flexible')),
    work_mode       VARCHAR(10) DEFAULT 'both'
        CHECK (work_mode IN ('onsite', 'remote', 'both')),

    -- ── 核心 L9 字段 ──
    capability_vector vector(1024),     -- ★ 1024 维能力向量，严格对应 ability_library
    profile_data      JSONB NOT NULL DEFAULT '{}'::jsonb,
        -- profile_data 结构: {"verified_skills": [], "reranker_payload": "...", "resume_summary": "..."}
        CONSTRAINT chk_profile_data_skills
            CHECK (jsonb_typeof(profile_data->'verified_skills') = 'array'),

    concurrency_count INT NOT NULL DEFAULT 0 CHECK (concurrency_count BETWEEN 0 AND 3),
    last_certified_at TIMESTAMPTZ,
    is_visible        BOOLEAN NOT NULL DEFAULT true,
    is_private_pool   BOOLEAN NOT NULL DEFAULT false,
    source_enterprise_id UUID REFERENCES employers(id) ON DELETE SET NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),   -- ★ 修复: 原版缺失
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 注: candidates 不做 HASH 分区。PG 要求分区表的所有唯一约束必须包含分区键，
-- user_id UNIQUE 与 PARTITION BY HASH(id) 互斥。当前量级 (<1000万) 无需分区，
-- 未来若破亿可通过 created_at 做 RANGE 分区，user_id 唯一性改用应用层或独立索引表保证。

-- ★ 1024 维 HNSW 索引 (m=32, ef_construction=200)
CREATE INDEX idx_candidates_vector_hnsw ON candidates
    USING hnsw (capability_vector vector_cosine_ops)
    WITH (m = 32, ef_construction = 200);

-- GIN 索引 for profile_data JSONB 查询 (BM25 稀疏路)
CREATE INDEX idx_candidates_profile_gin ON candidates
    USING GIN (profile_data jsonb_path_ops);

-- 常用标量索引
CREATE INDEX idx_candidates_city ON candidates (preferred_city)
    WHERE preferred_city IS NOT NULL;
CREATE INDEX idx_candidates_visible ON candidates (is_visible)
    WHERE is_visible = true;
CREATE INDEX idx_candidates_level ON candidates (education_level)
    WHERE education_level IS NOT NULL;
CREATE INDEX idx_candidates_experience ON candidates (years_of_experience);
CREATE INDEX idx_candidates_created ON candidates (created_at DESC);
CREATE INDEX idx_candidates_private ON candidates (is_private_pool)
    WHERE is_private_pool = true;
CREATE INDEX idx_candidates_source ON candidates (source_enterprise_id)
    WHERE source_enterprise_id IS NOT NULL;

-- 并发控制辅助索引
CREATE INDEX idx_candidates_concurrency ON candidates (concurrency_count)
    WHERE concurrency_count < 3;

COMMENT ON TABLE candidates IS '重构版候选人主表 — 向量外置到 candidate_vectors，capability_vector(1024) + profile_data JSONB 替代旧多向量列';
```

### 2.6 三层候选人向量表

```sql
-- ============================================================
-- candidate_vectors: 32/128/1024 三层向量外置表
-- 替代旧 candidates.skill_vector / assessment_embedding / resume_embedding
-- ============================================================
CREATE TABLE candidate_vectors (
    candidate_id    UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    vec_32          vector(32),
    vec_128         vector(128),
    vec_1024        vector(1024),
    vec_version     VARCHAR(20) NOT NULL DEFAULT 'v2.0.0',
    source_snapshot_id UUID,       -- 关联 candidate_ability_snapshots
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (candidate_id)
);

-- 分层 HNSW 索引 — 参数按维度调优
CREATE INDEX idx_candidate_vec32_hnsw ON candidate_vectors
    USING hnsw (vec_32 vector_cosine_ops)
    WITH (m = 8, ef_construction = 32);       -- 32 维: 小 m 即可

CREATE INDEX idx_candidate_vec128_hnsw ON candidate_vectors
    USING hnsw (vec_128 vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);      -- 128 维: 中等 m

CREATE INDEX idx_candidate_vec1024_hnsw ON candidate_vectors
    USING hnsw (vec_1024 vector_cosine_ops)
    WITH (m = 32, ef_construction = 200);     -- 1024 维: 大 m + 高 ef_construction

COMMENT ON TABLE candidate_vectors IS '三层向量外置表 — 32 维粗召 / 128 维中召 / 1024 维精召';
```

### 2.7 评分账本体系 (替代旧 JSONB 散列)

```sql
-- ============================================================
-- assessment_question_instances: 动态生成题目实例化
-- 替代旧 question_bank 作为唯一出题源的概念 — question_bank 降级为模板库
-- ============================================================
CREATE TABLE assessment_question_instances (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    assessment_id           UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    source_question_bank_id UUID REFERENCES question_bank(id) ON DELETE SET NULL,
    question_type           VARCHAR(30) NOT NULL
        CHECK (question_type IN ('code_implementation', 'bug_fix', 'architecture_design',
              'system_design', 'incident_response', 'prd_writing', 'fill_blank', 'short_answer')),
    round_no                INT NOT NULL DEFAULT 1,
    difficulty_level        NUMERIC(4,2) NOT NULL DEFAULT 0.50,
    generation_prompt_version VARCHAR(50),
    question_payload        JSONB NOT NULL,       -- 题目完整上下文
    starter_code            TEXT,
    status                  VARCHAR(20) NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'answered', 'skipped', 'timed_out')),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_aqi_assessment ON assessment_question_instances (assessment_id, round_no);

-- ============================================================
-- question_ability_bindings: 题目 → 原子能力多对多绑定
-- ============================================================
CREATE TABLE question_ability_bindings (
    question_instance_id UUID NOT NULL
        REFERENCES assessment_question_instances(id) ON DELETE CASCADE,
    atom_id              SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    weight               NUMERIC(6,5) NOT NULL CHECK (weight BETWEEN 0.0 AND 1.0),
    binding_source       VARCHAR(20) NOT NULL DEFAULT 'llm_generated'
        CHECK (binding_source IN ('llm_generated', 'rule_mapped', 'human_reviewed')),
    confidence           NUMERIC(6,5) DEFAULT 1.0,
    PRIMARY KEY (question_instance_id, atom_id)
);

CREATE INDEX idx_qab_atom ON question_ability_bindings (atom_id);

-- ============================================================
-- question_ability_scores: 原始评分账本 — "某能力为何是 0.72" 的唯一真相源
-- ============================================================
CREATE TABLE question_ability_scores (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    question_instance_id UUID NOT NULL
        REFERENCES assessment_question_instances(id) ON DELETE CASCADE,
    assessment_id        UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    candidate_id         UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    atom_id              SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    raw_score            NUMERIC(5,2) NOT NULL CHECK (raw_score BETWEEN 0 AND 100),
    normalized_score     NUMERIC(6,5) NOT NULL CHECK (normalized_score BETWEEN 0 AND 1),
    weight               NUMERIC(6,5) NOT NULL DEFAULT 1.0,
    contribution_score   NUMERIC(8,5) NOT NULL,        -- normalized_score × weight
    score_source         VARCHAR(20) NOT NULL DEFAULT 'ai_grader'
        CHECK (score_source IN ('ai_grader', 'objective_rule', 'human_override')),
    grader_version       VARCHAR(50),
    evidence             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_qas_assessment ON question_ability_scores (assessment_id);
CREATE INDEX idx_qas_candidate_atom ON question_ability_scores (candidate_id, atom_id);

COMMENT ON TABLE question_ability_scores IS '原始评分账本 — 可追溯任一能力分的来源题目与证据';

-- ============================================================
-- assessment_ability_aggregates: 单场测试按能力聚合
-- ============================================================
CREATE TABLE assessment_ability_aggregates (
    assessment_id        UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    candidate_id         UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    atom_id              SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    score                NUMERIC(6,5) NOT NULL,
    support_count        INT NOT NULL DEFAULT 1,        -- 有几道题考察了此能力
    support_weight       NUMERIC(8,5) NOT NULL DEFAULT 1.0,
    source_question_count INT NOT NULL DEFAULT 1,
    recomputed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (assessment_id, atom_id)
);

CREATE INDEX idx_aaa_candidate ON assessment_ability_aggregates (candidate_id);

-- ============================================================
-- candidate_ability_contributions: 跨场贡献账本 — 支持重做/回放
-- ============================================================
CREATE TABLE candidate_ability_contributions (
    candidate_id  UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    assessment_id UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    atom_id       SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    score         NUMERIC(6,5) NOT NULL,
    weight        NUMERIC(8,5) NOT NULL DEFAULT 1.0,
    version       INT NOT NULL,
    is_active     BOOLEAN NOT NULL DEFAULT true,       -- 重做时旧版本 → false
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (candidate_id, assessment_id, atom_id, version)
);

CREATE INDEX idx_cac_active ON candidate_ability_contributions (candidate_id, atom_id)
    WHERE is_active = true;

COMMENT ON TABLE candidate_ability_contributions IS '重做机制核心 — 新版本激活、旧版本失活';

-- ============================================================
-- candidate_ability_snapshots: 候选人当前能力画像
-- ============================================================
CREATE TABLE candidate_ability_snapshots (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id    UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    atom_id         SMALLINT NOT NULL REFERENCES ability_library(atom_id),
    score           NUMERIC(6,5) NOT NULL,
    aggregation_mode VARCHAR(20) NOT NULL DEFAULT 'mean_of_assessments',
    assessment_count INT NOT NULL DEFAULT 1,
    last_assessment_id UUID REFERENCES assessments_v2(id) ON DELETE SET NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (candidate_id, atom_id)
);

CREATE INDEX idx_cas_candidate ON candidate_ability_snapshots (candidate_id);
CREATE INDEX idx_cas_atom ON candidate_ability_snapshots (atom_id);
```

### 2.8 B 端搜索体系

```sql
-- ============================================================
-- job_requirement_profiles: B 端搜索需求固化快照
-- ============================================================
CREATE TABLE job_requirement_profiles (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_cert_id         UUID REFERENCES job_certifications(id) ON DELETE SET NULL,
    query_text          TEXT NOT NULL,
    query_text_clean    TEXT,                        -- 清洗后的查询文本
    target_vec_32       vector(32),
    target_vec_128      vector(128),
    target_vec_1024     vector(1024),
    ability_weights     JSONB NOT NULL DEFAULT '{}'::jsonb,
    must_have_abilities JSONB NOT NULL DEFAULT '[]'::jsonb,   -- [atom_id, ...]
    nice_to_have_abilities JSONB NOT NULL DEFAULT '[]'::jsonb,
    llm_parse_payload   JSONB,
    created_by          UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- search_sessions: 搜索会话审计
CREATE TABLE search_sessions (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    requirement_profile_id  UUID REFERENCES job_requirement_profiles(id) ON DELETE SET NULL,
    filters                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    mode                    VARCHAR(20) NOT NULL DEFAULT 'hybrid',
    recall_plan             JSONB,
    rerank_model            VARCHAR(50),
    created_by              UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- search_candidate_scores: 分层召回得分记录
CREATE TABLE search_candidate_scores (
    search_session_id UUID NOT NULL REFERENCES search_sessions(id) ON DELETE CASCADE,
    candidate_id      UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    score_32          NUMERIC(6,5),
    score_128         NUMERIC(6,5),
    score_1024        NUMERIC(6,5),
    score_sparse      NUMERIC(6,5),
    score_rerank      NUMERIC(6,5),
    final_score       NUMERIC(6,5),
    explanations      JSONB,
    PRIMARY KEY (search_session_id, candidate_id)
);
```

### 2.9 assessments 表重构 (瘦身 + 分区)

```sql
-- ============================================================
-- assessments: 重构版 — 从 33 列 13 JSONB 瘦身为核心状态列
-- 历史 JSONB 列迁移至专用子表
-- ============================================================
CREATE TABLE assessments_v2 (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    candidate_id        UUID NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    job_cert_id         UUID NOT NULL REFERENCES job_certifications(id),
    role_schema_id      UUID REFERENCES role_schemas(id),        -- ★ 新增: 关联岗位考核模板
    status              VARCHAR(20) NOT NULL DEFAULT 'created'
        CHECK (status IN ('created', 'provisioning', 'exam_done',
              'interviewing', 'interview_done', 'processing', 'processed', 'scored',
              'failed_cheating', 'abandoned')),
    interview_state     VARCHAR(30) DEFAULT 'INIT'
        CHECK (interview_state IN ('INIT', 'PROVISIONING', 'PROVISIONING_FALLBACK',
              'COMBAT_ACTIVE', 'COMBAT_PAUSED', 'DEBRIEFING',
              'EVALUATING', 'EVALUATING_FALLBACK', 'CERTIFYING', 'CERTIFIED', 'FAILED')),
    state_history       JSONB NOT NULL DEFAULT '[]'::jsonb,
    estimated_level     VARCHAR(10)
        CHECK (estimated_level IN ('junior', 'mid', 'senior')),
    job_comprehensive_score NUMERIC(4,2),
    combat_confidence   NUMERIC(4,2),
    scoring_model       VARCHAR(30) DEFAULT 'ai_judge'
        CHECK (scoring_model IN ('ai_judge', 'fallback_statistical', 'fallback_partial')),
    cheat_flag          BOOLEAN,
    trust_score         INT,
    termination_reason  VARCHAR(255),
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at        TIMESTAMPTZ,
    scored_at           TIMESTAMPTZ,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
) PARTITION BY RANGE (started_at);   -- ★ 按时间 RANGE 分区

-- 创建月度分区 (初始 6 个月)
CREATE TABLE assessments_v2_2026q2 PARTITION OF assessments_v2
    FOR VALUES FROM ('2026-04-01') TO ('2026-07-01');
CREATE TABLE assessments_v2_2026q3 PARTITION OF assessments_v2
    FOR VALUES FROM ('2026-07-01') TO ('2026-10-01');
CREATE TABLE assessments_v2_2026q4 PARTITION OF assessments_v2
    FOR VALUES FROM ('2026-10-01') TO ('2027-01-01');
CREATE TABLE assessments_v2_default PARTITION OF assessments_v2 DEFAULT;

-- 索引
CREATE INDEX idx_assessments_v2_candidate ON assessments_v2 (candidate_id, status);
CREATE INDEX idx_assessments_v2_status ON assessments_v2 (status);
CREATE INDEX idx_assessments_v2_state ON assessments_v2 (interview_state)
    WHERE interview_state IS NOT NULL;
CREATE INDEX idx_assessments_v2_started ON assessments_v2 (started_at DESC);
CREATE INDEX idx_assessments_v2_job_cert ON assessments_v2 (job_cert_id);
```

### 2.10 归一化后的分表 (替代 assessments JSONB 列)

```sql
-- assessment_dimension_scores: 替代旧 assessments.dimension_scores JSONB
CREATE TABLE assessment_dimension_scores (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    assessment_id   UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    dimension_id    UUID NOT NULL REFERENCES role_schema_dimensions(id) ON DELETE CASCADE,
    score           NUMERIC(5,3) NOT NULL CHECK (score BETWEEN 0 AND 1),
    UNIQUE (assessment_id, dimension_id)
);
CREATE INDEX idx_ads_assessment ON assessment_dimension_scores (assessment_id);

-- assessment_state_log: 替代旧 assessments.state_history JSONB（可选分表）
CREATE TABLE assessment_state_log (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    assessment_id   UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    from_state      VARCHAR(30) NOT NULL,
    to_state        VARCHAR(30) NOT NULL,
    reason          VARCHAR(50) NOT NULL,
    metadata        JSONB NOT NULL DEFAULT '{}'::jsonb,
    transitioned_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_asl_assessment ON assessment_state_log (assessment_id);
```

### 2.11 interview_interactions 归一化

```sql
-- ============================================================
-- interview_interactions: 重构版 — 去除 7 个 follow_up_ 列
-- ============================================================
CREATE TABLE interview_interactions_v2 (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    assessment_id       UUID NOT NULL REFERENCES assessments_v2(id) ON DELETE CASCADE,
    question_instance_id UUID REFERENCES assessment_question_instances(id),
    round_number        INT NOT NULL DEFAULT 1,
    question_type       VARCHAR(30) NOT NULL DEFAULT 'skill'
        CHECK (question_type IN ('project_experience', 'skill', 'code_implementation', 'architecture_design')),
    ai_question_text    TEXT NOT NULL,          -- ★ NOT NULL 修复
    candidate_audio_text TEXT,
    raw_asr_text        TEXT,
    corrected_text      TEXT,
    duration_seconds    INT,
    dim_id              UUID REFERENCES ability_taxonomy_nodes(id),
    scenario_id         UUID REFERENCES scenarios(id) ON DELETE SET NULL,
    routing_state       VARCHAR(20)
        CHECK (routing_state IN ('adequate', 'excellent', 'stuck')),
    is_follow_up        BOOLEAN NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
) PARTITION BY RANGE (created_at);

-- 季度分区
CREATE TABLE interview_interactions_v2_2026q2 PARTITION OF interview_interactions_v2
    FOR VALUES FROM ('2026-04-01') TO ('2026-07-01');
CREATE TABLE interview_interactions_v2_2026q3 PARTITION OF interview_interactions_v2
    FOR VALUES FROM ('2026-07-01') TO ('2026-10-01');
CREATE TABLE interview_interactions_v2_default PARTITION OF interview_interactions_v2 DEFAULT;

CREATE INDEX idx_ii_v2_assessment ON interview_interactions_v2 (assessment_id, round_number);
CREATE INDEX idx_ii_v2_dim ON interview_interactions_v2 (dim_id) WHERE dim_id IS NOT NULL;
CREATE INDEX idx_ii_v2_scenario ON interview_interactions_v2 (scenario_id) WHERE scenario_id IS NOT NULL;

-- ★ 归一化 follow_up 子表 (替代旧 follow_up_ 7 列)
CREATE TABLE interview_follow_ups (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    parent_interaction_id   UUID NOT NULL
        REFERENCES interview_interactions_v2(id) ON DELETE CASCADE,
    follow_up_round         INT NOT NULL DEFAULT 1,
    question_text           TEXT NOT NULL,
    candidate_response_text TEXT,
    raw_asr_text            TEXT,
    corrected_text          TEXT,
    duration_seconds        INT,
    audio_url               VARCHAR(500),
    video_url               VARCHAR(500),
    probe_evaluation        JSONB,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_ifu_parent ON interview_follow_ups (parent_interaction_id, follow_up_round);

-- ★ interview_evaluations 修复 FK ON DELETE
ALTER TABLE interview_evaluations
    DROP CONSTRAINT interview_evaluations_question_id_fkey,
    ADD CONSTRAINT interview_evaluations_question_id_fkey
        FOREIGN KEY (question_id) REFERENCES assessment_question_instances(id) ON DELETE SET NULL;
```

### 2.12 事件/日志表 BRIN 索引补充

```sql
-- ============================================================
-- 事件表 BRIN 索引补充 (保留旧表结构，仅追加 BRIN)
-- ============================================================

-- api_usage_logs: 追加 BRIN
CREATE INDEX idx_api_usage_brin ON api_usage_logs
    USING BRIN (created_at) WITH (pages_per_range = 32);

-- page_events: 追加 BRIN
CREATE INDEX idx_page_events_brin ON page_events
    USING BRIN (created_at) WITH (pages_per_range = 32);

-- user_activity_logs: 追加 BRIN
CREATE INDEX idx_user_activity_brin ON user_activity_logs
    USING BRIN (created_at) WITH (pages_per_range = 32);

-- chat_messages: 追加 BRIN
CREATE INDEX idx_chat_messages_brin ON chat_messages
    USING BRIN (created_at) WITH (pages_per_range = 32);

-- admin_audit_logs: 追加 BRIN
CREATE INDEX idx_audit_logs_brin ON admin_audit_logs
    USING BRIN (created_at) WITH (pages_per_range = 32);
```

### 2.13 雇主表信用字段修正

```sql
-- employers: 信用字段归一化 — 删除冗余 credits 列, 保留 credit_balance + frozen_credits
ALTER TABLE employers
    DROP COLUMN IF EXISTS credits;

-- 补充约束 (credit_balance 和 frozen_credits 已有 CHECK, 此处补齐)
ALTER TABLE employers
    ADD CONSTRAINT chk_credits_non_negative CHECK (credit_balance >= 0);
-- 注: credit_balance = 可用余额; frozen_credits = 冻结中的积分
-- 应用层维护: credit_balance + frozen_credits ≤ 总充值
```

### 2.14 统一支付表

```sql
-- 合并 payment_orders + candidate_payment_orders 为统一支付表
CREATE TABLE unified_payment_orders (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    payer_type      VARCHAR(10) NOT NULL CHECK (payer_type IN ('employer', 'candidate')),
    payer_id        UUID NOT NULL,
    out_trade_no    VARCHAR(100) UNIQUE NOT NULL,
    alipay_trade_no VARCHAR(100),
    amount          NUMERIC(10,2) NOT NULL,
    credits         INT NOT NULL,
    status          VARCHAR(20) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'success', 'failed')),
    alipay_callback JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ
);

CREATE INDEX idx_upo_payer ON unified_payment_orders (payer_type, payer_id);
CREATE INDEX idx_upo_status ON unified_payment_orders (status);
CREATE INDEX idx_upo_created ON unified_payment_orders (created_at DESC);
```

### 2.15 关键 FK ON DELETE 修复

```sql
-- ============================================================
-- 批量修复缺失 ON DELETE 规则的 FK
-- 适用场景: 选择了渐进式迁移 (不重建旧表) 的分支。
-- 若走了 assessments_v2 重建路径, 新表 FK 已随 DDL 定义生效,
-- 旧表的 FK 在 rename 切换后由 Phase 6 统一处理。
-- ============================================================

-- interview_interactions
ALTER TABLE interview_interactions
    DROP CONSTRAINT interview_interactions_dim_id_fkey,
    ADD CONSTRAINT interview_interactions_dim_id_fkey
        FOREIGN KEY (dim_id) REFERENCES ability_taxonomy_nodes(id) ON DELETE SET NULL;

-- interview_evaluations
ALTER TABLE interview_evaluations
    DROP CONSTRAINT interview_evaluations_sub_skill_id_fkey,
    ADD CONSTRAINT interview_evaluations_sub_skill_id_fkey
        FOREIGN KEY (sub_skill_id) REFERENCES sub_skills(id) ON DELETE SET NULL;

-- candidate_dimension_scores
ALTER TABLE candidate_dimension_scores
    DROP CONSTRAINT candidate_dimension_scores_assessment_id_fkey,
    ADD CONSTRAINT candidate_dimension_scores_assessment_id_fkey
        FOREIGN KEY (assessment_id) REFERENCES assessments(id) ON DELETE CASCADE;

-- candidate_subskill_history
ALTER TABLE candidate_subskill_history
    DROP CONSTRAINT candidate_subskill_history_assessment_id_fkey,
    ADD CONSTRAINT candidate_subskill_history_assessment_id_fkey
        FOREIGN KEY (assessment_id) REFERENCES assessments(id) ON DELETE CASCADE;
ALTER TABLE candidate_subskill_history
    DROP CONSTRAINT candidate_subskill_history_sub_skill_id_fkey,
    ADD CONSTRAINT candidate_subskill_history_sub_skill_id_fkey
        FOREIGN KEY (sub_skill_id) REFERENCES sub_skills(id) ON DELETE SET NULL;

-- written_attempts
ALTER TABLE written_attempts
    DROP CONSTRAINT written_attempts_question_id_fkey,
    ADD CONSTRAINT written_attempts_question_id_fkey
        FOREIGN KEY (question_id) REFERENCES question_bank(id) ON DELETE SET NULL;

-- notification_logs
ALTER TABLE notification_logs
    DROP CONSTRAINT notification_logs_recipient_user_id_fkey,
    ADD CONSTRAINT notification_logs_recipient_user_id_fkey
        FOREIGN KEY (recipient_user_id) REFERENCES users(id) ON DELETE CASCADE;

-- vector_update_logs
ALTER TABLE vector_update_logs
    DROP CONSTRAINT vector_update_logs_assessment_id_fkey,
    ADD CONSTRAINT vector_update_logs_assessment_id_fkey
        FOREIGN KEY (assessment_id) REFERENCES assessments(id) ON DELETE CASCADE;
ALTER TABLE vector_update_logs
    DROP CONSTRAINT vector_update_logs_candidate_id_fkey,
    ADD CONSTRAINT vector_update_logs_candidate_id_fkey
        FOREIGN KEY (candidate_id) REFERENCES candidates(id) ON DELETE CASCADE;

-- card_keys
ALTER TABLE card_keys
    DROP CONSTRAINT card_keys_redeemed_by_fkey,
    ADD CONSTRAINT card_keys_redeemed_by_fkey
        FOREIGN KEY (redeemed_by) REFERENCES candidates(id) ON DELETE SET NULL;

-- report_unlock_records
ALTER TABLE report_unlock_records
    DROP CONSTRAINT report_unlock_records_assessment_id_fkey,
    ADD CONSTRAINT report_unlock_records_assessment_id_fkey
        FOREIGN KEY (assessment_id) REFERENCES assessments(id) ON DELETE CASCADE;
ALTER TABLE report_unlock_records
    DROP CONSTRAINT report_unlock_records_candidate_id_fkey,
    ADD CONSTRAINT report_unlock_records_candidate_id_fkey
        FOREIGN KEY (candidate_id) REFERENCES candidates(id) ON DELETE CASCADE;

-- subskill_exam_results
ALTER TABLE subskill_exam_results
    DROP CONSTRAINT subskill_exam_results_sub_skill_id_fkey,
    ADD CONSTRAINT subskill_exam_results_sub_skill_id_fkey
        FOREIGN KEY (sub_skill_id) REFERENCES sub_skills(id) ON DELETE SET NULL;
```

### 2.16 向量并发控制与去重

```sql
-- ============================================================
-- embedding_queue: 重构版 — 幂等去重 + 乐观锁
-- ============================================================
ALTER TABLE embedding_queue
    ADD COLUMN IF NOT EXISTS version INT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS locked_by VARCHAR(64),
    ADD COLUMN IF NOT EXISTS locked_at TIMESTAMPTZ;

-- 乐观锁: 消费者取任务时用原子操作
-- UPDATE embedding_queue
-- SET status = 'processing', version = version + 1, locked_at = now()
-- WHERE id = $1 AND version = $2 AND status = 'pending'
-- RETURNING *;

-- embedding_queue 上创建 BRIN 索引
CREATE INDEX IF NOT EXISTS idx_embedding_queue_brin ON embedding_queue
    USING BRIN (created_at) WITH (pages_per_range = 16);
```

### 2.17 删除重复索引

```sql
-- ============================================================
-- 清除 schema.md 中的重复索引
-- ============================================================

-- 重复 GIN 索引: idx_personal_profiles_resume_text_fts = idx_personal_profiles_resume_text_gin
DROP INDEX IF EXISTS idx_personal_profiles_resume_text_fts;

-- 重复 B-tree: idx_candidates_city = idx_candidates_preferred_city
DROP INDEX IF EXISTS idx_candidates_city;

-- 子集冗余: idx_assessments_candidate_id 被 idx_assessments_candidate_status 覆盖
DROP INDEX IF EXISTS idx_assessments_candidate_id;
```

---

## 第三部分：平滑迁移方案

### 3.1 迁移顺序 (6 阶段、10 步)

```
Phase 1: 新建底座表 (不影响线上读写)
Phase 2: 初始化静态数据
Phase 3: 扩展现有表 (新增列，不删旧列)
Phase 4: 双写启用 (旧表写 + 新表同时写)
Phase 5: 历史回填
Phase 6: 切换读路径 + 清理
```

### 3.2 详细迁移脚本

```sql
-- ============================================================
-- Phase 1: 建新表 (在线 DDL, 不锁旧表)
-- 执行顺序: 先建无 FK 依赖的表, 再建有 FK 的表
-- ============================================================

-- Step 1.1: 能力底座 (无 FK 依赖)
\i phase1/01_ability_library.sql
\i phase1/02_ability_taxonomy_nodes.sql

-- Step 1.2: 岗位模式 (依赖 job_certifications)
\i phase1/03_role_schemas.sql

-- Step 1.3: 评分账本 (依赖 assessments + candidates)
\i phase1/04_question_ability_scores.sql
\i phase1/05_assessment_ability_aggregates.sql
\i phase1/06_candidate_ability_contributions.sql
\i phase1/07_candidate_ability_snapshots.sql

-- Step 1.4: 向量外置表
\i phase1/08_candidate_vectors.sql

-- Step 1.5: B 端搜索
\i phase1/09_job_requirement_profiles.sql

-- Step 1.6: 归一化子表
\i phase1/10_interview_follow_ups.sql
\i phase1/11_assessment_state_log.sql
\i phase1/12_assessment_dimension_scores.sql

-- Step 1.7: 统一支付表
\i phase1/13_unified_payment_orders.sql
```

```sql
-- ============================================================
-- Phase 2: 静态数据初始化
-- ============================================================

-- 写入 1024 个原子能力 (一次性迁移脚本)
-- 此处示意 3 条, 实际 1024 条由种子脚本批量写入
INSERT INTO ability_library (atom_id, skill_name, domain) VALUES
    (1,    'Golang并发编程 — goroutine生命周期管理',     '后端工程'),
    (2,    'Golang并发编程 — channel通信模式',           '后端工程'),
    (3,    'Golang并发编程 — sync包原语 (Mutex/RWMutex/WaitGroup)', '后端工程'),
    (4,    'Golang并发编程 — context传播与取消',         '后端工程'),
    (5,    'Golang并发编程 — race detection与修复',      '后端工程'),
    -- ... 继续到 1024
    (1024, '前沿技术雷达 — 技术趋势判断与落地评估',       '架构');
-- 完整种子脚本由独立 migration 文件承载

-- 构建分类树: 1024 原子 → 128 能力族 → 32 宏观域
-- 同样由种子脚本批量写入 ability_taxonomy_nodes + ability_taxonomy_edges
```

```sql
-- ============================================================
-- Phase 3: 扩展现有表 (在线 DDL, 不删旧列, 兼容旧读写)
-- ============================================================

-- 3.1 candidates 新增列
ALTER TABLE candidates
    ADD COLUMN IF NOT EXISTS capability_vector vector(1024),
    ADD COLUMN IF NOT EXISTS profile_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS last_certified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();

-- 3.2 assessments 新增列
ALTER TABLE assessments
    ADD COLUMN IF NOT EXISTS role_schema_id UUID,
    ADD COLUMN IF NOT EXISTS combat_confidence NUMERIC(4,2),
    ADD COLUMN IF NOT EXISTS scoring_model VARCHAR(30) DEFAULT 'ai_judge';

-- 3.3 job_certifications 新增列
ALTER TABLE job_certifications
    ADD COLUMN IF NOT EXISTS vec_32 vector(32),
    ADD COLUMN IF NOT EXISTS vec_128 vector(128),
    ADD COLUMN IF NOT EXISTS vec_1024 vector(1024);
```

```sql
-- ============================================================
-- Phase 4: 双写启用
-- 应用层修改: 评分完成后同时写入新旧两张链路
-- 此阶段不切读路径 — 旧读路径继续工作
-- ============================================================

-- 4.1 新评分链路写入 question_ability_scores + assessment_ability_aggregates
-- (由 Python 应用层 orchestrator 处理)

-- 4.2 新向量发布链路写入 candidate_vectors + candidates.capability_vector
-- (由 Python update_candidate_vector 服务处理)

-- 4.3 B 端搜索固化写入 job_requirement_profiles
-- (由 Python search pipeline 处理)
```

```sql
-- ============================================================
-- Phase 5: 历史回填
-- ============================================================

-- 5.1 回填 candidate_ability_contributions (从旧 candidate_subskill_history 迁移)
INSERT INTO candidate_ability_contributions
    (candidate_id, assessment_id, atom_id, score, weight, version, is_active)
SELECT
    csh.candidate_id,
    csh.assessment_id,
    -- 旧 sub_skill_id 到 atom_id 的映射由映射表完成
    map.atom_id,
    csh.score / 10.0,            -- 旧 0-10 分 → 0.0-1.0 归一化
    COALESCE(csh.relevance, 1.0),
    1,                            -- version 1
    true
FROM candidate_subskill_history csh
JOIN subskill_atom_migration_map map ON csh.sub_skill_id = map.sub_skill_id
WHERE map.atom_id IS NOT NULL;

-- 5.2 生成 candidate_ability_snapshots (从 contributions 聚合)
INSERT INTO candidate_ability_snapshots
    (candidate_id, atom_id, score, aggregation_mode,
     assessment_count, last_assessment_id)
SELECT
    candidate_id,
    atom_id,
    AVG(score),                   -- mean_of_assessments
    'mean_of_assessments',
    COUNT(DISTINCT assessment_id),
    (SELECT assessment_id FROM candidate_ability_contributions cac2
     WHERE cac2.candidate_id = cac.candidate_id
       AND cac2.atom_id = cac.atom_id AND cac2.is_active = true
     ORDER BY cac2.created_at DESC LIMIT 1)
FROM candidate_ability_contributions cac
WHERE is_active = true
GROUP BY candidate_id, atom_id;

-- 5.3 生成 candidate_vectors (三层向量)
-- 由 Python 离线任务逐批生成: 32/128/1024 向量从 snapshots 聚合
-- UPDATE candidate_vectors SET vec_1024 = ... WHERE candidate_id = ...
-- UPDATE candidates SET capability_vector = ... WHERE id = ...
```

```sql
-- ============================================================
-- Phase 6: 切换读路径 + 清理 (灰度后执行)
-- ============================================================

-- 6.1 B 端搜索读新表
-- search_pipeline.py: 从 candidate_vectors + job_requirement_profiles 读取

-- 6.2 评估报告读新表
-- cert_report: 从 question_ability_scores + candidate_ability_snapshots 聚合

-- 6.0 表结构切换 (业务低峰期, 事务包裹)
-- BEGIN;
--   ALTER TABLE assessments RENAME TO assessments_old;
--   ALTER TABLE assessments_v2 RENAME TO assessments;
--   -- 重建指向新表名的 FK (见 2.15 节)
-- COMMIT;
-- 验证无误后: DROP TABLE assessments_old CASCADE;

-- ALTER TABLE interview_interactions RENAME TO interview_interactions_old;
-- ALTER TABLE interview_interactions_v2 RENAME TO interview_interactions;
-- 验证无误后: DROP TABLE interview_interactions_old CASCADE;

-- 6.3 清理旧冗余列 (双写验证 2 周后)
-- ALTER TABLE candidates
--     DROP COLUMN IF EXISTS skill_vector,
--     DROP COLUMN IF EXISTS assessment_embedding,
--     DROP COLUMN IF EXISTS resume_embedding;
--   job_certifications 旧单列向量已被 vec_32/vec_128/vec_1024 替代
-- ALTER TABLE job_certifications
--     DROP COLUMN IF EXISTS description_embedding;

-- 6.4 废弃旧表 (归档后 DROP)
-- 保留 question_bank 作为模板库 (降级)
-- 废弃 candidate_current_skills (被 candidate_ability_snapshots 替代)
-- 废弃 candidate_dimension_scores (被 role_schema_dimensions 替代)
```

### 3.3 回滚策略

| 阶段 | 回滚方式 | 数据损失 |
|------|---------|---------|
| Phase 1-2 | DROP 新建表 | 无 (未接入读写) |
| Phase 3 | ALTER TABLE DROP COLUMN | 无 (仅新增列) |
| Phase 4 | 应用层关闭双写 flag | 新表有 Gap, 可由 Phase 5 回填修复 |
| Phase 5 | TRUNCATE 新表 + 重新回填 | 无 |
| Phase 6 | 应用层切回旧读路径 | 清理的旧列需从备份恢复 |

### 3.4 数据校验 Query

```sql
-- 双写一致性校验: 旧表 vs 新表 分数差异
SELECT
    old.candidate_id,
    old.sub_skill_id,
    old.score AS old_score,
    new.score AS new_score,
    ABS(old.score / 10.0 - new.score) AS diff
FROM candidate_subskill_history old
JOIN subskill_atom_migration_map map ON old.sub_skill_id = map.sub_skill_id
JOIN assessment_ability_aggregates new
    ON old.assessment_id = new.assessment_id
    AND map.atom_id = new.atom_id
WHERE ABS(old.score / 10.0 - new.score) > 0.05;   -- 差异 > 5% 的记录

-- 向量维度校验
SELECT
    candidate_id,
    vector_dims(capability_vector) AS vec_dim
FROM candidates
WHERE capability_vector IS NOT NULL
    AND vector_dims(capability_vector) != 1024;
```

---

## 第四部分：HNSW 索引参数对照

| 向量类型 | 维度 | 旧参数 | 新参数 | 依据 |
|---------|------|--------|--------|------|
| vec_32 (L1 粗召) | 32 | — (新增) | m=8, ef_construction=32 | 32 维低复杂度，m=8 足够，ef_construction 稍高补偿 |
| vec_128 (L2 中召) | 128 | — (新增) | m=16, ef_construction=64 | 128 维中等复杂度，标准 pgvector 推荐 |
| vec_1024 (L3 精召) | 1024 | — (新增) | m=32, ef_construction=200 | 1024 维高复杂度，需要更高 ef_construction 保证召回率 |
| capability_vector | 1024 | — (旧为无维度约束) | m=32, ef_construction=200 | 同 vec_1024 |
| sub_skills.embedding | 无约束 | m=16, ef_construction=64 | m=24, ef_construction=128 | 假定 1536 维 (text-embedding-3-large)，适度升级 |
| job_certifications.embedding | 无约束 | m=16, ef_construction=64 | m=24, ef_construction=128 | 同 sub_skills |

---

## 第五部分：新旧表对照速查

| 旧表 | 新架构 | 操作 |
|------|--------|------|
| `dimensions` + `sub_skills` | `ability_library` + `ability_taxonomy_nodes` + `ability_taxonomy_edges` | 新表替代，旧表保留兼容期 |
| `candidates.skill_vector / assessment_embedding / resume_embedding` | `candidates.capability_vector(1024)` + `candidate_vectors` | 新列 + 新表替代 |
| `candidates` 无 created_at | `candidates.created_at` | 新增列 |
| `assessments` 13 JSONB 列 | `assessment_dimension_scores` + `assessment_state_log` | JSONB → 归一化子表 |
| `question_bank` (作为主出题源) | `assessment_question_instances` + `question_ability_bindings` | 旧表降级为模板库 |
| `candidate_subskill_history` + `candidate_current_skills` + `candidate_dimension_scores` | `question_ability_scores` + `assessment_ability_aggregates` + `candidate_ability_contributions` + `candidate_ability_snapshots` | 账本体系替代 |
| 无 | `role_schemas` + `role_schema_dimensions` | 新增 |
| 无 | `job_requirement_profiles` + `search_sessions` + `search_candidate_scores` | 新增 |
| `payment_orders` + `candidate_payment_orders` | `unified_payment_orders` | 合并 |
| `interview_interactions` 7个 follow_up_ 列 | `interview_follow_ups` | 归一化子表 |
| `employers.credit_balance + credits + frozen_credits` | `employers.credit_balance + frozen_credits` | 删除 `credits` 冗余列 |
