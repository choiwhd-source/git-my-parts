"""Immutable domain models, canonical taxonomy mappings, and rubric profiles."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SourceTrack = Literal["trend", "evergreen", "manual"]
Priority = Literal["P0", "P1", "P2"]
PartStatus = Literal["PENDING", "ANALYZED", "SKIPPED", "FAILED"]
ComponentType = Literal[
    "Code_Tool",
    "MCP_Server",
    "Prompt_Skill",
    "Planning_Spec_Workflow",
]
TaxonomyL1 = Literal[
    "Local_LLM",
    "AI_Coding_Dev",
    "Agent_MCP_Skill",
    "UI_Game_Creative",
    "Data_RAG_Utility",
]
DropStage = Literal["STAGE_2_STATIC", "STAGE_3_DECISION"]
ModelTier = Literal["decision-1", "flash-lite", "flash", "embedding"]
MissCategory = Literal[
    "KEYWORD_BLIND_SPOT",
    "STAR_VELOCITY_SHORTFALL",
    "STAGE_2_FALSE_NEGATIVE",
    "STAGE_3_FALSE_NEGATIVE",
    "RECENT_VIRAL_TIMING",
]
SortPreference = Literal[
    "balanced",
    "lightweight",
    "performance",
    "cutting_edge",
    "production",
]
AdoptionStatus = Literal["TRIED", "ADOPTED", "DROPPED"]

FEEDBACK_TAGS: dict[str, str] = {
    "summary_unclear": "요약 불명확",
    "missing_keywords": "키워드 누락",
    "wrong_category": "분류 오탐",
    "overrated": "점수 과대평가",
    "underrated": "점수 과소평가",
    "collection_noise": "수집 노이즈",
}

TAXONOMY_L2_TO_L1: dict[str, TaxonomyL1] = {
    "local_llm.inference_runtime": "Local_LLM",
    "local_llm.quantization_opt": "Local_LLM",
    "local_llm.serving_gateway": "Local_LLM",
    "local_llm.edge_embedded_ai": "Local_LLM",
    "ai_coding_dev.coding_agent_cli": "AI_Coding_Dev",
    "ai_coding_dev.planning_spec_sdd": "AI_Coding_Dev",
    "ai_coding_dev.codebase_analysis": "AI_Coding_Dev",
    "ai_coding_dev.test_debug_auto": "AI_Coding_Dev",
    "ai_coding_dev.embedded_hw_assist": "AI_Coding_Dev",
    "agent_mcp_skill.mcp_server_client": "Agent_MCP_Skill",
    "agent_mcp_skill.orchestration": "Agent_MCP_Skill",
    "agent_mcp_skill.reusable_skill_tool": "Agent_MCP_Skill",
    "agent_mcp_skill.system_prompt_guardrail": "Agent_MCP_Skill",
    "ui_game_creative.ai_ui_frontend": "UI_Game_Creative",
    "ui_game_creative.game_ai_assets": "UI_Game_Creative",
    "ui_game_creative.interactive_dashboard": "UI_Game_Creative",
    "ui_game_creative.multimodal_media": "UI_Game_Creative",
    "data_rag_utility.doc_pdf_parsing": "Data_RAG_Utility",
    "data_rag_utility.web_crawl_browser": "Data_RAG_Utility",
    "data_rag_utility.memory_vector_search": "Data_RAG_Utility",
    "data_rag_utility.eval_observability": "Data_RAG_Utility",
}

TAXONOMY_L2_LABELS: dict[str, str] = {
    "local_llm.inference_runtime": "추론 엔진/런타임",
    "local_llm.quantization_opt": "양자화/최적화",
    "local_llm.serving_gateway": "로컬 서빙/게이트웨이",
    "local_llm.edge_embedded_ai": "엣지/임베디드 AI",
    "ai_coding_dev.coding_agent_cli": "코딩 에이전트/CLI",
    "ai_coding_dev.planning_spec_sdd": "기획·설계·스펙 주도 개발 (PRD/SDD/Architecture)",
    "ai_coding_dev.codebase_analysis": "코드베이스 분석/리팩토링",
    "ai_coding_dev.test_debug_auto": "테스트/디버깅 자동화",
    "ai_coding_dev.embedded_hw_assist": "임베디드/하드웨어 개발 보조",
    "agent_mcp_skill.mcp_server_client": "MCP 서버/클라이언트",
    "agent_mcp_skill.orchestration": "에이전트 오케스트레이션",
    "agent_mcp_skill.reusable_skill_tool": "재사용 가능 Skill/Tool",
    "agent_mcp_skill.system_prompt_guardrail": "시스템 프롬프트/가드레일",
    "ui_game_creative.ai_ui_frontend": "AI UI/프론트엔드 생성",
    "ui_game_creative.game_ai_assets": "게임 AI/NPC/에셋",
    "ui_game_creative.interactive_dashboard": "인터랙티브 웹/대시보드",
    "ui_game_creative.multimodal_media": "멀티모달(음성/이미지/비디오)",
    "data_rag_utility.doc_pdf_parsing": "문서/PDF 파싱",
    "data_rag_utility.web_crawl_browser": "웹 크롤링/브라우저 제어",
    "data_rag_utility.memory_vector_search": "메모리/벡터 검색",
    "data_rag_utility.eval_observability": "평가(Eval)/관측성(Observability)",
}

RUBRIC_KEYS: tuple[str, ...] = (
    "quality",
    "performance",
    "trend",
    "compatibility",
    "maintenance",
    "lightness",
    "future_value",
)

RUBRIC_WEIGHT_PROFILES: dict[SortPreference, dict[str, float]] = {
    "balanced": {key: 1.0 / len(RUBRIC_KEYS) for key in RUBRIC_KEYS},
    "lightweight": {
        "lightness": 0.35,
        "compatibility": 0.30,
        "quality": 0.20,
        "maintenance": 0.05,
        "performance": 0.04,
        "future_value": 0.03,
        "trend": 0.03,
    },
    "performance": {
        "performance": 0.40,
        "quality": 0.30,
        "maintenance": 0.20,
        "compatibility": 0.04,
        "lightness": 0.02,
        "future_value": 0.02,
        "trend": 0.02,
    },
    "cutting_edge": {
        "trend": 0.40,
        "future_value": 0.30,
        "compatibility": 0.20,
        "quality": 0.04,
        "performance": 0.02,
        "maintenance": 0.02,
        "lightness": 0.02,
    },
    "production": {
        "maintenance": 0.35,
        "quality": 0.35,
        "compatibility": 0.20,
        "performance": 0.04,
        "lightness": 0.03,
        "future_value": 0.02,
        "trend": 0.01,
    },
}

DEFAULT_SYSTEM_CONFIG: dict[str, str] = {
    "threshold.is_valuable.default": "0.70",
    "threshold.is_valuable.Planning_Spec_Workflow": "0.60",
    "threshold.is_valuable.Prompt_Skill": "0.60",
    "gate.min_stars.default": "2000",
    "gate.min_stars.niche": "1000",
    "dedup.cosine_threshold": "0.90",
    "search.bm25_k": "2.0",
    "search.fusion_mode": "linear",
}

DEFAULT_SEED_KEYWORDS: tuple[str, ...] = (
    "ai",
    "llm",
    "agent",
    "ai-agents",
    "agent-skills",
    "mcp",
    "skill",
    "local-llm",
    "coding-agent",
    "prompt",
    "spec-driven",
    "prd",
    "architecture",
    "workflow",
    "planning",
    "claude-code",
    "cursorrules",
    "methodology",
    "token-optimization",
    "deepresearch",
    "multi-agent-systems",
    "gamedev",
    "unity",
    "godot",
    "unreal",
)

DEFAULT_AWESOME_SEEDS: tuple[tuple[str, str, str, int], ...] = (
    ("punkpeye/awesome-mcp-servers", "MCP 서버", "mcp", 1),
    ("hesreallyhim/awesome-claude-code", "코딩 에이전트/스킬", "claude-code OR agent OR skill", 1),
    ("ComposioHQ/awesome-claude-skills", "에이전트 스킬", "claude OR skill", 0),
    ("VoltAgent/awesome-claude-code-subagents", "서브에이전트/룰", "claude-code OR subagent", 0),
    ("PatrickJS/awesome-cursorrules", "AI 코딩 룰셋", "cursorrules OR prompt", 0),
    ("Calinou/awesome-godot", "게임 개발 (Godot)", "godot OR gamedev", 0),
    ("insthync/awesome-unity3d", "게임 개발 (Unity)", "unity OR unity3d OR gamedev", 0),
)


def derive_taxonomy_l1(taxonomy_l2: str) -> TaxonomyL1:
    """Deterministically map a canonical taxonomy_l2 code to its parent L1 category."""
    if taxonomy_l2 not in TAXONOMY_L2_TO_L1:
        raise ValueError(f"Unknown canonical taxonomy_l2 code: {taxonomy_l2!r}")
    return TAXONOMY_L2_TO_L1[taxonomy_l2]


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class RepoCandidate(_FrozenModel):
    """Repository candidate discovered by one of the 3 collection tracks."""

    repo_id: str
    url: str
    default_branch: str = "main"
    source_track: SourceTrack = "trend"
    priority: Priority = "P1"
    last_commit_sha: str = ""
    stars: int = Field(default=0, ge=0)
    forks: int = Field(default=0, ge=0)
    main_language: str = "Unknown"
    topics: list[str] = Field(default_factory=list)
    description: str = ""


class StaticMetrics(_FrozenModel):
    """Zero-token Stage 2a raw static facts extracted from repository metadata and tree."""

    stars: int = Field(default=0, ge=0)
    forks: int = Field(default=0, ge=0)
    main_language: str = "Unknown"
    dependency_weight: int = Field(default=3, ge=1, le=5)
    dependency_summary: str = ""
    has_tests: bool = False
    pushed_days_ago: int = Field(default=0, ge=0)
    created_days_ago: int = Field(default=0, ge=0)
    open_issues_count: int = Field(default=0, ge=0)
    has_releases: bool = False
    has_ci: bool = False
    has_license: bool = False
    has_linter: bool = False
    structured_template_count: int = Field(default=0, ge=0)
    has_usage_guide_section: bool = False


class RubricScores(_FrozenModel):
    """7-dimension rubric scores (1.00 - 5.00 scale) and AI confidence."""

    quality: float = Field(default=0.0, ge=0.0, le=5.0)
    performance: float = Field(default=0.0, ge=0.0, le=5.0)
    trend: float = Field(default=0.0, ge=0.0, le=5.0)
    compatibility: float = Field(default=0.0, ge=0.0, le=5.0)
    maintenance: float = Field(default=0.0, ge=0.0, le=5.0)
    lightness: float = Field(default=0.0, ge=0.0, le=5.0)
    future_value: float = Field(default=0.0, ge=0.0, le=5.0)
    total_score: float = Field(default=0.0, ge=0.0, le=5.0)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class PartRecord(_FrozenModel):
    """Full persisted record representing a row in parts_catalog."""

    repo_id: str
    url: str
    default_branch: str = "main"
    source_track: SourceTrack = "trend"
    priority: Priority = "P1"
    status: PartStatus = "PENDING"
    last_commit_sha: str = ""
    static_metrics: StaticMetrics = Field(default_factory=StaticMetrics)
    is_valuable_prob: float = Field(default=0.0, ge=0.0, le=1.0)
    is_standalone_component: bool = False
    has_mcp_support: bool = False
    has_reusable_prompts: bool = False
    component_type: ComponentType = "Code_Tool"
    taxonomy_l1: str = ""
    taxonomy_l2: str = ""
    scores: RubricScores = Field(default_factory=RubricScores)
    core_code_paths: list[str] = Field(default_factory=list)
    core_prompt_paths: list[str] = Field(default_factory=list)
    core_spec_paths: list[str] = Field(default_factory=list)
    one_line_pitch: str = ""
    problem_solved: str = ""
    key_features: list[str] = Field(default_factory=list)
    embedding_blob: bytes | None = None
    primary_repo_id: str | None = None
    drop_stage: DropStage | None = None
    drop_reason: str = ""
    use_count: int = Field(default=0, ge=0)
    last_used_at: str | None = None
    user_rating: float | None = Field(default=None, ge=1.0, le=5.0)
    adoption_status: AdoptionStatus | None = None
    analyzed_by: str = ""
    is_provisional: bool = False
    needs_review: bool = False
    skill_audit: dict[str, Any] | None = None
    retry_count: int = Field(default=0, ge=0)
    next_retry_at: str | None = None
    error_message: str = ""
    created_at: str | None = None
    updated_at: str | None = None


class QuotaUsage(_FrozenModel):
    """Daily AI API quota counter row."""

    usage_date: str
    model_tier: ModelTier
    p0_calls: int = Field(default=0, ge=0)
    batch_calls: int = Field(default=0, ge=0)
    daily_limit: int = Field(ge=0)


class MissedViralLog(_FrozenModel):
    """Diagnostic record for why a manually submitted repository was missed."""

    repo_id: str
    url: str
    miss_category: MissCategory
    diagnostic_detail: str
    repo_topics: list[str] = Field(default_factory=list)
    stars_at_discovery: int = Field(default=0, ge=0)
    recovered_total_score: float = Field(default=0.0, ge=0.0, le=5.0)


class PartReview(_FrozenModel):
    """User satisfaction, adoption status, and troubleshooting note for a part."""

    repo_id: str
    project_name: str = ""
    adoption_status: AdoptionStatus = "TRIED"
    satisfaction: int = Field(ge=1, le=5)
    feedback_tags: list[str] = Field(default_factory=list)
    review_note: str = ""
    created_at: str | None = None
