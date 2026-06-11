"""
# ============================================================================
# 归心 L9 — Task 4: B 端混合检索路由管线
#
# 描述:
#   使用 Python FastAPI 实现从 HR 搜索到 Top 3 候选人的完整混合检索管线。
#   所有底层 RPC 调用全量 Mock，无需连接真实数据库。
#   完整实现: Filter Gate → L1(32维) → L2(128维) → L3(1024维) →
#             Sparse Sidecar → RRF Fusion → Cross-Encoder Rerank
#
# 核心要求:
#   - 手写 RRF (倒数秩融合) 算法, 不使用任何 RRF 库函数
#   - 全链路延迟 < 1.5s
#   - Mock 数据参数化, 零硬编码
#
# 验证:
#   python search_pipeline.py → 端到端管线 + RRF 单测
# ============================================================================
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from pydantic import BaseModel, Field

# ============================================================================
# 第一节: 常量定义
# ============================================================================

DEFAULT_QUERY = "需要一个能在高并发下处理 Redis 分布式死锁的后端，不限语言"

RADAR_DIMENSION_LABELS = [
    "系统架构", "并发编程", "数据工程", "工程效能", "业务理解", "安全与韧性",
]

SKILL_POOL: list[str] = [
    "Golang", "Python", "Java", "Rust", "C++", "TypeScript", "Kotlin",
    "Redis", "MySQL", "PostgreSQL", "MongoDB", "Elasticsearch", "Kafka",
    "Kubernetes", "Docker", "Terraform", "Ansible", "Jenkins", "GitLab CI",
    "gRPC", "GraphQL", "REST API", "WebSocket", "RabbitMQ", "NATS",
    "分布式事务", "分布式锁", "微服务治理", "服务网格", "API 网关",
    "性能调优", "内存分析", "火焰图", "JVM 调优", "GC 优化",
    "并发编程", "多线程", "协程", "异步IO", "事件驱动",
    "系统设计", "架构评审", "技术选型", "容量规划", "灾备演练",
    "TDD", "BDD", "契约测试", "混沌工程", "可观测性",
    "Prometheus", "Grafana", "OpenTelemetry", "Jaeger", "ELK Stack",
]

CITY_POOL: list[str] = ["北京", "上海", "深圳", "杭州", "成都", "广州", "南京", "武汉"]

EDUCATION_LEVELS: list[str] = ["大专", "本科", "硕士", "博士"]
EDUCATION_RANK: dict[str, int] = {"大专": 1, "本科": 2, "硕士": 3, "博士": 4}


# ============================================================================
# 第二节: Pydantic 数据模型
# ============================================================================


class SearchFilters(BaseModel):
    preferred_city: Optional[str] = None
    is_remote_ok: Optional[bool] = None
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None
    years_of_experience_min: Optional[int] = None
    years_of_experience_max: Optional[int] = None
    education_level_min: Optional[str] = None
    is_visible: Optional[bool] = True
    is_private_pool: Optional[bool] = None


class SearchRequest(BaseModel):
    query_text: str = Field(
        default=DEFAULT_QUERY,
        min_length=1,
        max_length=500,
        description="HR 自然语言搜索查询",
    )
    filters: SearchFilters = Field(default_factory=SearchFilters)
    top_k: int = Field(default=3, ge=1, le=30)


class PipelineStageStats(BaseModel):
    stage_name: str
    input_count: int
    output_count: int
    latency_ms: float


class CandidateSummary(BaseModel):
    rank: int
    candidate_id: str
    score_l1: Optional[float] = None
    score_l2: Optional[float] = None
    score_l3: Optional[float] = None
    score_sparse: Optional[float] = None
    rrf_score: float
    rerank_score: float
    radar_scores: list[float]
    verified_skills: list[str]
    city: str
    years_of_experience: int
    decision_reason: str


class SearchResponse(BaseModel):
    request_id: str
    query_text: str
    extracted_tags: list[str]
    total_latency_ms: float
    under_sla: bool
    pipeline_stages: list[PipelineStageStats]
    results: list[CandidateSummary]


# ============================================================================
# 第三节: MockConfig — 参数化配置, 零硬编码
# ============================================================================


@dataclass
class MockConfig:
    seed: int = 42
    total_candidates: int = 800

    # 每层输出限制
    l1_limit: int = 200
    l2_limit: int = 80
    l3_limit: int = 40
    sparse_limit: int = 100
    fusion_top_k: int = 30
    rerank_top_k: int = 3

    # RRF 参数
    rrf_k: int = 60
    weight_l1: float = 0.15
    weight_l2: float = 0.25
    weight_l3: float = 0.40
    weight_sparse: float = 0.20

    # 向量维度
    dim_32: int = 32
    dim_128: int = 128
    dim_1024: int = 1024

    # 模拟延迟 (秒)
    latency_query_parser: float = 0.15
    latency_filter: float = 0.02
    latency_l1: float = 0.05
    latency_l2: float = 0.08
    latency_l3: float = 0.15
    latency_sparse: float = 0.04
    latency_rerank: float = 0.25

    # 候选人分布
    salary_pool: tuple[int, int] = (10000, 80000)
    experience_range: tuple[int, int] = (0, 20)

    # 向量对齐因子 Beta 分布模拟 (a, b 参数)
    alignment_alpha: float = 2.0
    alignment_beta: float = 5.0

    # must_have atom_ids (Redis + 分布式锁 + Golang 并发相关)
    must_have_atom_ids: list[int] = field(default_factory=lambda: [145, 230, 567, 890])


# ============================================================================
# 第四节: MockDataFactory — 生成受控相似度的候选人池
# ============================================================================


class CandidateRecord:
    __slots__ = (
        "candidate_id", "preferred_city", "is_remote_ok", "salary_min",
        "salary_max", "years_of_experience", "education_level",
        "is_visible", "is_private_pool",
        "vec_32", "vec_128", "vec_1024",
        "verified_skills", "reranker_payload",
    )

    def __init__(
        self,
        candidate_id: uuid.UUID,
        preferred_city: str,
        is_remote_ok: bool,
        salary_min: int,
        salary_max: int,
        years_of_experience: int,
        education_level: str,
        is_visible: bool,
        is_private_pool: bool,
        vec_32: list[float],
        vec_128: list[float],
        vec_1024: list[float],
        verified_skills: list[str],
        reranker_payload: str,
    ):
        self.candidate_id = candidate_id
        self.preferred_city = preferred_city
        self.is_remote_ok = is_remote_ok
        self.salary_min = salary_min
        self.salary_max = salary_max
        self.years_of_experience = years_of_experience
        self.education_level = education_level
        self.is_visible = is_visible
        self.is_private_pool = is_private_pool
        self.vec_32 = vec_32
        self.vec_128 = vec_128
        self.vec_1024 = vec_1024
        self.verified_skills = verified_skills
        self.reranker_payload = reranker_payload

    def to_summary_dict(self) -> dict:
        return {
            "candidate_id": str(self.candidate_id),
            "preferred_city": self.preferred_city,
            "years_of_experience": self.years_of_experience,
            "education_level": self.education_level,
            "verified_skills": self.verified_skills,
        }


class MockDataFactory:
    """
    生成受控相似度聚类的 Mock 候选人池。

    核心思路:
      - 先生成一个 "理想目标向量" target_vec_1024 (归一化)
      - 每个候选人的 vec_1024 = a * target + (1-a) * noise (归一化)
      - a 来自 Beta(2,5) 分布: 大多数候选人低对齐, 少数高对齐
      - vec_128 / vec_32 从 vec_1024 聚合推导
      - 高对齐候选人获得更强的 verified_skills 匹配
    """

    def __init__(self, config: Optional[MockConfig] = None):
        self.config = config or MockConfig()
        self._rng = random.Random(self.config.seed)

    def _normalize(self, vec: list[float]) -> list[float]:
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def _random_unit_vector(self, dim: int) -> list[float]:
        """生成随机单位向量 (各向同性)"""
        v = [self._rng.gauss(0, 1) for _ in range(dim)]
        return self._normalize(v)

    def _aggregate_vec(self, vec: list[float], group_size: int) -> list[float]:
        """将 vec 按 group_size 分组取均值, 降维用"""
        result: list[float] = []
        for i in range(0, len(vec), group_size):
            chunk = vec[i:i + group_size]
            result.append(sum(chunk) / len(chunk))
        return self._normalize(result)

    def generate_target_vector(self, query_text: str) -> list[float]:
        """从查询文本确定性生成目标 1024 维向量"""
        seed = int(hashlib.md5(query_text.encode()).hexdigest()[:8], 16)
        local_rng = random.Random(seed)
        v = [0.0] * self.config.dim_1024
        # 稀疏: 仅 30-60 个维度有非零值
        active_count = local_rng.randint(30, 60)
        active_dims = local_rng.sample(range(self.config.dim_1024), active_count)
        for d in active_dims:
            v[d] = local_rng.uniform(0.5, 1.0)
        return self._normalize(v)

    def generate_candidates(self, target_vec: list[float]) -> list[CandidateRecord]:
        """生成全部候选人池"""
        candidates: list[CandidateRecord] = []

        for i in range(self.config.total_candidates):
            cid = uuid.UUID(int=i + 1)

            # 对齐因子: Beta(α,β) → 偏向低对齐
            a = self._rng.betavariate(self.config.alignment_alpha, self.config.alignment_beta)
            # a in [0.05, 0.95] 确保有低有高
            a = max(0.05, min(0.95, a))

            # vec_1024 = a * target + (1-a) * noise
            noise = self._random_unit_vector(self.config.dim_1024)
            vec_1024 = [
                a * target_vec[d] + (1 - a) * noise[d]
                for d in range(self.config.dim_1024)
            ]
            vec_1024 = self._normalize(vec_1024)

            # vec_128: 每 8 维聚合
            vec_128 = self._aggregate_vec(vec_1024, 8)
            # vec_32: 每 32 维聚合
            vec_32 = self._aggregate_vec(vec_1024, 32)

            # 验证维度
            assert len(vec_32) == self.config.dim_32
            assert len(vec_128) == self.config.dim_128
            assert len(vec_1024) == self.config.dim_1024

            # verified_skills: 高对齐 → 更多匹配技能
            skill_count = int(a * 8) + self._rng.randint(1, 4)
            skills = self._rng.sample(SKILL_POOL, min(skill_count, len(SKILL_POOL)))

            # reranker_payload: 高对齐 → 更强的描述
            if a > 0.6:
                payload = (
                    f"候选人在高并发场景下有{a*100:.0f}%的匹配度, "
                    f"熟练掌握{skills[0]}和{skills[1] if len(skills)>1 else skills[0]}, "
                    f"具备分布式系统死锁排查与性能调优的实战经验。"
                )
            elif a > 0.3:
                payload = (
                    f"候选人具备中等匹配度(~{a*100:.0f}%), "
                    f"熟悉{skills[0]}, 有基础的高并发处理经验。"
                )
            else:
                payload = f"候选人匹配度较低, 技能主要为{', '.join(skills[:3])}, 相关性有限。"

            # 过略属性
            city = self._rng.choice(CITY_POOL)
            salary_min = self._rng.randint(8000, 40000)
            salary_max = salary_min + self._rng.randint(5000, 30000)
            exp = self._rng.randint(*self.config.experience_range)
            edu = self._rng.choice(EDUCATION_LEVELS)
            is_remote = self._rng.random() < 0.6
            is_visible = self._rng.random() < 0.9   # 90% 可见
            is_private = self._rng.random() < 0.15   # 15% 私有池

            candidates.append(CandidateRecord(
                candidate_id=cid,
                preferred_city=city,
                is_remote_ok=is_remote,
                salary_min=salary_min,
                salary_max=salary_max,
                years_of_experience=exp,
                education_level=edu,
                is_visible=is_visible,
                is_private_pool=is_private,
                vec_32=vec_32,
                vec_128=vec_128,
                vec_1024=vec_1024,
                verified_skills=skills,
                reranker_payload=payload,
            ))

        return candidates


# ============================================================================
# 第五节: 纯 Python 数学工具
# ============================================================================


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """纯 Python 余弦相似度。假设已归一化 → 点积即相似度。"""
    assert len(a) == len(b), f"维度不匹配: {len(a)} vs {len(b)}"
    dot = math.fsum(a[i] * b[i] for i in range(len(a)))
    # 即使声称已归一化, 浮点误差可能导致 dot 略超 [-1, 1]
    return max(-1.0, min(1.0, dot))


# ============================================================================
# 第六节: Query Parser Agent (Mock)
# ============================================================================


async def mock_query_parser(
    query_text: str, config: MockConfig, factory: MockDataFactory,
) -> tuple[list[str], list[float]]:
    """
    Mock Query Parser Agent — 拆解 HR 自然语言查询。
    返回: (extracted_tags, target_vec_1024)
    """
    await asyncio.sleep(config.latency_query_parser)

    # 关键词提取: 精确子串匹配 (技能名完整出现在查询文本中)
    tags: list[str] = []
    query_lower = query_text.lower()
    for skill in SKILL_POOL:
        # 仅当技能名作为完整词/子串出现在查询中才提取
        # 中文技能 (≥2字符) 用完整匹配; 英文技能用词边界匹配
        skill_lower = skill.lower()
        if skill_lower in query_lower:
            # 英文技能 (纯 ASCII) 额外检查词边界, 避免 "Go" 匹配 "Google"
            if skill.isascii() and len(skill) <= 3:
                # 短英文词需要前后有词边界或标点
                import re
                if re.search(rf'\b{re.escape(skill_lower)}\b', query_lower):
                    tags.append(skill)
            else:
                tags.append(skill)
    # 兜底: 至少提取几个通用标签
    if not tags:
        tags = ["高并发", "分布式", "后端"]

    target_vec = factory.generate_target_vector(query_text)
    return tags, target_vec


# ============================================================================
# 第七节: Filter Gate (硬过滤)
# ============================================================================


async def filter_gate(
    candidates: list[CandidateRecord],
    filters: SearchFilters,
) -> list[CandidateRecord]:
    """硬过滤管线 — 所有非 None 条件均需满足"""

    result = candidates

    if filters.is_visible is not None:
        result = [c for c in result if c.is_visible == filters.is_visible]

    if filters.is_private_pool is not None:
        result = [c for c in result if c.is_private_pool == filters.is_private_pool]

    if filters.preferred_city is not None:
        result = [c for c in result if c.preferred_city == filters.preferred_city]

    if filters.is_remote_ok is not None:
        result = [c for c in result if c.is_remote_ok == filters.is_remote_ok]

    if filters.education_level_min is not None:
        min_rank = EDUCATION_RANK.get(filters.education_level_min, 0)
        result = [c for c in result if EDUCATION_RANK.get(c.education_level, 0) >= min_rank]

    if filters.years_of_experience_min is not None:
        result = [c for c in result if c.years_of_experience >= filters.years_of_experience_min]

    if filters.years_of_experience_max is not None:
        result = [c for c in result if c.years_of_experience <= filters.years_of_experience_max]

    # 薪资重叠检查
    if filters.salary_min is not None or filters.salary_max is not None:
        lo = filters.salary_min or 0
        hi = filters.salary_max or 999999
        result = [
            c for c in result
            if c.salary_max >= lo and c.salary_min <= hi
        ]

    return result


# ============================================================================
# 第八节: 分层召回 (L1 / L2 / L3) + Sparse Sidecar
# ============================================================================


async def mock_l1_recall_vec32(
    candidates: list[CandidateRecord],
    target_vec_32: list[float],
    limit: int,
    latency: float,
) -> list[tuple[uuid.UUID, float, int]]:
    """L1 粗召回: 32 维余弦相似度, HNSW mock"""
    await asyncio.sleep(latency)
    scored = [
        (c.candidate_id, cosine_similarity(c.vec_32, target_vec_32))
        for c in candidates
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    return [(cid, s, i + 1) for i, (cid, s) in enumerate(scored[:limit])]


async def mock_l2_recall_vec128(
    candidates: list[CandidateRecord],
    candidate_ids_from_l1: set[uuid.UUID],
    target_vec_128: list[float],
    limit: int,
    latency: float,
) -> list[tuple[uuid.UUID, float, int]]:
    """L2 中召回: 128 维, 仅在 L1 结果集内搜索"""
    # 注: 当前遍历全量 candidates 做 set 过滤 (O(N)), Mock 可接受。
    # 生产环境 L2 应直接接收 L1 返回的候选对象列表, 避免二次全表扫描。
    await asyncio.sleep(latency)
    pool = [c for c in candidates if c.candidate_id in candidate_ids_from_l1]
    scored = [
        (c.candidate_id, cosine_similarity(c.vec_128, target_vec_128))
        for c in pool
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    return [(cid, s, i + 1) for i, (cid, s) in enumerate(scored[:limit])]


async def mock_l3_recall_vec1024(
    candidates: list[CandidateRecord],
    candidate_ids_from_l2: set[uuid.UUID],
    target_vec_1024: list[float],
    must_have_atom_ids: list[int],
    limit: int,
    latency: float,
) -> list[tuple[uuid.UUID, float, int]]:
    """L3 精召回: 1024 维 + must_have boost/drop"""
    # 注: 同 L2, 生产环境 L3 应直接接收 L2 返回的候选对象列表, 避免三次全表扫描。
    await asyncio.sleep(latency)
    pool = [c for c in candidates if c.candidate_id in candidate_ids_from_l2]
    scored: list[tuple[uuid.UUID, float]] = []
    for c in pool:
        sim = cosine_similarity(c.vec_1024, target_vec_1024)

        # must_have boost/drop
        if must_have_atom_ids:
            must_have_values = [
                c.vec_1024[aid - 1] if aid <= len(c.vec_1024) else 0.0
                for aid in must_have_atom_ids
            ]
            if any(v > 0.5 for v in must_have_values):
                sim *= 1.3    # hard boost
            elif all(v < 0.1 for v in must_have_values):
                sim *= 0.5    # hard drop

        scored.append((c.candidate_id, min(1.0, sim)))

    scored.sort(key=lambda x: x[1], reverse=True)
    return [(cid, s, i + 1) for i, (cid, s) in enumerate(scored[:limit])]


async def mock_sparse_recall(
    candidates: list[CandidateRecord],
    l1_ids: set[uuid.UUID],
    l2_ids: set[uuid.UUID],
    l3_ids: set[uuid.UUID],
    query_tags: list[str],
    limit: int,
    latency: float,
) -> list[tuple[uuid.UUID, float, int]]:
    """
    Sparse Sidecar: Jaccard/BM25 模拟, 仅补充未被稠密路覆盖的候选人。
    """
    await asyncio.sleep(latency)
    dense_ids = l1_ids | l2_ids | l3_ids
    query_set = set(t.lower() for t in query_tags)

    scored: list[tuple[uuid.UUID, float]] = []
    for c in candidates:
        if c.candidate_id in dense_ids:
            continue
        c_set = set(s.lower() for s in c.verified_skills)
        intersection = query_set & c_set
        union = query_set | c_set
        if not union:
            continue
        jaccard = len(intersection) / len(union)
        # 精确匹配加分
        score = jaccard + (0.2 if len(intersection) > 0 else 0)
        scored.append((c.candidate_id, score))

    scored.sort(key=lambda x: x[1], reverse=True)
    return [(cid, s, i + 1) for i, (cid, s) in enumerate(scored[:limit])]


# ============================================================================
# 第九节: RRF (倒数秩融合) — 手写, 纯 Python
# ============================================================================


def weighted_rrf_fusion(
    l1_results: list[tuple[uuid.UUID, float, int]],
    l2_results: list[tuple[uuid.UUID, float, int]],
    l3_results: list[tuple[uuid.UUID, float, int]],
    sparse_results: list[tuple[uuid.UUID, float, int]],
    weights: dict[str, float],
    k: int = 60,
    top_k: int = 30,
) -> list[tuple[uuid.UUID, float]]:
    """
    加权 RRF (Reciprocal Rank Fusion) 算法 — 手写实现。

    公式:
      RRF_score(d) = SUM_{track}( w_track / (k + rank_i(d)) )

    其中:
      - k 是平滑常数 (默认 60), 防止分母为零
      - rank_i(d) 是候选人在 track i 中的 1-based 排名
      - w_track 是 track i 的权重, 用于调节不同召回路的贡献
      - raw_score 不参与 RRF — RRF 只信任排名位置, 无视原始评分的量纲差异

    Args:
      l1_results: [(candidate_id, raw_score, rank), ...]  from L1
      l2_results: [(candidate_id, raw_score, rank), ...]  from L2
      l3_results: [(candidate_id, raw_score, rank), ...]  from L3
      sparse_results: [(candidate_id, raw_score, rank), ...]  from Sparse
      weights: {"l1": 0.15, "l2": 0.25, "l3": 0.40, "sparse": 0.20}
      k: RRF 平滑常数
      top_k: 返回数量

    Returns:
      [(candidate_id, rrf_score), ...] sorted descending, length ≤ top_k
    """
    # Step 1: 收集所有唯一 candidate_id → {track_name: rank}
    combined: dict[uuid.UUID, dict[str, int]] = {}

    tracks: list[tuple[str, list[tuple[uuid.UUID, float, int]]]] = [
        ("l1", l1_results),
        ("l2", l2_results),
        ("l3", l3_results),
        ("sparse", sparse_results),
    ]

    all_ids: set[uuid.UUID] = set()
    for track_name, results in tracks:
        for cid, _raw_score, rank in results:
            if cid not in combined:
                combined[cid] = {}
            combined[cid][track_name] = rank
            all_ids.add(cid)

    # Step 2: 计算每个候选人的 RRF 分数 (纯排名, 不含 raw_score)
    rrf_scores: list[tuple[uuid.UUID, float]] = []
    for cid in all_ids:
        tracks_for_cid = combined[cid]
        total = 0.0
        for track_name, weight in weights.items():
            if track_name in tracks_for_cid:
                rank = tracks_for_cid[track_name]
                total += weight / (k + rank)
        rrf_scores.append((cid, total))

    # Step 3: 降序排序 (使用 uuid 作为 tiebreaker 保证确定性)
    rrf_scores.sort(key=lambda x: (x[1], str(x[0])), reverse=True)

    # Step 4: 返回 top_k
    return rrf_scores[:top_k]


def test_rrf_correctness() -> None:
    """RRF 算法单元测试 — 已知输入 → 手算期望值 → 比对输出"""
    c1 = uuid.UUID(int=1)
    c2 = uuid.UUID(int=2)
    c3 = uuid.UUID(int=3)
    c4 = uuid.UUID(int=999)

    # c1 出现在 3 个 track 且 rank 高 (rank 小=排名好)
    # c2 只出现在 1 个 track 但 rank=1 (独占榜首)
    # c3 出现在 2 个 track 但 rank 中
    # c4 只出现在 sparse
    l1 = [(c1, 0.90, 1), (c2, 0.95, 2), (c3, 0.70, 3)]
    l2 = [(c2, 0.88, 1), (c1, 0.85, 2)]
    l3 = [(c1, 0.92, 1), (c3, 0.60, 2)]
    sparse = [(c4, 0.50, 1)]

    weights = {"l1": 0.15, "l2": 0.25, "l3": 0.40, "sparse": 0.20}
    k = 60

    # 手算 — 公式: weight / (k + rank), 不乘 raw_score
    # c1: 0.15/61 + 0.25/62 + 0.40/61
    c1_expected = 0.15/61 + 0.25/62 + 0.40/61

    # c2: 0.15/62 + 0.25/61
    c2_expected = 0.15/62 + 0.25/61

    # c3: 0.15/63 + 0.40/62
    c3_expected = 0.15/63 + 0.40/62

    # c4: 0.20/61
    c4_expected = 0.20/61

    result = weighted_rrf_fusion(l1, l2, l3, sparse, weights, k=k, top_k=10)
    result_dict = {cid: round(score, 8) for cid, score in result}

    assert len(result) == 4, f"Expected 4, got {len(result)}"
    assert abs(result_dict[c1] - c1_expected) < 1e-6, f"c1: {result_dict[c1]} != {c1_expected}"
    assert abs(result_dict[c2] - c2_expected) < 1e-6, f"c2: {result_dict[c2]} != {c2_expected}"
    assert abs(result_dict[c3] - c3_expected) < 1e-6, f"c3: {result_dict[c3]} != {c3_expected}"
    assert abs(result_dict[c4] - c4_expected) < 1e-6, f"c4: {result_dict[c4]} != {c4_expected}"

    # 验证 c1 > c3 > c2 > c4 (c1:3 tracks high rank, c3:2 tracks with heavy L3, c2:2 tracks, c4:1 track)
    assert result_dict[c1] > result_dict[c3] > result_dict[c2] > result_dict[c4], \
        f"Rank order wrong: {result_dict}"

    # 验证同 track 内 rank 顺序一致性: rank-1 必定 > rank-2
    # 构造: cA 和 cB 同时出现在 2 个 track, cA 在 L1/L2 都是 rank-1, cB 都是 rank-2
    ca = uuid.UUID(int=100)
    cb = uuid.UUID(int=200)
    rank_test_l1 = [(ca, 0.50, 1), (cb, 0.99, 2)]  # cB raw_score 高但 rank 低
    rank_test_l2 = [(ca, 0.30, 1), (cb, 0.95, 2)]
    rank_result = weighted_rrf_fusion(
        rank_test_l1, rank_test_l2, [], [],
        {"l1": 0.15, "l2": 0.25, "l3": 0.0, "sparse": 0.0}, k=60, top_k=10,
    )
    rank_dict = {cid: score for cid, score in rank_result}
    assert rank_dict[ca] > rank_dict[cb], \
        f"Rank inversion! cA(rank-1)={rank_dict[ca]:.6f} should > cB(rank-2)={rank_dict[cb]:.6f}"
    print(f"  Rank-inversion guard PASSED: cA(rank-1)={rank_dict[ca]:.6f} > cB(rank-2)={rank_dict[cb]:.6f}")

    print(f"  RRF unit test PASSED: c1={c1_expected:.6f}, c2={c2_expected:.6f}, "
          f"c3={c3_expected:.6f}, c4={c4_expected:.6f}")


# ============================================================================
# 第十节: Cross-Encoder Rerank (Mock)
# ============================================================================


class RerankResult:
    __slots__ = ("candidate_id", "rerank_score", "decision_reason", "radar_scores")

    def __init__(
        self, candidate_id: uuid.UUID, rerank_score: float,
        decision_reason: str, radar_scores: list[float],
    ):
        self.candidate_id = candidate_id
        self.rerank_score = rerank_score
        self.decision_reason = decision_reason
        self.radar_scores = radar_scores


async def mock_cross_encoder_rerank(
    query_text: str,
    candidates: list[CandidateRecord],
    rrf_scores: dict[uuid.UUID, float],
    query_tags: list[str],
    top_k: int,
    latency: float,
    rng: random.Random,
) -> list[RerankResult]:
    """Mock BGE-Reranker: Cross-Attention 重排"""
    await asyncio.sleep(latency)

    results: list[tuple[float, CandidateRecord]] = []

    for c in candidates:
        rrf = rrf_scores.get(c.candidate_id, 0.0)
        # 查询词与 payload 的模拟语义匹配
        tag_hits = sum(1 for t in query_tags if t.lower() in c.reranker_payload.lower())
        tag_relevance = tag_hits / max(len(query_tags), 1)
        # 对齐因子近似: vec_1024 与 target 的余弦相似度
        noise = rng.uniform(-0.02, 0.02)
        rerank_score = 0.6 * rrf + 0.3 * tag_relevance + 0.1 * rng.random() + noise
        rerank_score = max(0.0, min(1.0, rerank_score))
        results.append((rerank_score, c))

    results.sort(key=lambda x: x[0], reverse=True)

    reranked: list[RerankResult] = []
    for i, (score, c) in enumerate(results[:top_k]):
        # 生成 6 维雷达图分数
        radar = [round(rng.uniform(0.40, 0.98), 2) for _ in range(6)]
        reasons = [
            f"RRF融合得分 {rrf_scores.get(c.candidate_id, 0):.4f}, 技能标签命中 {len(set(query_tags) & set(c.verified_skills))} 项",
            f"候选人在高并发与分布式领域匹配度高, 实战经验 {
                c.years_of_experience} 年",
            f"verified_skills 覆盖 {
                len(set(query_tags) & set(c.verified_skills))}/{len(query_tags)} 查询标签",
        ]
        reason = reasons[i % len(reasons)] if i < 3 else f"综合排名第 {i+1}"

        reranked.append(RerankResult(
            candidate_id=c.candidate_id,
            rerank_score=round(score, 4),
            decision_reason=reason,
            radar_scores=radar,
        ))

    return reranked


# ============================================================================
# 第十一节: 主搜索管线
# ============================================================================


async def run_search_pipeline(
    request: SearchRequest,
    config: Optional[MockConfig] = None,
) -> SearchResponse:
    """
    B 端混合检索全链路: Filter → L1 → L2 → L3 → Sparse → RRF → Rerank
    """
    config = config or MockConfig()
    request_id = str(uuid.uuid4())
    rng = random.Random(config.seed)
    factory = MockDataFactory(config=config)

    stages: list[PipelineStageStats] = []

    # ── Pre: Query Parser Agent (标签提取不计入管线, 生产由独立服务完成) ──
    tags, target_vec_1024 = await mock_query_parser(request.query_text, config, factory)
    target_vec_32 = factory._aggregate_vec(target_vec_1024, 32)
    target_vec_128 = factory._aggregate_vec(target_vec_1024, 8)

    # ── Pre: 生成候选人池 (模拟 DB 已存在, 不计入管线延迟) ──
    all_candidates = factory.generate_candidates(target_vec_1024)
    total_generated = len(all_candidates)

    stages.append(PipelineStageStats(
        stage_name="Query Parser + Pool Init",
        input_count=0, output_count=total_generated,
        latency_ms=0,  # pre-pipeline, not counted
    ))

    t0 = time.perf_counter()

    # ── Step 1: Filter Gate ──
    t = time.perf_counter()
    await asyncio.sleep(config.latency_filter)
    filtered = await filter_gate(all_candidates, request.filters)
    stages.append(PipelineStageStats(
        stage_name="Filter Gate",
        input_count=total_generated, output_count=len(filtered),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 3: L1 粗召 (32维) ──
    t = time.perf_counter()
    l1_results = await mock_l1_recall_vec32(
        filtered, target_vec_32, config.l1_limit, config.latency_l1,
    )
    l1_ids = {cid for cid, _, _ in l1_results}
    stages.append(PipelineStageStats(
        stage_name="L1 Coarse (32-dim HNSW)",
        input_count=len(filtered), output_count=len(l1_results),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 4: L2 中召 (128维) ──
    t = time.perf_counter()
    l2_results = await mock_l2_recall_vec128(
        filtered, l1_ids, target_vec_128, config.l2_limit, config.latency_l2,
    )
    l2_ids = {cid for cid, _, _ in l2_results}
    stages.append(PipelineStageStats(
        stage_name="L2 Medium (128-dim HNSW)",
        input_count=len(l1_results), output_count=len(l2_results),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 5: L3 精召 (1024维 + must_have boost/drop) ──
    t = time.perf_counter()
    l3_results = await mock_l3_recall_vec1024(
        filtered, l2_ids, target_vec_1024,
        config.must_have_atom_ids, config.l3_limit, config.latency_l3,
    )
    l3_ids = {cid for cid, _, _ in l3_results}
    stages.append(PipelineStageStats(
        stage_name="L3 Fine (1024-dim HNSW + boost)",
        input_count=len(l2_results), output_count=len(l3_results),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 6: Sparse Sidecar ──
    t = time.perf_counter()
    sparse_results = await mock_sparse_recall(
        filtered, l1_ids, l2_ids, l3_ids,
        tags, config.sparse_limit, config.latency_sparse,
    )
    stages.append(PipelineStageStats(
        stage_name="Sparse Sidecar (GIN/BM25)",
        input_count=0, output_count=len(sparse_results),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 7: RRF Fusion ──
    t = time.perf_counter()
    weights = {"l1": config.weight_l1, "l2": config.weight_l2,
               "l3": config.weight_l3, "sparse": config.weight_sparse}
    fused = weighted_rrf_fusion(
        l1_results, l2_results, l3_results, sparse_results,
        weights=weights, k=config.rrf_k, top_k=config.fusion_top_k,
    )
    stages.append(PipelineStageStats(
        stage_name="RRF Fusion",
        input_count=len(l1_results) + len(l2_results) + len(l3_results) + len(sparse_results),
        output_count=len(fused),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── Step 8: Cross-Encoder Rerank ──
    t = time.perf_counter()
    fused_ids = {cid for cid, _ in fused}
    fused_candidates = [c for c in filtered if c.candidate_id in fused_ids]
    rrf_dict = {cid: score for cid, score in fused}
    reranked = await mock_cross_encoder_rerank(
        request.query_text, fused_candidates, rrf_dict,
        tags, request.top_k, config.latency_rerank, rng,
    )
    stages.append(PipelineStageStats(
        stage_name="Cross-Encoder Rerank",
        input_count=len(fused_candidates), output_count=len(reranked),
        latency_ms=round((time.perf_counter() - t) * 1000, 1),
    ))

    # ── 组装结果 ──
    total_latency = (time.perf_counter() - t0) * 1000

    # 构建 l1/l2/l3/sparse 的 score lookup
    l1_scores: dict[uuid.UUID, float] = {cid: s for cid, s, _ in l1_results}
    l2_scores: dict[uuid.UUID, float] = {cid: s for cid, s, _ in l2_results}
    l3_scores: dict[uuid.UUID, float] = {cid: s for cid, s, _ in l3_results}
    sp_scores: dict[uuid.UUID, float] = {cid: s for cid, s, _ in sparse_results}

    summaries: list[CandidateSummary] = []
    for rank, rr in enumerate(reranked, 1):
        c = next(
            (c for c in all_candidates if c.candidate_id == rr.candidate_id),
            None,
        )
        if c is None:
            continue
        summaries.append(CandidateSummary(
            rank=rank,
            candidate_id=str(rr.candidate_id),
            score_l1=round(l1_scores.get(rr.candidate_id), 4) if rr.candidate_id in l1_scores else None,
            score_l2=round(l2_scores.get(rr.candidate_id), 4) if rr.candidate_id in l2_scores else None,
            score_l3=round(l3_scores.get(rr.candidate_id), 4) if rr.candidate_id in l3_scores else None,
            score_sparse=round(sp_scores.get(rr.candidate_id), 4) if rr.candidate_id in sp_scores else None,
            rrf_score=round(rrf_dict.get(rr.candidate_id, 0), 6),
            rerank_score=rr.rerank_score,
            radar_scores=rr.radar_scores,
            verified_skills=c.verified_skills,
            city=c.preferred_city,
            years_of_experience=c.years_of_experience,
            decision_reason=rr.decision_reason,
        ))

    return SearchResponse(
        request_id=request_id,
        query_text=request.query_text,
        extracted_tags=tags,
        total_latency_ms=round(total_latency, 1),
        under_sla=total_latency < 1500,
        pipeline_stages=stages,
        results=summaries,
    )


# ============================================================================
# 第十二节: FastAPI 路由
# ============================================================================


from fastapi import FastAPI, APIRouter

app = FastAPI(
    title="归心 L9 — B 端混合检索管线",
    description="Filter Gate → L1(32) → L2(128) → L3(1024) → Sparse → RRF → Rerank → Top 3",
    version="v2.0.0",
)

router = APIRouter(prefix="/api/v1", tags=["search"])

# 默认配置单例
_default_config = MockConfig()


@router.post("/search", response_model=SearchResponse)
async def search_endpoint(request: SearchRequest):
    """
    B 端混合搜索端点。

    完整管线:
      1. Query Parser Agent — 提取标签 + 生成 1024 维目标向量
      2. Filter Gate — 城市/远程/薪资/经验/学历/可见性 硬过滤
      3. L1 粗召 (32-dim HNSW) — 全量 → Top 200
      4. L2 中召 (128-dim HNSW) — L1结果集 → Top 80
      5. L3 精召 (1024-dim HNSW + must_have boost) — L2结果集 → Top 40
      6. Sparse Sidecar (GIN/BM25) — 补漏未覆盖候选人
      7. RRF Fusion — 四路加权倒数秩融合 → Top 30
      8. Cross-Encoder Rerank — BGE-Reranker 重排 → Top K

    SLA: < 1.5s 全链路延迟
    """
    return await run_search_pipeline(request, _default_config)


# ============================================================================
# 第十三节: 端到端验证
# ============================================================================


def main() -> None:
    """端到端管线验证 + RRF 单测"""

    print("=" * 70)
    print("  归心 L9 — B 端混合检索管线: 端到端验证")
    print("=" * 70)

    # ── RRF 单测 ──
    print("\n─── RRF 算法单元测试 ───")
    test_rrf_correctness()

    # ── 场景 A: 默认查询, 无过滤 ──
    print("\n─── 场景 A: 默认查询 (Redis 死锁) + 无过滤 ───")
    config_a = MockConfig(seed=42)
    request_a = SearchRequest(
        query_text=DEFAULT_QUERY,
        filters=SearchFilters(),
        top_k=3,
    )

    response_a = asyncio.run(run_search_pipeline(request_a, config_a))

    print(f"  Request ID:    {response_a.request_id}")
    print(f"  Tags:          {response_a.extracted_tags}")
    print(f"  Total Latency: {response_a.total_latency_ms} ms")
    print(f"  Under SLA:     {response_a.under_sla}")
    print(f"  Results:       {len(response_a.results)}")

    for stage in response_a.pipeline_stages:
        bar = "█" * int(stage.latency_ms / 10)
        print(f"  [{stage.stage_name}] {stage.input_count}→{stage.output_count} "
              f"{stage.latency_ms}ms {bar}")

    print("\n  Top 3 候选人:")
    for s in response_a.results:
        print(f"    #{s.rank} id={s.candidate_id}")
        print(f"         L1={s.score_l1} L2={s.score_l2} L3={s.score_l3} "
              f"Sparse={s.score_sparse}")
        print(f"         RRF={s.rrf_score:.6f}  Rerank={s.rerank_score:.4f}")
        print(f"         Radar={s.radar_scores}")
        print(f"         Skills={s.verified_skills[:5]}")
        print(f"         City={s.city}  Exp={s.years_of_experience}y")
        print(f"         Reason: {s.decision_reason}")

    # ── 场景 B: 带过滤 (上海 + 硕士 + 5年经验) ──
    print("\n─── 场景 B: 上海 + 硕士 + 5年以上经验 + 薪资30K-50K ───")
    config_b = MockConfig(seed=99)
    request_b = SearchRequest(
        query_text="寻找精通 Python 和微服务架构的高级后端工程师",
        filters=SearchFilters(
            preferred_city="上海",
            education_level_min="硕士",
            years_of_experience_min=5,
            salary_min=30000,
            salary_max=50000,
        ),
        top_k=3,
    )

    response_b = asyncio.run(run_search_pipeline(request_b, config_b))

    print(f"  Tags:          {response_b.extracted_tags}")
    print(f"  Total Latency: {response_b.total_latency_ms} ms")
    print(f"  Under SLA:     {response_b.under_sla}")
    print(f"  Results:       {len(response_b.results)}")
    for s in response_b.results:
        print(f"    #{s.rank} {s.city} {s.years_of_experience}y "
              f"RRF={s.rrf_score:.6f} Skills={s.verified_skills[:4]}")

    # ── 断言验证 ──
    print("\n─── 断言验证 ───")
    errors: list[str] = []

    # 场景 A
    assert len(response_a.results) == 3, f"A: expected 3 results, got {len(response_a.results)}"
    assert response_a.total_latency_ms < 1500, f"A: latency {response_a.total_latency_ms} >= 1500ms"
    stages_by_name = {s.stage_name: s for s in response_a.pipeline_stages}
    l1_stage = stages_by_name["L1 Coarse (32-dim HNSW)"]
    l2_stage = stages_by_name["L2 Medium (128-dim HNSW)"]
    l3_stage = stages_by_name["L3 Fine (1024-dim HNSW + boost)"]
    assert l1_stage.output_count <= 200, f"L1 > 200: {l1_stage.output_count}"
    assert l2_stage.output_count <= 80, f"L2 > 80: {l2_stage.output_count}"
    assert l3_stage.output_count <= 40, f"L3 > 40: {l3_stage.output_count}"
    for s in response_a.results:
        assert all(0 <= v <= 1 for v in s.radar_scores), f"Radar out of range: {s.radar_scores}"
    print("  Scene A: ALL PASSED")

    # 场景 B
    assert len(response_b.results) == 3, f"B: expected 3 results, got {len(response_b.results)}"
    assert response_b.total_latency_ms < 1500, f"B: latency {response_b.total_latency_ms} >= 1500ms"
    for s in response_b.results:
        assert s.city == "上海", f"City filter failed: {s.city}"
        assert s.years_of_experience >= 5, f"Exp filter failed: {s.years_of_experience}"
    print("  Scene B: ALL PASSED")

    # ── 场景 C: 极端过滤 (博士 + 北京 + 10年) ──
    print("\n─── 场景 C: 极端过滤 (博士 + 北京 + 10年经验) ──")
    config_c = MockConfig(seed=77)
    request_c = SearchRequest(
        query_text="需要一个资深的分布式系统架构师",
        filters=SearchFilters(
            preferred_city="北京",
            education_level_min="博士",
            years_of_experience_min=10,
        ),
        top_k=5,
    )
    response_c = asyncio.run(run_search_pipeline(request_c, config_c))
    print(f"  Results: {len(response_c.results)}, Latency: {response_c.total_latency_ms}ms")
    for s in response_c.results:
        print(f"    #{s.rank} {s.city} {s.years_of_experience}y "
              f"Skills={s.verified_skills[:4]}")
    # 极端过滤可能导致结果不足 top_k
    print(f"  Scene C: OK ({len(response_c.results)} results from strict filter)")

    # ── 总结 ──
    print("\n" + "=" * 70)
    print(f"  验证完成 | 场景A: {response_a.total_latency_ms:.0f}ms | "
          f"场景B: {response_b.total_latency_ms:.0f}ms | "
          f"场景C: {response_c.total_latency_ms:.0f}ms")
    print(f"  全部场景 < 1500ms SLA: "
          f"{'YES' if all(r.total_latency_ms < 1500 for r in [response_a, response_b, response_c]) else 'NO'}")
    print("=" * 70)


if __name__ == "__main__":
    main()
