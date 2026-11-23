"""Zero-token 'Why Missed?' diagnostic engine for Track 3 manual submissions."""

from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from git_my_parts.collector.preprocessor import DEFAULT_MIN_STARS, NICHE_MIN_STARS, NICHE_TOPICS
from git_my_parts.models import MissCategory, MissedViralLog
from git_my_parts.storage.db import CatalogDB


class RepoMetadataSnapshot(BaseModel):
    """Lightweight GitHub repository metadata snapshot for zero-token simulation."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    stars: int = Field(default=0, ge=0)
    created_days_ago: int = Field(default=0, ge=0)
    pushed_days_ago: int = Field(default=0, ge=0)
    topics: list[str] = Field(default_factory=list)
    description: str = ""


class WhyMissedDiagnosis(BaseModel):
    """Structured output explaining why a repository was absent from the catalog."""

    model_config = ConfigDict(frozen=True)

    repo_id: str
    miss_category: MissCategory
    explanation: str
    suggested_new_keywords: list[str] = Field(default_factory=list)
    logged_to_missed_viral_logs: bool = True


def parse_github_repo_id(url: str) -> str:
    """Extract canonical 'owner/repo' from a GitHub repository URL."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != "github.com":
        raise ValueError(f"Unsupported GitHub URL: {url!r}")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"URL does not contain owner/repo: {url!r}")
    owner = parts[0]
    repo = parts[1].removesuffix(".git")
    if not owner or not repo:
        raise ValueError(f"Invalid owner/repo in URL: {url!r}")
    return f"{owner}/{repo}"


def diagnose_why_missed(
    db: CatalogDB,
    url: str,
    *,
    metadata: RepoMetadataSnapshot | None = None,
    recovered_total_score: float = 0.0,
) -> WhyMissedDiagnosis:
    """Diagnose why a manual GitHub URL was missed using zero AI tokens."""
    repo_id = parse_github_repo_id(url)
    canonical_url = f"https://github.com/{repo_id}"
    existing = db.get_part(repo_id)

    # Case A: already in DB as SKIPPED
    if existing is not None and existing.status == "SKIPPED":
        miss_cat: MissCategory = (
            "STAGE_2_FALSE_NEGATIVE"
            if existing.drop_stage == "STAGE_2_STATIC"
            else "STAGE_3_FALSE_NEGATIVE"
        )
        explanation = (
            f"Filtered out at {existing.drop_stage or 'STAGE_3_DECISION'}: "
            f"{existing.drop_reason or 'threshold mismatch'}."
        )
        topics = metadata.topics if metadata else []
        stars = metadata.stars if metadata else existing.static_metrics.stars
        db.log_missed_viral(
            MissedViralLog(
                repo_id=repo_id,
                url=canonical_url,
                miss_category=miss_cat,
                diagnostic_detail=explanation,
                repo_topics=topics,
                stars_at_discovery=stars,
                recovered_total_score=recovered_total_score,
            )
        )
        return WhyMissedDiagnosis(
            repo_id=repo_id,
            miss_category=miss_cat,
            explanation=explanation,
            suggested_new_keywords=[],
            logged_to_missed_viral_logs=True,
        )

    # Case B: absent from DB -> simulate proven-project Track 1/2 thresholds
    snap = metadata or RepoMetadataSnapshot(repo_id=repo_id)
    topic_lower = {t.lower() for t in snap.topics}
    desc_lower = snap.description.lower()
    is_niche = bool(topic_lower & NICHE_TOPICS) or any(t in desc_lower for t in NICHE_TOPICS)
    required_stars = int(
        db.get_config("gate.min_stars.niche", str(NICHE_MIN_STARS)) or NICHE_MIN_STARS
        if is_niche
        else db.get_config("gate.min_stars.default", str(DEFAULT_MIN_STARS)) or DEFAULT_MIN_STARS
    )
    passes_star_gate = snap.stars >= required_stars and snap.pushed_days_ago <= 180

    suggested_keywords: list[str] = []
    if not passes_star_gate:
        miss_cat = "STAR_VELOCITY_SHORTFALL"
        explanation = (
            f"Stars ({snap.stars}) or recency ({snap.pushed_days_ago}d) fell below "
            f"proven-project threshold ({required_stars}+ stars, pushed<=180d)."
        )
    else:
        active_keywords = {
            kw.lower()
            for kw in (*db.get_active_keywords("track1"), *db.get_active_keywords("track2"))
        }
        topic_set = {t.lower() for t in snap.topics}
        desc_lower = snap.description.lower()
        has_keyword_hit = bool(topic_set & active_keywords) or any(
            kw in desc_lower for kw in active_keywords
        )
        if not has_keyword_hit:
            miss_cat = "KEYWORD_BLIND_SPOT"
            suggested_keywords = [t for t in snap.topics if t.lower() not in active_keywords][:5]
            explanation = (
                f"Met star/commit criteria ({snap.stars} stars) but lacked active "
                f"collection keywords. Topics: {snap.topics}."
            )
        else:
            miss_cat = "RECENT_VIRAL_TIMING"
            explanation = (
                "Meets star and keyword criteria; likely surged after the last scheduled crawl."
            )

    db.log_missed_viral(
        MissedViralLog(
            repo_id=repo_id,
            url=canonical_url,
            miss_category=miss_cat,
            diagnostic_detail=explanation,
            repo_topics=snap.topics,
            stars_at_discovery=snap.stars,
            recovered_total_score=recovered_total_score,
        )
    )
    return WhyMissedDiagnosis(
        repo_id=repo_id,
        miss_category=miss_cat,
        explanation=explanation,
        suggested_new_keywords=suggested_keywords,
        logged_to_missed_viral_logs=True,
    )
