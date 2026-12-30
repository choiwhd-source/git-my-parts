"""Immutable domain models, canonical taxonomy mappings, and rubric profiles."""

from collections.abc import Mapping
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
OrgTier = Literal["ENTERPRISE_OFFICIAL", "VERIFIED_TEAM", "COMMUNITY"]
RepoHealth = Literal["ACTIVE", "STALE", "PROBATION", "ARCHIVED", "SUNSET", "QUARANTINED"]
FreshnessTier = Literal["FRESH", "AGING", "STALE"]

OFFICIAL_ENTERPRISE_ORGS: dict[str, str] = {
    "google": "Google",
    "google-gemini": "Google",
    "google-labs-code": "Google",
    "googleapis": "Google",
    "chromedevtools": "Google",
    "firebase": "Google",
    "tensorflow": "Google",
    "google-antigravity": "Google",
    "google-research": "Google",
    "googleanalytics": "Google",
    "googlechrome": "Google",
    "googleworkspace": "Google",
    "android": "Google",
    "flutter": "Google",
    "anthropics": "Anthropic",
    "modelcontextprotocol": "Anthropic/MCP",
    "openai": "OpenAI",
    "microsoft": "Microsoft",
    "azure": "Microsoft",
    "github": "GitHub",
    "dotnet": "Microsoft",
    "meta-llama": "Meta",
    "facebook": "Meta",
    "facebookresearch": "Meta",
    "pytorch": "Meta",
    "aws": "AWS",
    "awslabs": "AWS",
    "apple": "Apple",
    "nvidia": "NVIDIA",
    "cloudflare": "Cloudflare",
    "vercel": "Vercel",
    "alibaba": "Alibaba",
    "qwenlm": "Alibaba",
    "bytedance": "ByteDance",
    "huggingface": "HuggingFace",
    "stmicroelectronics": "STMicro",
    "espressif": "Espressif",
    "arm-software": "ARM",
    "raspberrypi": "RaspberryPi",
    "unity-technologies": "Unity",
    "epicgames": "EpicGames",
    "godotengine": "Godot",
    "strands-agents": "AWS",
    "ai-dynamo": "NVIDIA",
    "vercel-labs": "Vercel",
    "tencent": "Tencent",
    "volcengine": "ByteDance",
    "paddlepaddle": "Baidu",
    "modelscope": "Alibaba",
    "ibm": "IBM",
    "jetbrains": "JetBrains",
    "mozilla": "Mozilla",
}

VERIFIED_TEAM_ORGS: dict[str, str] = {
    "langchain-ai": "LangChain",
    "run-llama": "LlamaIndex",
    "vllm-project": "vLLM",
    "ollama": "Ollama",
    "astral-sh": "Astral",
    "pydantic": "Pydantic",
    "fastapi": "FastAPI",
    "tiangolo": "FastAPI",
    "encode": "Encode",
    "n8n-io": "n8n",
    "supabase": "Supabase",
    "prisma": "Prisma",
    "shadcn-ui": "shadcn",
    "tailwindlabs": "Tailwind",
    "sveltejs": "Svelte",
    "vuejs": "Vue",
    "angular": "Angular",
    "nestjs": "NestJS",
    "denoland": "Deno",
    "oven-sh": "Bun",
    "ziglang": "Zig",
    "rust-lang": "Rust",
    "golang": "Go",
    "python": "Python",
    "apache": "Apache",
    "cncf": "CNCF",
    "kubernetes": "Kubernetes",
    "docker": "Docker",
    "hashicorp": "HashiCorp",
    "elastic": "Elastic",
    "grafana": "Grafana",
    "prometheus": "Prometheus",
    "redis": "Redis",
    "postgres": "Postgres",
    "sqlite": "SQLite",
    "duckdb": "DuckDB",
    "qdrant": "Qdrant",
    "weaviate": "Weaviate",
    "chroma-core": "Chroma",
    "deepseek-ai": "DeepSeek",
    "mistralai": "Mistral",
    "cohere-ai": "Cohere",
    "xai-org": "xAI",
    "nousresearch": "NousResearch",
    "unslothai": "Unsloth",
    "ggml-org": "GGML",
    "browser-use": "Browser-Use",
    "crewaiinc": "CrewAI",
    "agno-agi": "Agno",
    "ag-ui-protocol": "AG-UI",
    "zed-industries": "Zed",
    "cline": "Cline",
    "continuedev": "Continue",
    "all-hands-ai": "OpenHands",
    "getcursor": "Cursor",
    "openhands": "OpenHands",
}


def classify_org_tier(repo_id: str) -> tuple[OrgTier, str]:
    """Classify a GitHub owner into ENTERPRISE_OFFICIAL, VERIFIED_TEAM, or COMMUNITY."""
    owner = repo_id.split("/", 1)[0].strip().lower()
    if owner in OFFICIAL_ENTERPRISE_ORGS:
        return "ENTERPRISE_OFFICIAL", OFFICIAL_ENTERPRISE_ORGS[owner]
    if owner in VERIFIED_TEAM_ORGS:
        return "VERIFIED_TEAM", VERIFIED_TEAM_ORGS[owner]
    return "COMMUNITY", ""


def get_org_tier_owners(org_tier: str | None) -> tuple[str, ...]:
    """Return lowercase owner whitelist for a dashboard org_tier filter value."""
    if org_tier == "official":
        return tuple(OFFICIAL_ENTERPRISE_ORGS.keys())
    if org_tier == "verified":
        return tuple(VERIFIED_TEAM_ORGS.keys())
    if org_tier == "official_or_verified":
        return tuple({*OFFICIAL_ENTERPRISE_ORGS.keys(), *VERIFIED_TEAM_ORGS.keys()})
    return ()


def normalize_official_brand(brand: str | None) -> str:
    """Return canonical official brand label if matched case-insensitively, else ''."""
    raw = (brand or "").strip().lower()
    if not raw:
        return ""
    for canonical in OFFICIAL_ENTERPRISE_ORGS.values():
        if canonical.lower() == raw:
            return canonical
    return ""


def get_official_brand_owners(brand: str | None) -> tuple[str, ...]:
    """Return lowercase owner keys belonging to an official enterprise brand."""
    canonical = normalize_official_brand(brand)
    if not canonical:
        return ()
    return tuple(k for k, v in OFFICIAL_ENTERPRISE_ORGS.items() if v == canonical)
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
    "ai_coding_dev.codebase_analysis": "코드베이스 인덱싱·아키텍처 분석·리팩토링",
    "ai_coding_dev.test_debug_auto": "테스트·디버깅·코드리뷰·정적분석 자동화",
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
    "data_rag_utility.memory_vector_search": "에이전트 메모리·RAG·벡터/하이브리드 검색",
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

class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class ConfigFieldSpec(_FrozenModel):
    """Metadata and validation bounds for a dynamic system_config parameter."""

    key: str
    group: str
    label: str
    description: str
    value_type: Literal["int", "float", "choice", "text"]
    default: str
    min_val: float | None = None
    max_val: float | None = None
    choices: tuple[str, ...] = ()


SYSTEM_CONFIG_SPECS: tuple[ConfigFieldSpec, ...] = (
    ConfigFieldSpec(
        key="gate.min_stars.default",
        group="수집 게이트",
        label="기본 최소 스타",
        description="일반 트랙 자동 수집 시 최소 스타 기준",
        value_type="int",
        default="2000",
        min_val=0,
        max_val=50000,
    ),
    ConfigFieldSpec(
        key="gate.min_stars.niche",
        group="수집 게이트",
        label="특화 분야 최소 스타",
        description="MCP·스펙·게임 등 특화 토픽 최소 스타 기준",
        value_type="int",
        default="1000",
        min_val=0,
        max_val=50000,
    ),
    ConfigFieldSpec(
        key="gate.min_stars.community",
        group="수집 게이트",
        label="커뮤니티 발굴 최소 스타",
        description="HN·Reddit·Lobsters 발굴 시 최소 스타 기준",
        value_type="int",
        default="1000",
        min_val=50,
        max_val=50000,
    ),
    ConfigFieldSpec(
        key="community.subreddits",
        group="수집 게이트",
        label="수집 Reddit 서브레딧",
        description="쉼표(,)로 구분된 커뮤니티 수집 대상 서브레딧 목록",
        value_type="text",
        default=(
            "ClaudeAI,ClaudeCode,mcp,AI_Agents,cursor,GeminiAI,"
            "LocalLLaMA,ollama,gamedev,Unity3D,PixelArt,reactjs,"
            "embedded,programming,selfhosted"
        ),
    ),
    ConfigFieldSpec(
        key="curated.feeds",
        group="수집 게이트",
        label="큐레이션 RSS/웹 피드",
        description="줄바꿈으로 구분된 Label|URL 형식의 큐레이션 피드 목록",
        value_type="text",
        default=(
            "GH Trending Weekly|https://mshibanami.github.io/GitHubTrendingRSS/weekly/all.xml\n"
            "GH Trending Monthly|https://mshibanami.github.io/GitHubTrendingRSS/monthly/all.xml\n"
            "GeekNews|https://news.hada.io/rss/news\n"
            "Simon Willison|https://simonwillison.net/atom/everything/\n"
            "Latent Space|https://www.latent.space/feed\n"
            "Changelog News|https://changelog.com/news/feed\n"
            "GitHub Blog AI|https://github.blog/ai-and-ml/feed/\n"
            "Trendshift|https://trendshift.io/\n"
            "GitTrend AI Agent|https://gittrend.io/best/ai-agent\n"
            "GitTrend AI Workflow|https://gittrend.io/best/ai-workflow\n"
            "GitTrend AI Skills|https://gittrend.io/best/ai-skills\n"
            "GitTrend AI Coding|https://gittrend.io/best/ai-coding-assistant\n"
            "GitTrend MCP|https://gittrend.io/best/mcp\n"
            "GitTrend Local LLM|https://gittrend.io/best/local-llm\n"
            "GitTrend AI Memory|https://gittrend.io/best/ai-memory\n"
            "GitTrend Headless Browser|https://gittrend.io/best/headless-browser\n"
            "GitTrend Game Dev|https://gittrend.io/best/game-development\n"
            "GitTrend UI Components|https://gittrend.io/best/ui-components\n"
            "GitTrend Design System|https://gittrend.io/best/design-system\n"
            "GitTrend IoT|https://gittrend.io/best/iot\n"
            "GitTrend Self-Hosted|https://gittrend.io/best/self-hosted\n"
            "GitTrend RAG|https://gittrend.io/best/rag\n"
            "GitTrend Static Analysis|https://gittrend.io/best/static-analysis\n"
            "GitTrend Rising|https://gittrend.io/rising"
        ),
    ),
    ConfigFieldSpec(
        key="threshold.is_valuable.default",
        group="AI 가치 판별 · 검토",
        label="기본 가치 통과 확률",
        description="Code_Tool / MCP_Server 기본 통과 임계치",
        value_type="float",
        default="0.70",
        min_val=0.30,
        max_val=0.95,
    ),
    ConfigFieldSpec(
        key="threshold.is_valuable.Planning_Spec_Workflow",
        group="AI 가치 판별 · 검토",
        label="기획/스펙 통과 확률",
        description="Planning_Spec_Workflow 유형 통과 임계치",
        value_type="float",
        default="0.60",
        min_val=0.30,
        max_val=0.95,
    ),
    ConfigFieldSpec(
        key="threshold.is_valuable.Prompt_Skill",
        group="AI 가치 판별 · 검토",
        label="프롬프트/스킬 통과 확률",
        description="Prompt_Skill 유형 통과 임계치",
        value_type="float",
        default="0.60",
        min_val=0.30,
        max_val=0.95,
    ),
    ConfigFieldSpec(
        key="review.low_confidence_threshold",
        group="AI 가치 판별 · 검토",
        label="검토 필요 확신도 기준",
        description="AI 확신도가 이 값 미만이면 검토 필요 표시",
        value_type="float",
        default="0.65",
        min_val=0.30,
        max_val=0.95,
    ),
    ConfigFieldSpec(
        key="review.borderline_min_stars",
        group="AI 가치 판별 · 검토",
        label="경계선 승격 최소 스타",
        description="임계치 직전 경계선 레포를 검토 필요로 승격할 최소 스타",
        value_type="int",
        default="10000",
        min_val=1000,
        max_val=200000,
    ),
    ConfigFieldSpec(
        key="review.borderline_min_score",
        group="AI 가치 판별 · 검토",
        label="경계선 승격 최소 점수",
        description="경계선 승격에 필요한 최소 종합 점수",
        value_type="float",
        default="3.80",
        min_val=2.50,
        max_val=4.80,
    ),
    ConfigFieldSpec(
        key="review.borderline_margin",
        group="AI 가치 판별 · 검토",
        label="경계선 승격 허용 폭",
        description="임계치 아래로 허용할 확률 마진 (threshold - margin)",
        value_type="float",
        default="0.10",
        min_val=0.00,
        max_val=0.30,
    ),
    ConfigFieldSpec(
        key="score.trend.star_log_slope",
        group="팩트 채점 공식",
        label="스타 로그 기울기",
        description="score_trend의 log10(stars) 기울기 (낮출수록 고스타 변별력 증가)",
        value_type="float",
        default="0.72",
        min_val=0.40,
        max_val=1.00,
    ),
    ConfigFieldSpec(
        key="score.trend.star_weight",
        group="팩트 채점 공식",
        label="인기도 스타 비중",
        description="score_trend 내 스타 비중 (나머지는 포크 비중)",
        value_type="float",
        default="0.60",
        min_val=0.20,
        max_val=0.90,
    ),
    ConfigFieldSpec(
        key="score.quality.non_code_single_template_bonus",
        group="팩트 채점 공식",
        label="단일 템플릿 보너스",
        description="비코드 부품에 핵심 템플릿이 1개일 때 부여할 기초 품질 가점",
        value_type="float",
        default="1.20",
        min_val=0.00,
        max_val=2.50,
    ),
    ConfigFieldSpec(
        key="score.lightness.non_code_manifest_penalty",
        group="팩트 채점 공식",
        label="비코드 매니페스트 감점 계수",
        description="비코드 부품에 실제 패키지 매니페스트가 있을 때 등급당 감점",
        value_type="float",
        default="0.50",
        min_val=0.00,
        max_val=1.00,
    ),
    ConfigFieldSpec(
        key="score.maintenance.no_release_activity_base",
        group="팩트 채점 공식",
        label="릴리즈 미감지 기본 활성도",
        description="릴리즈/Changelog 미감지 시 유지보수 활성도 기본값",
        value_type="float",
        default="4.00",
        min_val=2.50,
        max_val=4.50,
    ),
    ConfigFieldSpec(
        key="dedup.cosine_threshold",
        group="검색 · 중복",
        label="중복 군집 코사인 임계치",
        description="4조건 중복 그룹핑 시 임베딩 유사도 기준",
        value_type="float",
        default="0.90",
        min_val=0.70,
        max_val=0.99,
    ),
    ConfigFieldSpec(
        key="search.bm25_k",
        group="검색 · 중복",
        label="FTS5 BM25 정규화 k",
        description="키워드 점수 포화 곡선 상수",
        value_type="float",
        default="2.0",
        min_val=0.5,
        max_val=10.0,
    ),
    ConfigFieldSpec(
        key="search.fusion_mode",
        group="검색 · 중복",
        label="하이브리드 결합 방식",
        description="검색 점수 결합 전략 (linear 또는 rrf)",
        value_type="choice",
        default="linear",
        choices=("linear", "rrf"),
    ),
)

SYSTEM_CONFIG_SPEC_MAP: dict[str, ConfigFieldSpec] = {s.key: s for s in SYSTEM_CONFIG_SPECS}

DEFAULT_SYSTEM_CONFIG: dict[str, str] = {s.key: s.default for s in SYSTEM_CONFIG_SPECS}


def validate_config_value(key: str, raw_value: str) -> str:
    """Validate and normalize a system_config value against SYSTEM_CONFIG_SPECS."""
    cleaned = raw_value.strip()
    spec = SYSTEM_CONFIG_SPEC_MAP.get(key)
    if spec is None:
        return cleaned
    if spec.value_type == "choice":
        if cleaned not in spec.choices:
            raise ValueError(f"Must be one of: {', '.join(spec.choices)}")
        return cleaned
    if spec.value_type == "text":
        if not cleaned:
            raise ValueError("Value must not be empty")
        return cleaned
    try:
        num = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"Expected a {spec.value_type} number") from exc
    if spec.value_type == "int":
        if not num.is_integer():
            raise ValueError("Expected an integer value")
        int_val = int(num)
        if spec.min_val is not None and int_val < int(spec.min_val):
            raise ValueError(f"Must be >= {int(spec.min_val)}")
        if spec.max_val is not None and int_val > int(spec.max_val):
            raise ValueError(f"Must be <= {int(spec.max_val)}")
        return str(int_val)
    if spec.min_val is not None and num < spec.min_val:
        raise ValueError(f"Must be >= {spec.min_val}")
    if spec.max_val is not None and num > spec.max_val:
        raise ValueError(f"Must be <= {spec.max_val}")
    return f"{num:g}" if "." not in cleaned else cleaned


class ScoringPolicy(_FrozenModel):
    """Runtime scoring and review thresholds loaded from system_config."""

    low_confidence_threshold: float = 0.65
    borderline_min_stars: int = 10_000
    borderline_min_score: float = 3.80
    borderline_margin: float = 0.10
    star_log_slope: float = 0.72
    star_weight: float = 0.60
    non_code_single_template_bonus: float = 1.20
    non_code_manifest_penalty: float = 0.50
    no_release_activity_base: float = 4.00

    @classmethod
    def from_config(cls, config_map: Mapping[str, str]) -> "ScoringPolicy":
        """Build a ScoringPolicy safely from system_config, clamping invalid values."""

        def _num(key: str, default: float) -> float:
            spec = SYSTEM_CONFIG_SPEC_MAP[key]
            raw = config_map.get(key, spec.default)
            try:
                val = float(str(raw).strip())
            except ValueError:
                return default
            if spec.min_val is not None:
                val = max(spec.min_val, val)
            if spec.max_val is not None:
                val = min(spec.max_val, val)
            return val

        return cls(
            low_confidence_threshold=_num("review.low_confidence_threshold", 0.65),
            borderline_min_stars=int(_num("review.borderline_min_stars", 10_000)),
            borderline_min_score=_num("review.borderline_min_score", 3.80),
            borderline_margin=_num("review.borderline_margin", 0.10),
            star_log_slope=_num("score.trend.star_log_slope", 0.72),
            star_weight=_num("score.trend.star_weight", 0.60),
            non_code_single_template_bonus=_num(
                "score.quality.non_code_single_template_bonus", 1.20
            ),
            non_code_manifest_penalty=_num("score.lightness.non_code_manifest_penalty", 0.50),
            no_release_activity_base=_num("score.maintenance.no_release_activity_base", 4.00),
        )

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
    "agent-harness",
    "claude-plugins",
    "gemini-cli",
    "skill-md",
    "agent-memory",
    "prompt-compression",
    "mcp-server",
    "browser-automation",
    "code-review",
    "agent-observability",
    "hardware-mcp",
    "design-system",
    "a2ui",
    "pixel-art",
    "game-assets",
    "ui-generator",
    "ocr",
    "pdf-parser",
    "vllm",
    "ollama",
    "inference-engine",
)

COMMUNITY_MIN_STARS = 1000
DEFAULT_COMMUNITY_SUBREDDITS = (
    "ClaudeAI,ClaudeCode,mcp,AI_Agents,cursor,GeminiAI,"
    "LocalLLaMA,ollama,gamedev,Unity3D,PixelArt,reactjs,"
    "embedded,programming,selfhosted"
)
DEFAULT_CURATED_FEEDS = (
    "GH Trending Weekly|https://mshibanami.github.io/GitHubTrendingRSS/weekly/all.xml\n"
    "GH Trending Monthly|https://mshibanami.github.io/GitHubTrendingRSS/monthly/all.xml\n"
    "GeekNews|https://news.hada.io/rss/news\n"
    "Simon Willison|https://simonwillison.net/atom/everything/\n"
    "Latent Space|https://www.latent.space/feed\n"
    "Changelog News|https://changelog.com/news/feed\n"
    "GitHub Blog AI|https://github.blog/ai-and-ml/feed/\n"
    "Trendshift|https://trendshift.io/\n"
    "GitTrend AI Agent|https://gittrend.io/best/ai-agent\n"
    "GitTrend AI Workflow|https://gittrend.io/best/ai-workflow\n"
    "GitTrend AI Skills|https://gittrend.io/best/ai-skills\n"
    "GitTrend AI Coding|https://gittrend.io/best/ai-coding-assistant\n"
    "GitTrend MCP|https://gittrend.io/best/mcp\n"
    "GitTrend Local LLM|https://gittrend.io/best/local-llm\n"
    "GitTrend AI Memory|https://gittrend.io/best/ai-memory\n"
    "GitTrend Headless Browser|https://gittrend.io/best/headless-browser\n"
    "GitTrend Game Dev|https://gittrend.io/best/game-development\n"
    "GitTrend UI Components|https://gittrend.io/best/ui-components\n"
    "GitTrend Design System|https://gittrend.io/best/design-system\n"
    "GitTrend IoT|https://gittrend.io/best/iot\n"
    "GitTrend Self-Hosted|https://gittrend.io/best/self-hosted\n"
    "GitTrend RAG|https://gittrend.io/best/rag\n"
    "GitTrend Static Analysis|https://gittrend.io/best/static-analysis\n"
    "GitTrend Rising|https://gittrend.io/rising"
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
    is_favorite: bool = False
    skill_audit: dict[str, Any] | None = None
    repo_health: RepoHealth = "ACTIVE"
    health_reason: str = ""
    hygiene_flags: list[str] = Field(default_factory=list)
    github_etag: str = ""
    repo_created_at: str | None = None
    repo_pushed_at: str | None = None
    metadata_refreshed_at: str | None = None
    ai_analyzed_at: str | None = None
    analyzed_commit_sha: str = ""
    readme_sha256: str = ""
    needs_reanalysis: bool = False
    stars_at_analysis: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    next_retry_at: str | None = None
    error_message: str = ""
    manual_summarized_at: str | None = None
    community_source: str = ""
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


TrendingPeriod = Literal["daily", "weekly", "monthly"]


class TrendingRepoItem(_FrozenModel):
    """Immutable snapshot entry parsed from GitHub Trending HTML."""

    period: TrendingPeriod
    rank: int = Field(ge=1)
    repo_id: str
    url: str
    description: str = ""
    language: str = "Unknown"
    stars: int = Field(default=0, ge=0)
    forks: int = Field(default=0, ge=0)
    stars_delta: int = Field(default=0, ge=0)
    fetched_at: str = ""
