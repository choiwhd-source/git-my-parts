"""Single-process ASGI application hosting the Web management console and remote /mcp."""

import asyncio
import hmac
import logging
import math
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from git_my_parts.collector.diagnostics import parse_github_repo_id
from git_my_parts.collector.evergreen import AwesomeSeedHarvester
from git_my_parts.collector.feeds import (
    FeedSource,
    parse_curated_feeds_config,
    serialize_curated_feeds_config,
)
from git_my_parts.collector.github_trending import (
    TRENDING_CACHE_TTL_HOURS,
    GitHubTrendingCollector,
    is_interest_trending_item,
    load_interest_filter_keywords,
)
from git_my_parts.collector.trending import GitHubRateLimitError
from git_my_parts.config import get_settings
from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import (
    GitHubApiMetadataFetcher,
    PartsMcpService,
    create_mcp_server,
)
from git_my_parts.models import (
    DEFAULT_COMMUNITY_SUBREDDITS,
    DEFAULT_CURATED_FEEDS,
    FEEDBACK_TAGS,
    SYSTEM_CONFIG_SPEC_MAP,
    SYSTEM_CONFIG_SPECS,
    TAXONOMY_L2_LABELS,
    TAXONOMY_L2_TO_L1,
    AdoptionStatus,
    ComponentType,
    PartRecord,
    PartReview,
    PartStatus,
    ScoringPolicy,
    TrendingPeriod,
    classify_org_tier,
    derive_taxonomy_l1,
    normalize_official_brand,
    validate_config_value,
)
from git_my_parts.scorer.self_audit import GeminiAuditAdvisor, SelfAuditEngine
from git_my_parts.scorer.self_healing import SelfHealingWorker, rescore_analyzed_facts
from git_my_parts.scorer.summarizer import parse_briefing_sections
from git_my_parts.storage.db import HYGIENE_SORT_KEYS, CatalogDB
from git_my_parts.web.metrics import (
    clamp_metrics_days,
    export_resource_csv,
    load_resource_samples,
    summarize_resource_samples,
)

_TEMPLATES_DIR = Path(__file__).with_name("templates")
_PUBLIC_PATHS = frozenset({"/health", "/login", "/logout"})
SESSION_COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 30


def _is_https_request(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def render_inline_code_html(text: str) -> Markup:
    """Escape text and render `inline code` spans with copy buttons safely."""
    parts = re.split(r"(`[^`\n]+`)", str(text or ""))
    out: list[str] = []
    for part in parts:
        if part.startswith("`") and part.endswith("`") and len(part) >= 2:
            escaped = str(escape(part[1:-1]))
            out.append(
                f'<code class="inline-cmd">{escaped}</code>'
                f'<button type="button" class="copy-mini" '
                f'data-copy="{escaped}" title="복사">복사</button>'
            )
        else:
            out.append(str(escape(part)))
    return Markup("".join(out))
DEFAULT_MAX_CONCURRENT_ANALYSES = 3
DEFAULT_ANALYZE_TIMEOUT_SECONDS = 90.0
ALLOWED_PER_PAGE = (25, 50, 100)
DEFAULT_PER_PAGE = 25
AUTO_RESCORE_CONFIG_KEYS = frozenset(
    {
        "score.trend.star_log_slope",
        "score.trend.star_weight",
        "score.lightness.non_code_manifest_penalty",
    }
)
DEFERRED_SCORE_CONFIG_KEYS = frozenset(
    {
        "score.maintenance.no_release_activity_base",
        "score.quality.non_code_single_template_bonus",
    }
)
logger = logging.getLogger("uvicorn.error")


def _parse_positive_int(raw: str, default: int) -> int:
    try:
        val = int(raw.strip())
    except (ValueError, AttributeError):
        return default
    return val if val >= 1 else default


def _build_page_numbers(current_page: int, total_pages: int) -> list[int | None]:
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages: list[int | None] = [1]
    left = max(2, current_page - 2)
    right = min(total_pages - 1, current_page + 2)
    if left > 2:
        pages.append(None)
    pages.extend(range(left, right + 1))
    if right < total_pages - 1:
        pages.append(None)
    pages.append(total_pages)
    return pages


def _split_lines(raw: str) -> list[str]:
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


_USER_EXCLUDED_REASONS = frozenset({"user_excluded", "marked_collection_noise"})


def get_display_status(part: PartRecord) -> str:
    """Return UI display status, separating user-excluded items from AI-skipped ones."""
    if part.status == "SKIPPED" and (part.drop_reason or "").strip() in _USER_EXCLUDED_REASONS:
        return "EXCLUDED"
    return part.status


# code -> (label, CSS color variable, tooltip). Keys are case-sensitive: health vs reason.
_HYGIENE_LABELS: dict[str, tuple[str, str, str]] = {
    "ACTIVE": ("정상", "ok", "검색에 정상 노출"),
    "STALE": ("노후화", "warn", "메타 90일 초과, 코드 365일 미커밋 또는 보호 레포 접근 불가"),
    "PROBATION": ("신생 관찰", "accent", "생성 30일 미만 관찰 대상"),
    "ARCHIVED": ("아카이브", "muted", "GitHub 아카이브 저장소"),
    "SUNSET": ("퇴출", "muted", "검색에서 제외"),
    "QUARANTINED": ("보안 격리", "bad", "보안 위험으로 격리"),
    "security_high": ("보안 고위험", "bad", "보안 스캔 HIGH 감지"),
    "manual_keep": ("수동 예외 승인", "muted", "사용자가 KEEP 처리"),
    "manual_sunset": ("수동 퇴출", "muted", "사용자가 일괄 퇴출"),
    "manual_unquarantine": ("수동 격리 해제", "muted", "사용자가 격리 해제"),
    "http_404": ("삭제·비공개(404)", "warn", "GitHub에서 찾을 수 없음"),
    "http_451_dmca": ("DMCA 차단(451)", "warn", "법적 사유로 GitHub 접근 차단"),
    "archived": ("GitHub 아카이브", "muted", "저장소 소유자가 아카이브 처리"),
    "user_dropped_security_risk": ("사용자 제외: 보안", "bad", "리뷰에서 보안 위험으로 DROPPED"),
    "user_dropped_broken": ("사용자 제외: 고장", "muted", "리뷰에서 동작 불가로 DROPPED"),
    "new_repo_probation": ("생성 30일 미만", "accent", "신생 저장소 관찰 기간"),
    "probation_graduated": ("관찰 통과", "ok", "생성 30일 경과"),
    "metadata_stale": ("메타 장기 미갱신", "warn", "메타 동기화 90일 초과"),
    "inactive_code_repo": ("장기 미커밋", "warn", "코드 저장소 365일 초과 미커밋"),
    "ZOMBIE_HYPE": ("반짝 유행 의심", "warn", "초기 급등 뒤 후속 활동 없음"),
    "CORE_PATHS_DRIFTED": ("핵심 경로 변경", "review", "핵심 파일 경로가 이동·삭제됨"),
    "README_HIDDEN_UNICODE": ("숨은 문자", "warn", "일반 문서에서 비가시 유니코드 감지"),
    "NO_LICENSE_BINARY": ("라이선스 없는 바이너리", "warn", "라이선스 없이 바이너리 포함"),
    "LOW_ENGAGEMENT_RATIO": ("참여율 낮음", "warn", "star 대비 fork 비율이 낮음"),
    "NEEDS_REANALYSIS": ("재분석 대기", "review", "내용이 바뀌어 AI 재분석 필요"),
}


def hygiene_badge(code: str) -> Markup:
    """Render a health, reason, or flag code as a Korean badge with a tooltip."""
    label, color, tip = _HYGIENE_LABELS.get(code, (code, "muted", ""))
    return Markup(
        '<span class="badge" style="margin-right:4px;border-color:var(--{0});'
        'color:var(--{0});" title="{1}">{2}</span>'
    ).format(color, f"{code}: {tip}" if tip else code, label)


def _safe_next_url(next_url: str, default: str) -> str:
    clean = next_url.strip()
    if clean.startswith("/") and not clean.startswith("//"):
        return clean
    return default


def _is_trending_cache_stale(fetched_at: str) -> bool:
    if not fetched_at:
        return True
    try:
        dt = datetime.strptime(fetched_at[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return True
    age_hours = (datetime.now(UTC) - dt).total_seconds() / 3600.0
    return age_hours >= TRENDING_CACHE_TTL_HOURS


def _normalize_trending_period(raw: str) -> TrendingPeriod:
    if raw == "weekly":
        return "weekly"
    if raw == "monthly":
        return "monthly"
    return "daily"


_PERIOD_LABELS: dict[TrendingPeriod, str] = {
    "daily": "today",
    "weekly": "this week",
    "monthly": "this month",
}
_PERIOD_KO_LABELS: dict[TrendingPeriod, str] = {
    "daily": "일간 (Daily)",
    "weekly": "주간 (Weekly)",
    "monthly": "월간 (Monthly)",
}
_PERIOD_DAYS: dict[TrendingPeriod, int] = {
    "daily": 1,
    "weekly": 7,
    "monthly": 30,
}


def _tokens_match(provided: str, expected: str) -> bool:
    """Constant-time UTF-8 safe token comparison (handles non-ASCII input safely)."""
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


_STAGE2_REASON_MAP: dict[str, str] = {
    "archived": "보관(Archived) 처리된 저장소입니다.",
    "below_min_stars": "최소 스타 수 게이트 기준에 미달했습니다.",
    "awesome_link_list": "외부 저장소 링크 모음집(Awesome 북마크 리스트)으로 판정되었습니다.",
    "empty_or_minimal_repo": "분석할 코드·프롬프트·문서 파일이 너무 적습니다.",
}


DEFAULT_VALUABLE_THRESHOLD_PCT = 70
_DROP_THRESHOLD_RE = re.compile(r"<\s*([0-9]+(?:\.[0-9]+)?)")
_NON_EN_KO_RE = re.compile(r"non_en_ko_dominant\((desc|readme)_ratio=([0-9.]+),foreign=(\d+)\)")


def explain_drop_reason(part: PartRecord) -> dict[str, Any] | None:
    """Build a zero-token Korean diagnostic explanation for a SKIPPED catalog record."""
    if part.status != "SKIPPED":
        return None

    raw_reason = (part.drop_reason or "").strip()
    stage = part.drop_stage or "STAGE_3_DECISION"
    bullets: list[str] = []

    if raw_reason == "user_excluded":
        return {
            "stage_label": "사용자 영구 제외",
            "summary": "사용자가 영구 제외하여 재수집이 차단되었습니다.",
            "raw_reason": raw_reason,
            "bullets": [
                "MCP 검색과 ANALYZED 목록에서 제외되며 일일 크롤링에서도 재수집되지 않습니다. "
                "필요 시 수동 구제로 복원할 수 있습니다."
            ],
        }

    if raw_reason == "marked_collection_noise":
        return {
            "stage_label": "사용자 피드백 차단",
            "summary": "사용자가 수집 노이즈(오탐)로 표시하여 제외되었습니다.",
            "raw_reason": raw_reason,
            "bullets": ["실사용 리뷰의 '수집 노이즈(오탐)' 태그에 의해 SKIPPED 처리되었습니다."],
        }

    if stage == "STAGE_2_STATIC":
        if raw_reason.startswith("non_en_ko_dominant"):
            summary = "영어·한국어 본문 점유율 기준 미달 (70% 미만)"
            lang_match = _NON_EN_KO_RE.search(raw_reason)
            if lang_match is not None:
                scope, ratio_str, foreign_str = lang_match.groups()
                scope_label = "저장소 설명(description)" if scope == "desc" else "README 본문"
                pct = round(float(ratio_str) * 100)
                bullets.append(
                    f"{scope_label}의 영어·한국어 점유율이 {pct}%로 기준(70%) 미만이며 "
                    f"비타겟 외국어 문자가 {foreign_str}자 감지되었습니다."
                )
            else:
                bullets.append(
                    "저장소 설명 또는 README 본문의 영어·한국어 점유율이 "
                    "70% 미만으로 자동 제외되었습니다."
                )
        elif raw_reason.startswith("blocked_keyword"):
            summary = "제외 키워드 매칭으로 차단됨 (0토큰)"
            kw = raw_reason[len("blocked_keyword(") : -1] if raw_reason.endswith(")") else ""
            bullets.append(
                f"설정된 제외 키워드({kw or 'blocked_keywords'})가 저장소 메타·본문에 매칭되어 "
                "AI 호출 전 자동 제외되었습니다."
            )
        else:
            summary = _STAGE2_REASON_MAP.get(
                raw_reason,
                f"2단계 정적 필터에서 제외되었습니다 ({raw_reason or '기준 미달'}).",
            )
            if raw_reason == "below_min_stars":
                bullets.append(
                    f"현재 스타 {part.static_metrics.stars:,}개로 수집 최소 기준을 넘지 못했습니다."
                )
            elif raw_reason == "awesome_link_list":
                bullets.append(
                    "독립 부품이 아닌 링크 모음집(Seed List)으로 분류되어 "
                    "설정 페이지의 Awesome 씨앗 목록에 자동 편입되었습니다."
                )
        return {
            "stage_label": "2단계 정적 필터 (0토큰)",
            "summary": summary,
            "raw_reason": raw_reason or stage,
            "bullets": bullets,
        }

    prob_pct = round(part.is_valuable_prob * 100)
    thresh_pct = DEFAULT_VALUABLE_THRESHOLD_PCT
    thresh_match = _DROP_THRESHOLD_RE.search(raw_reason)
    if thresh_match is not None:
        parsed = float(thresh_match.group(1))
        if 0.0 < parsed <= 1.0:
            thresh_pct = round(parsed * 100)
    if "is_valuable_prob" in raw_reason or part.is_valuable_prob < 0.70:
        summary = f"AI 실무 가치 미달 ({prob_pct}% < {thresh_pct}%)"
        bullets.append(
            f"AI({part.analyzed_by or 'Decision'})가 과장 광고·래퍼가 아닌 "
            f"실질 개발/스킬 가치 확률을 {prob_pct}%로 판정했습니다 (통과 기준 {thresh_pct}%)."
        )
    else:
        summary = f"3단계 AI 정성 판정에서 제외됨 ({raw_reason or '기준 미달'})"

    if not part.is_standalone_component:
        bullets.append("독립 부품 추출 부적합 (is_standalone_component = False)")
    if part.static_metrics.dependency_weight >= 4:
        dep_info = (
            part.static_metrics.dependency_summary
            or f"무게 {part.static_metrics.dependency_weight}"
        )
        bullets.append(f"의존성 무거움 ({dep_info}, 가벼움 {part.scores.lightness:.1f}/5.0)")

    low_metrics: list[str] = []
    if part.scores.performance < 3.5:
        low_metrics.append(f"성능·실효성 {part.scores.performance:.2f}")
    if part.scores.compatibility < 3.5:
        low_metrics.append(f"호환성 {part.scores.compatibility:.2f}")
    if part.scores.quality < 3.5:
        low_metrics.append(f"품질 {part.scores.quality:.2f}")
    if part.scores.future_value < 3.5:
        low_metrics.append(f"미래가치 {part.scores.future_value:.2f}")
    if low_metrics:
        bullets.append(f"낮은 정성 지표: {', '.join(low_metrics)}")

    if part.static_metrics.stars >= 10000 and part.scores.total_score >= 3.5:
        bullets.append(
            f"스타({part.static_metrics.stars:,}★) 덕분에 "
            f"총점({part.scores.total_score:.2f})은 높지만 실무 가치 게이트를 넘지 못했습니다."
        )

    return {
        "stage_label": "3단계 AI 정성 게이트",
        "summary": summary,
        "raw_reason": raw_reason or stage,
        "bullets": bullets,
    }


def explain_review_reason(
    part: PartRecord, *, low_confidence_threshold: float = 0.65
) -> dict[str, str] | None:
    """Build a zero-token Korean explanation of why a record is flagged needs_review."""
    if not part.needs_review:
        return None
    conf_pct = round(part.scores.confidence * 100)
    thresh_pct = round(low_confidence_threshold * 100)
    has_security = bool(part.skill_audit and part.skill_audit.get("has_high_risk_security"))
    low_conf = part.scores.confidence < low_confidence_threshold
    reasons: list[str] = []
    notes: list[str] = []
    if has_security:
        reasons.append("스킬 보안 정적 진단 고위험 경고")
        notes.append("스킬 보안 정적 진단에서 고위험 경고가 감지되어 검토 표시가 붙었습니다.")
    if low_conf:
        reasons.append(f"AI 확신도 {conf_pct}% (< {thresh_pct}%)")
        notes.append(f"AI 확신도가 {thresh_pct}% 미만이어서 검토 표시가 붙었습니다.")
    if not reasons:
        reasons.append(f"경계선 자동 승격 또는 수동 확인 필요 (AI 확신도 {conf_pct}%)")
        notes.append("실무 가치 경계선에서 자동 승격되어 사람의 확인이 필요합니다.")
    notes.append("요약·분류가 적절하면 [검토 완료]를 누르거나 수정 후 저장하세요.")
    return {
        "short_label": " · ".join(reasons),
        "title": " / ".join(reasons),
        "description": " ".join(notes),
    }


def _part_analyze_payload(part: PartRecord) -> dict[str, Any]:
    """Build JSON payload for inline dashboard row updates after analysis."""
    drop_info = explain_drop_reason(part) if part.status == "SKIPPED" else None
    return {
        "repo_id": part.repo_id,
        "status": part.status,
        "display_status": get_display_status(part),
        "component_type": part.component_type,
        "total_score": round(part.scores.total_score, 2),
        "one_line_pitch": part.one_line_pitch,
        "drop_reason": part.drop_reason,
        "drop_summary": drop_info["summary"] if drop_info else "",
        "drop_stage_label": drop_info["stage_label"] if drop_info else "",
        "needs_review": part.needs_review,
        "confidence_pct": round(part.scores.confidence * 100),
        "detail_url": f"/parts/{part.repo_id}",
    }


def create_web_app(
    *,
    db: CatalogDB | None = None,
    service: PartsMcpService | None = None,
    bearer_token: str | None = None,
    max_concurrent_analyses: int = DEFAULT_MAX_CONCURRENT_ANALYSES,
    analyze_timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
    trending_transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build the unified FastAPI + FastMCP ASGI application."""
    settings = get_settings()
    if db is None:
        db = CatalogDB(db_path=settings.db_path, busy_timeout_ms=settings.busy_timeout_ms)
        db.initialize()

    if service is None:
        cache = LocalLruCache(
            cache_dir=settings.cache_dir,
            max_bytes=settings.cache_max_mb * 1024 * 1024,
        )
        fetcher = CodeFetcher(cache=cache, github_token=settings.github_token)
        embedder = None
        manual_analyzer = None
        if settings.gemini_api_key:
            from git_my_parts.pipeline import RepoPipeline

            pipeline = RepoPipeline(
                db=db,
                gemini_api_key=settings.gemini_api_key,
                github_token=settings.github_token,
            )
            embedder = pipeline.embedder
            manual_analyzer = pipeline

        service = PartsMcpService(
            db=db,
            fetcher=fetcher,
            embedder=embedder,
            metadata_fetcher=GitHubApiMetadataFetcher(github_token=settings.github_token),
            manual_analyzer=manual_analyzer,
        )

    expected_token = (
        bearer_token
        if bearer_token is not None
        else (settings.mcp_bearer_token or settings.web_admin_token)
    )

    mcp = create_mcp_server(service=service)
    mcp_app = mcp.http_app(path="/", transport="http", stateless_http=True)

    app = FastAPI(title="git-my-parts", lifespan=mcp_app.lifespan)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.filters["inline_code"] = render_inline_code_html
    templates.env.globals["hygiene_badge"] = hygiene_badge
    analyze_semaphore = asyncio.Semaphore(max(1, max_concurrent_analyses))
    in_flight_repos: set[str] = set()
    effective_timeout = max(0.01, analyze_timeout_seconds)

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next: Any) -> Response:
        if request.url.path.startswith("/.well-known/"):
            return _apply_security_headers(JSONResponse({"detail": "Not Found"}, status_code=404))
        if not expected_token or request.url.path in _PUBLIC_PATHS:
            return _apply_security_headers(await call_next(request))

        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        cookie_token = request.cookies.get("gmp_session", "")

        is_valid = (
            bool(token) and _tokens_match(token, expected_token)
        ) or (
            bool(cookie_token) and _tokens_match(cookie_token, expected_token)
        )
        if is_valid:
            return _apply_security_headers(await call_next(request))

        if request.url.path.startswith("/mcp") or request.method != "GET":
            return _apply_security_headers(
                JSONResponse({"detail": "Unauthorized"}, status_code=401)
            )
        return _apply_security_headers(RedirectResponse(url="/login", status_code=303))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        stats = db.get_catalog_stats()
        return {"status": "ok", "parts_total": stats["total"], "analyzed": stats["analyzed"]}

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        return templates.TemplateResponse(request, "login.html", {"error": ""})

    @app.post("/login")
    async def login_submit(request: Request, token: str = Form(...)) -> Response:
        if expected_token and not _tokens_match(token.strip(), expected_token):
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": "토큰이 올바르지 않습니다."},
                status_code=401,
            )
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie(
            "gmp_session",
            token.strip(),
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            max_age=SESSION_COOKIE_MAX_AGE_SECONDS,
        )
        return resp

    @app.post("/logout")
    async def logout() -> Response:
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie("gmp_session", path="/", samesite="lax")
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        q: str = "",
        status: str = "",
        component_type: str = "",
        min_stars: int = 0,
        needs_review: str = "",
        favorite: str = "",
        source: str = "",
        org_tier: str = "",
        org_brand: str = "",
        sort: str = "added",
        page: str = "1",
        per_page: str = str(DEFAULT_PER_PAGE),
        error: str = "",
    ) -> Response:
        valid_org_tier = (
            org_tier if org_tier in {"official", "verified", "official_or_verified"} else ""
        )
        valid_org_brand = normalize_official_brand(org_brand)
        if valid_org_brand and not valid_org_tier:
            valid_org_tier = "official"
        per_page_int = _parse_positive_int(per_page, DEFAULT_PER_PAGE)
        if per_page_int not in ALLOWED_PER_PAGE:
            per_page_int = DEFAULT_PER_PAGE

        total_matched = db.count_parts(
            status=status or None,
            component_type=component_type or None,
            needs_review=True if needs_review == "1" else None,
            favorite=True if favorite == "1" else None,
            min_stars=min_stars,
            query=q or None,
            include_excluded=(status == "EXCLUDED"),
            source_track=source or None,
            org_tier=valid_org_tier or None,
            org_brand=valid_org_brand or None,
        )
        total_pages = max(1, math.ceil(total_matched / per_page_int))
        safe_page = max(1, min(_parse_positive_int(page, 1), total_pages))
        offset = (safe_page - 1) * per_page_int

        parts = db.list_parts(
            status=status or None,
            component_type=component_type or None,
            needs_review=True if needs_review == "1" else None,
            favorite=True if favorite == "1" else None,
            min_stars=min_stars,
            query=q or None,
            limit=per_page_int,
            offset=offset,
            include_excluded=(status == "EXCLUDED"),
            source_track=source or None,
            org_tier=valid_org_tier or None,
            org_brand=valid_org_brand or None,
            sort_by=sort,
        )
        org_badges = {p.repo_id: classify_org_tier(p.repo_id) for p in parts}
        show_brand_bar = valid_org_tier in {"official", "official_or_verified"} or bool(
            valid_org_brand
        )
        official_brand_counts = (
            db.get_official_brand_counts(include_excluded=(status == "EXCLUDED"))
            if show_brand_bar
            else []
        )
        official_total_count = sum(cnt for _, cnt in official_brand_counts)
        stats = db.get_catalog_stats()
        drop_explanations = {
            p.repo_id: info
            for p in parts
            if p.status == "SKIPPED" and (info := explain_drop_reason(p)) is not None
        }
        display_statuses = {p.repo_id: get_display_status(p) for p in parts}
        review_threshold = ScoringPolicy.from_config(
            db.list_all_config()
        ).low_confidence_threshold
        review_explanations = {
            p.repo_id: info
            for p in parts
            if (info := explain_review_reason(p, low_confidence_threshold=review_threshold))
            is not None
        }
        def page_url(target_page: int) -> str:
            params: dict[str, str | int] = {"page": target_page, "per_page": per_page_int}
            if q:
                params["q"] = q
            if status:
                params["status"] = status
            if component_type:
                params["component_type"] = component_type
            if min_stars:
                params["min_stars"] = min_stars
            if needs_review == "1":
                params["needs_review"] = "1"
            if favorite == "1":
                params["favorite"] = "1"
            if source:
                params["source"] = source
            if valid_org_tier:
                params["org_tier"] = valid_org_tier
            if valid_org_brand:
                params["org_brand"] = valid_org_brand
            if sort and sort != "added":
                params["sort"] = sort
            return f"/?{urlencode(params)}"

        start_idx = offset + 1 if total_matched > 0 else 0
        end_idx = min(offset + len(parts), total_matched)
        pagination = {
            "page": safe_page,
            "per_page": per_page_int,
            "total_matched": total_matched,
            "total_pages": total_pages,
            "start_idx": start_idx,
            "end_idx": end_idx,
            "has_prev": safe_page > 1,
            "has_next": safe_page < total_pages,
            "page_numbers": _build_page_numbers(safe_page, total_pages),
            "page_url": page_url,
        }

        base_view_params: dict[str, str | int] = {}
        if sort and sort != "added":
            base_view_params["sort"] = sort
        if per_page_int != DEFAULT_PER_PAGE:
            base_view_params["per_page"] = per_page_int

        def card_url(target_status: str = "", target_needs_review: bool = False) -> str:
            params = dict(base_view_params)
            if target_status:
                params["status"] = target_status
            if target_needs_review:
                params["needs_review"] = "1"
            return f"/?{urlencode(params)}" if params else "/"

        def brand_url(target_brand: str = "") -> str:
            params: dict[str, str | int] = {"org_tier": "official"}
            if target_brand:
                params["org_brand"] = target_brand
            if q:
                params["q"] = q
            if status:
                params["status"] = status
            if component_type:
                params["component_type"] = component_type
            if min_stars:
                params["min_stars"] = min_stars
            if needs_review == "1":
                params["needs_review"] = "1"
            if source:
                params["source"] = source
            if sort and sort != "added":
                params["sort"] = sort
            if per_page_int != DEFAULT_PER_PAGE:
                params["per_page"] = per_page_int
            return f"/?{urlencode(params)}"

        reset_url = card_url()
        all_active = not status and needs_review != "1"
        stat_cards = [
            {
                "key": "all",
                "label": "ALL",
                "count": stats["total"],
                "color": "var(--accent)",
                "active": all_active,
                "url": reset_url,
            },
            {
                "key": "ANALYZED",
                "label": "ANALYZED",
                "count": stats["analyzed"],
                "color": "var(--ok)",
                "active": status == "ANALYZED" and needs_review != "1",
                "url": reset_url
                if (status == "ANALYZED" and needs_review != "1")
                else card_url("ANALYZED"),
            },
            {
                "key": "needs_review",
                "label": "REVIEW",
                "count": stats["needs_review"],
                "color": "var(--review)",
                "active": needs_review == "1" and not status,
                "url": reset_url
                if (needs_review == "1" and not status)
                else card_url(target_needs_review=True),
            },
            {
                "key": "PENDING",
                "label": "PENDING",
                "count": stats["pending"],
                "color": "var(--warn)",
                "active": status == "PENDING" and needs_review != "1",
                "url": reset_url
                if (status == "PENDING" and needs_review != "1")
                else card_url("PENDING"),
            },
            {
                "key": "SKIPPED",
                "label": "SKIPPED",
                "count": stats["skipped"],
                "color": "var(--muted)",
                "active": status == "SKIPPED" and needs_review != "1",
                "url": reset_url
                if (status == "SKIPPED" and needs_review != "1")
                else card_url("SKIPPED"),
            },
            {
                "key": "EXCLUDED",
                "label": "EXCLUDED",
                "count": stats["excluded"],
                "color": "#f472b6",
                "active": status == "EXCLUDED" and needs_review != "1",
                "url": reset_url
                if (status == "EXCLUDED" and needs_review != "1")
                else card_url("EXCLUDED"),
            },
        ]
        has_active_filters = bool(
            q
            or status
            or component_type
            or source
            or valid_org_tier
            or valid_org_brand
            or min_stars > 0
            or needs_review == "1"
        )
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "parts": parts,
                "briefings": {
                    p.repo_id: parse_briefing_sections(p.problem_solved) for p in parts
                },
                "org_badges": org_badges,
                "official_brand_counts": official_brand_counts,
                "official_total_count": official_total_count,
                "brand_url": brand_url,
                "stats": stats,
                "stat_cards": stat_cards,
                "has_active_filters": has_active_filters,
                "reset_url": reset_url,
                "drop_explanations": drop_explanations,
                "display_statuses": display_statuses,
                "review_explanations": review_explanations,
                "q": q,
                "status": status,
                "component_type": component_type,
                "min_stars": min_stars,
                "needs_review": needs_review == "1",
                "favorite": favorite == "1",
                "source": source,
                "org_tier": valid_org_tier,
                "org_brand": valid_org_brand,
                "sort": sort,
                "per_page": per_page_int,
                "allowed_per_page": ALLOWED_PER_PAGE,
                "pagination": pagination,
                "error": error,
            },
        )

    @app.get("/trends", response_class=HTMLResponse)
    async def trends_page(
        request: Request,
        view: str = "github",
        period: str = "daily",
        match: str = "all",
        lang: str = "",
        interest: str = "",
        error: str = "",
    ) -> Response:
        safe_view = "catalog" if view == "catalog" else "github"
        safe_period = _normalize_trending_period(period)
        safe_match = match if match in {"all", "matched", "unmatched"} else "all"
        safe_lang = lang.strip()
        safe_interest = interest == "1"
        warning = ""
        fetched_at = ""
        period_label = _PERIOD_LABELS[safe_period]
        period_ko = _PERIOD_KO_LABELS[safe_period]
        digest_days = _PERIOD_DAYS[safe_period]

        collector = GitHubTrendingCollector(db=db, transport=trending_transport)
        cards: list[dict[str, Any]] = []
        top_languages: list[tuple[str, int]] = []
        total_items = 0
        matched_count = 0
        interest_count = 0

        if safe_view == "github":
            items, fetched_at = db.list_trending_snapshot(safe_period)
            if not items or _is_trending_cache_stale(fetched_at):
                try:
                    fresh = await collector.fetch_period(safe_period)
                    if fresh:
                        items, fetched_at = db.list_trending_snapshot(safe_period)
                    elif not items:
                        warning = (
                            "GitHub Trending 데이터를 파싱하지 못했습니다. "
                            "잠시 후 다시 시도해 주세요."
                        )
                except Exception as exc:
                    if items:
                        warning = f"실시간 갱신에 실패하여 이전 캐시를 표시합니다. ({exc})"
                    else:
                        warning = f"GitHub Trending을 불러오지 못했습니다. ({exc})"

            total_items = len(items)
            parts_map = db.get_parts_by_repo_ids([it.repo_id for it in items])
            interest_kws, blocked_kws = load_interest_filter_keywords(db)
            lang_counter: Counter[str] = Counter()
            md_lines = [f"# GitHub Trending — {period_ko}", ""]
            if fetched_at:
                md_lines.append(f"_기준 시각 (UTC): {fetched_at}_")
                md_lines.append("")

            for item in items:
                if item.language and item.language != "Unknown":
                    lang_counter[item.language] += 1
                part = parts_map.get(item.repo_id.lower())
                is_matched = part is not None
                if is_matched:
                    matched_count += 1
                is_interest = is_interest_trending_item(item, interest_kws, blocked_kws)
                if is_interest:
                    interest_count += 1
                if safe_interest and not is_interest:
                    continue
                if safe_match == "matched" and not is_matched:
                    continue
                if safe_match == "unmatched" and is_matched:
                    continue
                if safe_lang and item.language.lower() != safe_lang.lower():
                    continue
                org_tier, org_brand = classify_org_tier(item.repo_id)
                cards.append(
                    {
                        "rank": item.rank,
                        "repo_id": item.repo_id,
                        "url": item.url,
                        "description": item.description,
                        "language": item.language,
                        "stars": item.stars,
                        "forks": item.forks,
                        "stars_delta": item.stars_delta,
                        "part": part,
                        "is_interest": is_interest,
                        "org_tier": org_tier,
                        "org_brand": org_brand,
                    }
                )
                delta_txt = f"+{item.stars_delta:,}★ {period_label}" if item.stars_delta else ""
                summary_txt = (
                    part.one_line_pitch
                    if part and part.one_line_pitch
                    else (item.description or "")
                )
                md_lines.append(
                    f"{item.rank}. [{item.repo_id}]({item.url}) "
                    f"(★ {item.stars:,}{', ' + delta_txt if delta_txt else ''})"
                )
                if summary_txt:
                    md_lines.append(f"   - {summary_txt}")
            top_languages = lang_counter.most_common(6)
            digest_markdown = "\n".join(md_lines)
        else:
            digest_parts = db.list_catalog_digest(days=digest_days, limit=30)
            total_items = len(digest_parts)
            matched_count = total_items
            md_lines = [f"# 내 수집 다이제스트 — 최근 {digest_days}일", ""]
            for idx, part in enumerate(digest_parts, start=1):
                org_tier, org_brand = classify_org_tier(part.repo_id)
                cards.append(
                    {
                        "rank": idx,
                        "repo_id": part.repo_id,
                        "url": part.url,
                        "description": "",
                        "language": part.static_metrics.main_language,
                        "stars": part.static_metrics.stars,
                        "forks": part.static_metrics.forks,
                        "stars_delta": 0,
                        "part": part,
                        "org_tier": org_tier,
                        "org_brand": org_brand,
                    }
                )
                md_lines.append(
                    f"{idx}. [{part.repo_id}]({part.url}) "
                    f"(점수 {part.scores.total_score:.2f}, ★ {part.static_metrics.stars:,})"
                )
                if part.one_line_pitch:
                    md_lines.append(f"   - {part.one_line_pitch}")
            digest_markdown = "\n".join(md_lines)

        def trends_url(**overrides: str) -> str:
            params: dict[str, str] = {
                "view": safe_view,
                "period": safe_period,
            }
            if safe_view == "github":
                if safe_match != "all":
                    params["match"] = safe_match
                if safe_lang:
                    params["lang"] = safe_lang
                if safe_interest:
                    params["interest"] = "1"
            for k, v in overrides.items():
                if v:
                    params[k] = v
                else:
                    params.pop(k, None)
            if params.get("view") == "catalog":
                params.pop("match", None)
                params.pop("lang", None)
                params.pop("interest", None)
            return "/trends?" + urlencode(params)

        return templates.TemplateResponse(
            request,
            "trends.html",
            {
                "view": safe_view,
                "period": safe_period,
                "period_label": period_label,
                "period_ko": period_ko,
                "digest_days": digest_days,
                "match": safe_match,
                "lang": safe_lang,
                "interest": safe_interest,
                "interest_count": interest_count,
                "cards": cards,
                "total_items": total_items,
                "matched_count": matched_count,
                "unmatched_count": max(0, total_items - matched_count),
                "fetched_at": fetched_at,
                "top_languages": top_languages,
                "warning": warning,
                "error": error,
                "digest_markdown": digest_markdown,
                "current_url": trends_url(),
                "trends_url": trends_url,
            },
        )

    @app.post("/trends/refresh")
    async def trends_refresh(period: str = Form("daily")) -> Response:
        safe_period = _normalize_trending_period(period)
        collector = GitHubTrendingCollector(db=db, transport=trending_transport)
        counts = await collector.refresh_all()
        if counts.get(safe_period, 0) == 0:
            msg = quote(f"{_PERIOD_KO_LABELS[safe_period]} 갱신에 실패하여 기존 캐시를 유지합니다.")
            return RedirectResponse(
                url=f"/trends?period={safe_period}&error={msg}",
                status_code=303,
            )
        return RedirectResponse(url=f"/trends?period={safe_period}", status_code=303)

    @app.post("/manual")
    async def add_manual(
        url: str = Form(...),
        analyze_now: str = Form(""),
        next_url: str = Form(""),
    ) -> Response:
        raw = url.strip()
        if raw and "://" not in raw and "/" not in raw:
            return RedirectResponse(url=f"/?q={quote(raw)}", status_code=303)
        try:
            result = await service.add_manual_repo(
                url=raw, analyze_now=analyze_now == "1"
            )
        except ValueError as exc:
            return RedirectResponse(url=f"/?error={quote(str(exc))}", status_code=303)
        if result.get("already_existed") and result.get("previous_status") == "ANALYZED":
            notice = "manual_exists"
        elif result.get("already_existed"):
            notice = "manual_reanalyzed"
        else:
            notice = "manual_new"
        target = _safe_next_url(
            next_url,
            f"/parts/{result['repo_id']}?notice={notice}",
        )
        return RedirectResponse(
            url=target,
            status_code=303,
        )

    @app.post("/pending/heal")
    async def heal_pending(limit: int = Form(3)) -> Response:
        if service.manual_analyzer is None:
            raise HTTPException(status_code=501, detail="Heal requires GEMINI_API_KEY")
        worker = SelfHealingWorker(db=db, pipeline=service.manual_analyzer)  # type: ignore[arg-type]
        await worker.process_pending_queue(limit=max(1, min(10, limit)))
        return RedirectResponse(url="/", status_code=303)

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_page(request: Request) -> Response:
        report = await SelfAuditEngine(db=db).run(use_ai=False)
        return templates.TemplateResponse(request, "audit.html", {"report": report})

    @app.post("/audit/ai", response_class=HTMLResponse)
    async def audit_ai_page(request: Request) -> Response:
        advisor = None
        if settings.gemini_api_key:
            from google import genai

            advisor = GeminiAuditAdvisor(genai.Client(api_key=settings.gemini_api_key))
        report = await SelfAuditEngine(db=db, advisor=advisor).run(use_ai=advisor is not None)
        return templates.TemplateResponse(request, "audit.html", {"report": report})

    @app.get("/system", response_class=HTMLResponse)
    async def system_page(request: Request, days: int = 7) -> Response:
        clamped = clamp_metrics_days(days)
        metrics_dir = db.db_path.parent / "metrics"
        samples = load_resource_samples(metrics_dir, days=clamped)
        report = summarize_resource_samples(samples, days=clamped)
        return templates.TemplateResponse(
            request,
            "system.html",
            {"report": report, "days": clamped},
        )

    @app.get("/api/metrics")
    async def api_metrics(days: int = 30) -> Response:
        clamped = clamp_metrics_days(days)
        metrics_dir = db.db_path.parent / "metrics"
        samples = load_resource_samples(metrics_dir, days=clamped)
        return JSONResponse(summarize_resource_samples(samples, days=clamped))

    @app.get("/api/metrics/csv")
    async def api_metrics_csv(days: int = 30) -> Response:
        clamped = clamp_metrics_days(days)
        metrics_dir = db.db_path.parent / "metrics"
        samples = load_resource_samples(metrics_dir, days=clamped)
        return Response(
            content=export_resource_csv(samples),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="gmp_resources_{clamped}d.csv"'
            },
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(
        request: Request,
        tab: str = "sources",
        harvest_notice: str = "",
        missed_status: str = "OPEN",
    ) -> Response:
        active_tab = tab if tab in {"sources", "keywords", "scoring", "missed"} else "sources"
        normalized_missed_status = missed_status.upper()
        if normalized_missed_status not in {"OPEN", "RESOLVED", "ALL"}:
            normalized_missed_status = "OPEN"
        raw_configs = db.list_all_config()
        grouped: dict[str, list[dict[str, object]]] = {}
        for spec in SYSTEM_CONFIG_SPECS:
            if spec.key in {"community.subreddits", "curated.feeds"}:
                continue
            cur = raw_configs.get(spec.key, spec.default)
            grouped.setdefault(spec.group, []).append(
                {
                    "spec": spec,
                    "current_value": cur,
                    "is_modified": cur != spec.default,
                }
            )
        config_groups = [{"group": g, "items": items} for g, items in grouped.items()]
        custom_configs = {
            k: v for k, v in raw_configs.items() if k not in SYSTEM_CONFIG_SPEC_MAP
        }
        raw_subreddits = raw_configs.get("community.subreddits", DEFAULT_COMMUNITY_SUBREDDITS)
        subreddits = [s.strip() for s in raw_subreddits.split(",") if s.strip()]
        subreddits_modified = raw_subreddits != DEFAULT_COMMUNITY_SUBREDDITS
        raw_feeds = raw_configs.get("curated.feeds", DEFAULT_CURATED_FEEDS)
        curated_feeds = parse_curated_feeds_config(raw_feeds)
        curated_feeds_modified = raw_feeds != DEFAULT_CURATED_FEEDS
        keywords = db.list_all_keywords()
        blocked_keywords = db.list_blocked_keywords()
        awesome_seeds = db.list_all_awesome_seeds()
        missed_counts = db.count_missed_viral_logs()
        tab_counts = {
            "seeds": len(awesome_seeds),
            "subreddits": len(subreddits),
            "feeds": len(curated_feeds),
            "keywords": len(keywords),
            "blocked": len(blocked_keywords),
            "missed_open": missed_counts["OPEN"],
        }
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "active_tab": active_tab,
                "tab_counts": tab_counts,
                "configs": raw_configs,
                "config_groups": config_groups,
                "custom_configs": custom_configs,
                "subreddits": subreddits,
                "subreddits_modified": subreddits_modified,
                "curated_feeds": curated_feeds,
                "curated_feeds_modified": curated_feeds_modified,
                "keywords": keywords,
                "blocked_keywords": blocked_keywords,
                "awesome_seeds": awesome_seeds,
                "missed_logs": db.list_missed_viral_logs(
                    limit=50, status=normalized_missed_status
                ),
                "missed_status": normalized_missed_status,
                "missed_counts": missed_counts,
                "harvest_notice": harvest_notice,
            },
        )

    @app.post("/settings/subreddits/add")
    async def add_subreddit_route(subreddit: str = Form(...)) -> Response:
        cleaned = subreddit.strip().removeprefix("r/").removeprefix("/r/").strip()
        if not cleaned or "," in cleaned:
            msg = quote("유효한 서브레딧 이름을 입력하세요.")
            return RedirectResponse(
                url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303
            )
        raw = db.get_config("community.subreddits", DEFAULT_COMMUNITY_SUBREDDITS) or ""
        existing = [s.strip() for s in raw.split(",") if s.strip()]
        if cleaned.lower() not in {s.lower() for s in existing}:
            existing.append(cleaned)
            db.set_config("community.subreddits", ",".join(existing), source="manual")
        msg = quote(f"r/{cleaned} 서브레딧을 추가했습니다.")
        return RedirectResponse(url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303)

    @app.post("/settings/subreddits/{subreddit}/delete")
    async def delete_subreddit_route(subreddit: str) -> Response:
        target = subreddit.strip().lower()
        raw = db.get_config("community.subreddits", DEFAULT_COMMUNITY_SUBREDDITS) or ""
        remaining = [s.strip() for s in raw.split(",") if s.strip() and s.strip().lower() != target]
        if not remaining:
            msg = quote("최소 1개 이상의 서브레딧이 필요합니다.")
            return RedirectResponse(
                url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303
            )
        db.set_config("community.subreddits", ",".join(remaining), source="manual")
        msg = quote(f"r/{subreddit} 서브레딧을 제거했습니다.")
        return RedirectResponse(url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303)

    @app.post("/settings/feeds/add")
    async def add_curated_feed_route(
        label: str = Form(...),
        url: str = Form(...),
    ) -> Response:
        cleaned_label = label.strip().replace("|", "-")
        cleaned_url = url.strip()
        if (
            not cleaned_label
            or not cleaned_url.startswith(("http://", "https://"))
            or "|" in cleaned_url
        ):
            msg = quote("유효한 피드 이름과 http(s):// URL을 입력하세요.")
            return RedirectResponse(
                url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303
            )
        raw = db.get_config("curated.feeds", DEFAULT_CURATED_FEEDS) or DEFAULT_CURATED_FEEDS
        feeds = parse_curated_feeds_config(raw)
        if cleaned_url.lower() not in {f.url.lower() for f in feeds}:
            feeds.append(FeedSource(label=cleaned_label, url=cleaned_url))
            db.set_config("curated.feeds", serialize_curated_feeds_config(feeds), source="manual")
        msg = quote(f"{cleaned_label} 피드를 추가했습니다.")
        return RedirectResponse(url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303)

    @app.post("/settings/feeds/delete")
    async def delete_curated_feed_route(url: str = Form(...)) -> Response:
        target = url.strip().lower()
        raw = db.get_config("curated.feeds", DEFAULT_CURATED_FEEDS) or DEFAULT_CURATED_FEEDS
        remaining = [f for f in parse_curated_feeds_config(raw) if f.url.lower() != target]
        if not remaining:
            msg = quote("최소 1개 이상의 큐레이션 피드가 필요합니다.")
            return RedirectResponse(
                url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303
            )
        db.set_config("curated.feeds", serialize_curated_feeds_config(remaining), source="manual")
        msg = quote("큐레이션 피드를 제거했습니다.")
        return RedirectResponse(url=f"/settings?tab=sources&harvest_notice={msg}", status_code=303)

    @app.post("/settings/missed/{log_id}/resolve")
    async def resolve_missed_log(
        log_id: int,
        note: str = Form(""),
        missed_status: str = Form("OPEN"),
    ) -> Response:
        db.resolve_missed_viral_log(log_id, note=note)
        target_status = (
            missed_status.upper()
            if missed_status.upper() in {"OPEN", "RESOLVED", "ALL"}
            else "OPEN"
        )
        return RedirectResponse(
            url=f"/settings?tab=missed&missed_status={target_status}", status_code=303
        )

    @app.post("/settings/missed/{log_id}/reopen")
    async def reopen_missed_log(
        log_id: int,
        missed_status: str = Form("RESOLVED"),
    ) -> Response:
        db.reopen_missed_viral_log(log_id)
        target_status = (
            missed_status.upper()
            if missed_status.upper() in {"OPEN", "RESOLVED", "ALL"}
            else "RESOLVED"
        )
        return RedirectResponse(
            url=f"/settings?tab=missed&missed_status={target_status}", status_code=303
        )

    @app.post("/settings/seeds")
    async def add_seed(
        url_or_repo: str = Form(...),
        domain_label: str = Form("커스텀 씨앗"),
        domain_query: str = Form("mcp OR agent OR skill"),
    ) -> Response:
        raw = url_or_repo.strip()
        if raw.startswith("http://") or raw.startswith("https://"):
            try:
                repo_id = parse_github_repo_id(raw)
            except ValueError as exc:
                return RedirectResponse(
                    url=f"/settings?tab=sources&harvest_notice={quote(f'오류: {exc}')}",
                    status_code=303,
                )
        else:
            parts = [p for p in raw.split("/") if p]
            if len(parts) < 2:
                err_q = quote("오류: owner/repo 형식으로 입력하세요.")
                return RedirectResponse(
                    url=f"/settings?tab=sources&harvest_notice={err_q}",
                    status_code=303,
                )
            repo_id = f"{parts[0]}/{parts[1].removesuffix('.git')}"
        db.add_awesome_seed(
            repo_id,
            domain_label=domain_label,
            domain_query=domain_query,
            is_active=True,
            source="manual",
        )
        return RedirectResponse(url="/settings?tab=sources", status_code=303)

    @app.post("/settings/seeds/{repo_id:path}/toggle")
    async def toggle_seed(repo_id: str, is_active: str = Form(...)) -> Response:
        db.toggle_awesome_seed(repo_id, is_active=is_active == "1")
        return RedirectResponse(url="/settings?tab=sources", status_code=303)

    @app.post("/settings/seeds/{repo_id:path}/harvest")
    async def harvest_seed(repo_id: str, limit: int = Form(3)) -> Response:
        harvester = AwesomeSeedHarvester(db=db, github_token=settings.github_token)
        safe_limit = max(1, min(20, limit))
        queued = await harvester.harvest_seed(repo_id, limit=safe_limit)
        msg = f"{repo_id}에서 신규 검증 후보 {len(queued)}건을 PENDING 큐에 추가했습니다."
        if queued:
            msg += f" ({', '.join(queued)})"
        return RedirectResponse(
            url=f"/settings?tab=sources&harvest_notice={quote(msg)}",
            status_code=303,
        )

    async def _maybe_auto_rescore_notice(key: str) -> str:
        if key in AUTO_RESCORE_CONFIG_KEYS:
            stats = await rescore_analyzed_facts(db, refresh_github=False)
            return f" · 기존 분석 {stats.updated}/{stats.checked}건 점수 자동 반영"
        if key in DEFERRED_SCORE_CONFIG_KEYS:
            return " · 신규 분석 또는 --rescore-facts --refresh-github 실행 시 반영"
        return ""

    @app.post("/settings/config")
    async def update_config(
        config_key: str = Form(...),
        config_value: str = Form(...),
    ) -> Response:
        key = config_key.strip()
        target_tab = "sources" if key == "community.subreddits" else "scoring"
        try:
            normalized = validate_config_value(key, config_value)
        except ValueError as exc:
            msg = quote(f"설정 오류 ({key}): {exc}")
            return RedirectResponse(
                url=f"/settings?tab={target_tab}&harvest_notice={msg}", status_code=303
            )
        db.set_config(key, normalized, source="manual")
        suffix = await _maybe_auto_rescore_notice(key)
        msg = quote(f"설정을 저장했습니다: {key} = {normalized}{suffix}")
        return RedirectResponse(
            url=f"/settings?tab={target_tab}&harvest_notice={msg}", status_code=303
        )

    @app.post("/settings/config/{config_key:path}/reset")
    async def reset_config(config_key: str) -> Response:
        spec = SYSTEM_CONFIG_SPEC_MAP.get(config_key)
        if spec is None:
            msg = quote(f"알 수 없는 기본 설정 키입니다: {config_key}")
            return RedirectResponse(
                url=f"/settings?tab=scoring&harvest_notice={msg}", status_code=303
            )
        target_tab = (
            "sources"
            if spec.key in {"community.subreddits", "curated.feeds"}
            else "scoring"
        )
        db.set_config(spec.key, spec.default, source="seed")
        suffix = await _maybe_auto_rescore_notice(spec.key)
        summary = spec.key if spec.key == "curated.feeds" else f"{spec.key} = {spec.default}"
        msg = quote(f"기본값으로 복원했습니다: {summary}{suffix}")
        return RedirectResponse(
            url=f"/settings?tab={target_tab}&harvest_notice={msg}", status_code=303
        )

    @app.post("/settings/keywords")
    async def add_keyword(
        keyword: str = Form(...),
        track_target: str = Form("track1"),
    ) -> Response:
        db.add_keyword(keyword.strip(), track_target=track_target, source="manual")
        return RedirectResponse(url="/settings?tab=keywords", status_code=303)

    @app.post("/settings/keywords/{keyword}/toggle")
    async def toggle_keyword(keyword: str, is_active: str = Form(...)) -> Response:
        db.toggle_keyword(keyword, is_active=is_active == "1")
        return RedirectResponse(url="/settings?tab=keywords", status_code=303)

    @app.post("/settings/blocked-keywords")
    async def add_blocked_keyword_route(keyword: str = Form(...)) -> Response:
        db.add_blocked_keyword(keyword.strip(), source="manual")
        return RedirectResponse(url="/settings?tab=keywords", status_code=303)

    @app.post("/settings/blocked-keywords/{keyword}/toggle")
    async def toggle_blocked_keyword_route(
        keyword: str, is_active: str = Form(...)
    ) -> Response:
        db.toggle_blocked_keyword(keyword, is_active=is_active == "1")
        return RedirectResponse(url="/settings?tab=keywords", status_code=303)

    @app.post("/settings/blocked-keywords/{keyword}/delete")
    async def delete_blocked_keyword_route(keyword: str) -> Response:
        db.delete_blocked_keyword(keyword)
        return RedirectResponse(url="/settings?tab=keywords", status_code=303)

    def _is_repo_unavailable_error(exc: Exception) -> bool:
        if isinstance(exc, httpx.TooManyRedirects):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in {301, 302, 307, 308, 404, 410, 451}
        return False

    @app.get("/parts/{repo_id:path}/analyze")
    async def part_analyze_get(repo_id: str) -> Response:
        return RedirectResponse(url=f"/parts/{repo_id}", status_code=303)

    @app.get("/parts/{repo_id:path}/resummarize")
    async def part_resummarize_get(repo_id: str) -> Response:
        return RedirectResponse(url=f"/parts/{repo_id}", status_code=303)

    @app.get("/hygiene", response_class=HTMLResponse)
    async def hygiene_page(
        request: Request,
        bucket: str = "all",
        notice: str = "",
        sort: str = "",
    ) -> Response:
        allowed_buckets = {
            "all", "quarantined", "zombie", "stale", "probation", "archived", "sunset", "reanalysis"
        }
        clean_bucket = bucket if bucket in allowed_buckets else "all"
        clean_sort = sort if sort in HYGIENE_SORT_KEYS else ""
        return templates.TemplateResponse(
            request,
            "hygiene.html",
            {
                "bucket": clean_bucket,
                "counts": db.get_hygiene_counts(),
                "parts": db.list_hygiene_parts(bucket=clean_bucket, limit=150, sort=clean_sort),
                "sort": clean_sort,
                "notice": notice,
            },
        )

    @app.post("/hygiene/bulk")
    async def hygiene_bulk_action(
        action: str = Form("sunset"),
        bucket: str = Form("all"),
        repo_ids: Annotated[list[str] | None, Form()] = None,
        sort: str = Form(""),
    ) -> Response:
        ids = [r.strip() for r in (repo_ids or []) if r.strip()]
        for rid in ids:
            if action == "sunset":
                db.update_repo_health(
                    rid, "SUNSET", health_reason="manual_sunset", needs_review=False
                )
            elif action == "keep":
                db.update_repo_health(
                    rid, "ACTIVE", health_reason="manual_keep", needs_review=False
                )
            elif action == "unquarantine":
                db.update_repo_health(
                    rid, "ACTIVE", health_reason="manual_unquarantine", needs_review=False
                )
        url = f"/hygiene?bucket={bucket}&notice=bulk_done"
        if sort in HYGIENE_SORT_KEYS:
            url += f"&sort={sort}"
        return RedirectResponse(url=url, status_code=303)

    @app.post("/parts/{repo_id:path}/refresh")
    async def part_refresh_hygiene(repo_id: str) -> Response:
        from git_my_parts.scorer.hygiene_worker import run_hygiene_pass

        if db.get_part(repo_id) is None:
            raise HTTPException(status_code=404, detail="Part not found")
        await run_hygiene_pass(
            db,
            github_token=settings.github_token,
            repo_id=repo_id,
            limit=1,
        )
        return RedirectResponse(url=f"/parts/{repo_id}?notice=refreshed", status_code=303)

    @app.get("/parts/{repo_id:path}", response_class=HTMLResponse)
    async def part_detail(request: Request, repo_id: str, notice: str = "") -> Response:
        part = db.get_part(repo_id)
        if part is None:
            raise HTTPException(status_code=404, detail="Part not found")
        is_warned_protected = (
            (part.is_favorite or part.adoption_status == "ADOPTED" or part.use_count > 0)
            and part.repo_health in {"STALE", "ARCHIVED", "QUARANTINED", "SUNSET"}
        )
        alternatives = (
            db.find_healthy_alternatives(repo_id, part.taxonomy_l2, limit=3)
            if is_warned_protected
            else []
        )
        return templates.TemplateResponse(
            request,
            "part_detail.html",
            {
                "part": part,
                "briefing": parse_briefing_sections(part.problem_solved),
                "taxonomy_labels": TAXONOMY_L2_LABELS,
                "reviews": db.list_part_reviews(repo_id),
                "feedback_tags": FEEDBACK_TAGS,
                "drop_info": explain_drop_reason(part),
                "review_info": explain_review_reason(
                    part,
                    low_confidence_threshold=ScoringPolicy.from_config(
                        db.list_all_config()
                    ).low_confidence_threshold,
                ),
                "display_status": get_display_status(part),
                "healthy_alternatives": alternatives,
                "notice": notice,
            },
        )

    @app.post("/parts/{repo_id:path}/reviews")
    async def part_add_review(
        repo_id: str,
        adoption_status: Annotated[AdoptionStatus, Form()],
        satisfaction: Annotated[int, Form()],
        project_name: str = Form(""),
        feedback_tags: Annotated[list[str] | None, Form()] = None,
        review_note: str = Form(""),
    ) -> Response:
        part = db.get_part(repo_id)
        if part is None:
            raise HTTPException(status_code=404, detail="Part not found")
        flat_tags: list[str] = []
        for t in feedback_tags or []:
            flat_tags.extend(_split_csv(t))
        db.add_part_review(
            PartReview(
                repo_id=repo_id,
                project_name=project_name.strip(),
                adoption_status=adoption_status,
                satisfaction=max(1, min(5, satisfaction)),
                feedback_tags=flat_tags,
                review_note=review_note.strip(),
            )
        )
        if "collection_noise" in flat_tags and part.status != "SKIPPED":
            db.upsert_part(
                part.model_copy(
                    update={"status": "SKIPPED", "drop_reason": "marked_collection_noise"}
                )
            )
        return RedirectResponse(url=f"/parts/{repo_id}", status_code=303)

    @app.post("/parts/{repo_id:path}/analyze")
    async def part_analyze_now(
        request: Request,
        repo_id: str,
        next_url: str = Form(""),
        force: str = Form("0"),
    ) -> Response:
        if service.manual_analyzer is None:
            raise HTTPException(status_code=501, detail="Analyze requires GEMINI_API_KEY")

        wants_json = "application/json" in request.headers.get("accept", "").lower()
        clean_next = next_url.strip()
        target = (
            clean_next
            if clean_next.startswith("/") and not clean_next.startswith("//")
            else f"/parts/{repo_id}?notice=analyzed"
        )

        if repo_id in in_flight_repos:
            if wants_json:
                return JSONResponse(
                    {"repo_id": repo_id, "status": "IN_PROGRESS", "already_running": True},
                    status_code=409,
                )
            return RedirectResponse(url=f"/parts/{repo_id}?notice=in_progress", status_code=303)

        existing = db.get_part(repo_id)
        if (
            existing is not None
            and existing.status == "ANALYZED"
            and not existing.needs_reanalysis
            and force != "1"
        ):
            return (
                JSONResponse(_part_analyze_payload(existing))
                if wants_json
                else RedirectResponse(url=target, status_code=303)
            )

        # Register before awaiting the semaphore so concurrent duplicates for the same repo see it.
        in_flight_repos.add(repo_id)
        try:
            async with analyze_semaphore:
                part = await asyncio.wait_for(
                    service.manual_analyzer.analyze(
                        repo_id, f"https://github.com/{repo_id}"
                    ),
                    timeout=effective_timeout,
                )
        except TimeoutError:
            if wants_json:
                return JSONResponse(
                    {"repo_id": repo_id, "status": "TIMEOUT", "detail": "Analysis timed out"},
                    status_code=504,
                )
            return RedirectResponse(url=f"/parts/{repo_id}?notice=timeout", status_code=303)
        except GitHubRateLimitError as exc:
            logger.warning("Analyze rate-limited for repo=%s: %s", repo_id, exc)
            if wants_json:
                return JSONResponse(
                    {
                        "repo_id": repo_id,
                        "status": "RATE_LIMITED",
                        "detail": "GitHub API rate limit exceeded",
                    },
                    status_code=503,
                )
            return RedirectResponse(url=f"/parts/{repo_id}?notice=rate_limited", status_code=303)
        except Exception:
            logger.exception("Analyze failed for repo=%s", repo_id)
            if wants_json:
                return JSONResponse(
                    {
                        "repo_id": repo_id,
                        "status": "ERROR",
                        "detail": "External analysis failed",
                    },
                    status_code=502,
                )
            return RedirectResponse(url=f"/parts/{repo_id}?notice=error", status_code=303)
        finally:
            in_flight_repos.discard(repo_id)

        if wants_json:
            final_part = db.get_part(repo_id) or part
            return JSONResponse(_part_analyze_payload(final_part))
        return RedirectResponse(url=target, status_code=303)

    @app.post("/parts/{repo_id:path}/rescue")
    async def part_rescue(repo_id: str) -> Response:
        existing = db.get_part(repo_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Part not found")
        promoted = existing.model_copy(
            update={
                "status": "ANALYZED",
                "drop_stage": None,
                "drop_reason": "",
                "needs_review": False,
            }
        )
        db.upsert_part(promoted)
        if service.manual_analyzer is not None and hasattr(service.manual_analyzer, "resummarize"):
            try:
                async with analyze_semaphore:
                    await asyncio.wait_for(
                        service.manual_analyzer.resummarize(repo_id),
                        timeout=effective_timeout,
                    )
                db.mark_manual_summarized(repo_id)
            except TimeoutError:
                return RedirectResponse(url=f"/parts/{repo_id}?notice=timeout", status_code=303)
            except GitHubRateLimitError as exc:
                logger.warning("Rescue resummarize rate-limited for repo=%s: %s", repo_id, exc)
                return RedirectResponse(
                    url=f"/parts/{repo_id}?notice=rate_limited", status_code=303
                )
            except Exception as exc:
                if _is_repo_unavailable_error(exc):
                    logger.warning("Rescue resummarize unavailable for repo=%s: %s", repo_id, exc)
                    return RedirectResponse(
                        url=f"/parts/{repo_id}?notice=repo_unavailable", status_code=303
                    )
                logger.exception("Rescue resummarize failed for repo=%s", repo_id)
                return RedirectResponse(url=f"/parts/{repo_id}?notice=error", status_code=303)
        return RedirectResponse(url=f"/parts/{repo_id}?notice=rescued", status_code=303)

    @app.post("/parts/{repo_id:path}/resummarize")
    async def part_resummarize(repo_id: str) -> Response:
        if service.manual_analyzer is None or not hasattr(service.manual_analyzer, "resummarize"):
            raise HTTPException(status_code=501, detail="Resummarize requires GEMINI_API_KEY")
        if db.get_part(repo_id) is None:
            raise HTTPException(status_code=404, detail="Part not found")
        if repo_id in in_flight_repos:
            return RedirectResponse(url=f"/parts/{repo_id}?notice=in_progress", status_code=303)

        in_flight_repos.add(repo_id)
        try:
            async with analyze_semaphore:
                await asyncio.wait_for(
                    service.manual_analyzer.resummarize(repo_id),
                    timeout=effective_timeout,
                )
            db.mark_manual_summarized(repo_id)
        except TimeoutError:
            return RedirectResponse(url=f"/parts/{repo_id}?notice=timeout", status_code=303)
        except GitHubRateLimitError as exc:
            logger.warning("Resummarize rate-limited for repo=%s: %s", repo_id, exc)
            return RedirectResponse(url=f"/parts/{repo_id}?notice=rate_limited", status_code=303)
        except Exception as exc:
            if _is_repo_unavailable_error(exc):
                logger.warning("Resummarize unavailable for repo=%s: %s", repo_id, exc)
                return RedirectResponse(
                    url=f"/parts/{repo_id}?notice=repo_unavailable", status_code=303
                )
            logger.exception("Resummarize failed for repo=%s", repo_id)
            return RedirectResponse(url=f"/parts/{repo_id}?notice=error", status_code=303)
        finally:
            in_flight_repos.discard(repo_id)
        return RedirectResponse(url=f"/parts/{repo_id}?notice=resummarized", status_code=303)

    @app.post("/parts/{repo_id:path}/exclude")
    async def part_exclude(repo_id: str) -> Response:
        existing = db.get_part(repo_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Part not found")
        excluded = existing.model_copy(
            update={
                "status": "SKIPPED",
                "drop_stage": None,
                "drop_reason": "user_excluded",
                "needs_review": False,
                "primary_repo_id": None,
            }
        )
        db.upsert_part(excluded)
        return RedirectResponse(url=f"/parts/{repo_id}?notice=excluded", status_code=303)

    @app.post("/parts/{repo_id:path}/favorite")
    async def part_favorite(
        repo_id: str, value: str = Form("1"), next_url: str = Form("")
    ) -> Response:
        if not db.set_favorite(repo_id, value == "1"):
            raise HTTPException(status_code=404, detail="Part not found")
        clean_next = next_url.strip()
        target = (
            clean_next
            if clean_next.startswith("/") and not clean_next.startswith("//")
            else f"/parts/{repo_id}"
        )
        return RedirectResponse(url=target, status_code=303)

    @app.post("/parts/{repo_id:path}/review-done")
    async def part_review_done(repo_id: str, next_url: str = Form("")) -> Response:
        existing = db.get_part(repo_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Part not found")
        db.upsert_part(existing.model_copy(update={"needs_review": False}))
        clean_next = next_url.strip()
        target = (
            clean_next
            if clean_next.startswith("/") and not clean_next.startswith("//")
            else f"/parts/{repo_id}?notice=reviewed"
        )
        return RedirectResponse(url=target, status_code=303)

    @app.post("/parts/{repo_id:path}/delete")
    async def part_delete(repo_id: str) -> Response:
        db.delete_part(repo_id)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/parts/{repo_id:path}")
    async def part_update(
        repo_id: str,
        status: Annotated[PartStatus, Form()],
        component_type: Annotated[ComponentType, Form()],
        taxonomy_l2: str = Form(""),
        one_line_pitch: str = Form(""),
        problem_solved: str = Form(""),
        key_features: str = Form(""),
        core_code_paths: str = Form(""),
        core_prompt_paths: str = Form(""),
        core_spec_paths: str = Form(""),
        primary_repo_id: str = Form(""),
    ) -> Response:
        existing = db.get_part(repo_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Part not found")

        clean_l2 = taxonomy_l2.strip()
        new_l1 = derive_taxonomy_l1(clean_l2) if clean_l2 in TAXONOMY_L2_TO_L1 else ""
        updated = existing.model_copy(
            update={
                "status": status,
                "component_type": component_type,
                "taxonomy_l1": new_l1,
                "taxonomy_l2": clean_l2,
                "one_line_pitch": one_line_pitch.strip(),
                "problem_solved": problem_solved.strip(),
                "key_features": _split_csv(key_features),
                "core_code_paths": _split_lines(core_code_paths),
                "core_prompt_paths": _split_lines(core_prompt_paths),
                "core_spec_paths": _split_lines(core_spec_paths),
                "primary_repo_id": primary_repo_id.strip() or None,
                "needs_review": False,
            }
        )
        db.upsert_part(updated)
        return RedirectResponse(url=f"/parts/{repo_id}", status_code=303)

    app.mount("/mcp", mcp_app)
    return app
