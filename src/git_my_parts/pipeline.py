"""End-to-end repository analysis pipeline (GitHub -> Preprocess -> Score -> Summarize -> DB)."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from google import genai
from google.genai import types

from git_my_parts.collector.hygiene_scanner import (
    compute_days_ago,
    compute_readme_fingerprint,
    resolve_repo_health,
    scan_security_hygiene,
)
from git_my_parts.collector.manifest_fetcher import fetch_manifests
from git_my_parts.collector.preprocessor import (
    DEFAULT_MIN_STARS,
    NICHE_MIN_STARS,
    NICHE_TOPICS,
    PRIORITY_ROOT_DIRS,
    TreeEntry,
    preprocess_repository,
)
from git_my_parts.collector.skill_evaluator import (
    evaluate_skill_static,
    pick_primary_skill_md_path,
)
from git_my_parts.collector.trending import (
    GitHubRateLimitError,
    compute_rate_limit_wait_seconds,
    is_github_rate_limit_response,
)
from git_my_parts.models import COMMUNITY_MIN_STARS, PartRecord, Priority, SourceTrack
from git_my_parts.scorer.decision_scorer import (
    FLASH_LITE_MODEL_FALLBACK_CHAIN,
    FLASH_MODEL_FALLBACK_CHAIN,
    FallbackJsonScorer,
    GeminiDecisionScorer,
)
from git_my_parts.scorer.fallback_chain import FallbackChainRouter
from git_my_parts.scorer.summarizer import (
    SUMMARY_MODEL_FALLBACK_CHAIN,
    GeminiSummaryBackend,
    SummaryGenerator,
    should_summarize,
)
from git_my_parts.storage.db import CatalogDB
from git_my_parts.storage.dedup_grouper import assign_dedup_group
from git_my_parts.storage.hybrid_search import vector_to_blob

GEMINI_HTTP_TIMEOUT_MS = 30_000
GEMINI_RETRY_ATTEMPTS = 1
GEMINI_RETRY_INITIAL_DELAY_S = 1.0
GEMINI_RETRY_MAX_DELAY_S = 4.0
GITHUB_MAX_REDIRECTS = 5

logger = logging.getLogger("uvicorn.error")


class GeminiEmbedder:
    """Async dense embedding generator using gemini-embedding-2."""

    def __init__(self, client: Any, model_name: str = "gemini-embedding-2") -> None:
        self.client = client
        self.model_name = model_name

    async def embed(self, text: str) -> list[float] | None:
        """Return embedding vector for text, or None if unavailable."""
        cleaned = text.strip()
        if not cleaned:
            return None
        try:
            resp = await self.client.aio.models.embed_content(
                model=self.model_name,
                contents=cleaned,
            )
            embeddings = getattr(resp, "embeddings", None) or []
            if not embeddings:
                return None
            return [float(x) for x in embeddings[0].values]
        except Exception:
            return None


class RepoPipeline:
    """Orchestrates full single-repository ingestion, scoring, and indexing."""

    def __init__(
        self,
        db: CatalogDB,
        *,
        gemini_api_key: str,
        github_token: str = "",
    ) -> None:
        self.db = db
        self.github_token = github_token
        self.genai_client = genai.Client(
            api_key=gemini_api_key,
            http_options=types.HttpOptions(
                timeout=GEMINI_HTTP_TIMEOUT_MS,
                retry_options=types.HttpRetryOptions(
                    attempts=GEMINI_RETRY_ATTEMPTS,
                    initial_delay=GEMINI_RETRY_INITIAL_DELAY_S,
                    max_delay=GEMINI_RETRY_MAX_DELAY_S,
                ),
            ),
        )
        self.embedder = GeminiEmbedder(self.genai_client)
        self.router = FallbackChainRouter(
            db=db,
            tier1=GeminiDecisionScorer(self.genai_client, "gemini-decision-1"),
            tier2=FallbackJsonScorer(
                self.genai_client,
                "gemini-3.5-flash-lite",
                fallback_models=FLASH_LITE_MODEL_FALLBACK_CHAIN,
            ),
            tier3=FallbackJsonScorer(
                self.genai_client,
                "gemini-3.8-flash",
                fallback_models=FLASH_MODEL_FALLBACK_CHAIN,
            ),
        )
        self.summarizer = SummaryGenerator(
            backend=GeminiSummaryBackend(
                self.genai_client,
                SUMMARY_MODEL_FALLBACK_CHAIN[0],
                fallback_models=SUMMARY_MODEL_FALLBACK_CHAIN,
            )
        )

    async def _fetch_github_bundle(self, repo_id: str) -> dict[str, Any]:
        headers = {"User-Agent": "git-my-parts-pipeline"}
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"

        async with httpx.AsyncClient(
            timeout=15.0,
            headers=headers,
            follow_redirects=True,
            max_redirects=GITHUB_MAX_REDIRECTS,
        ) as client:
            meta_resp = await client.get(f"https://api.github.com/repos/{repo_id}")
            if is_github_rate_limit_response(meta_resp):
                raise GitHubRateLimitError(
                    f"GitHub API rate limit exceeded for {repo_id}",
                    retry_after_seconds=compute_rate_limit_wait_seconds(meta_resp),
                )
            meta_resp.raise_for_status()
            meta = meta_resp.json()
            meta_etag = meta_resp.headers.get("ETag", "")
            canonical_repo_id = str(meta.get("full_name") or repo_id)
            branch = str(meta.get("default_branch", "main"))

            tree_resp = await client.get(
                f"https://api.github.com/repos/{canonical_repo_id}/git/trees/{branch}?recursive=1"
            )
            if is_github_rate_limit_response(tree_resp):
                raise GitHubRateLimitError(
                    f"GitHub Trees API rate limit exceeded for {canonical_repo_id}",
                    retry_after_seconds=compute_rate_limit_wait_seconds(tree_resp),
                )
            commit_sha = branch
            entries: list[TreeEntry] = []
            if tree_resp.status_code == 200:
                tree_data = tree_resp.json()
                commit_sha = str(tree_data.get("sha", branch))
                if tree_data.get("truncated"):
                    entries = await self._fetch_truncated_fallback(
                        client, canonical_repo_id, branch
                    )
                else:
                    entries = [
                        TreeEntry(path=item["path"], size=int(item.get("size", 0)))
                        for item in tree_data.get("tree", [])
                        if item.get("type") == "blob"
                    ]

            readme_text = ""
            api_readme_resp = await client.get(
                f"https://api.github.com/repos/{canonical_repo_id}/readme",
                headers={"Accept": "application/vnd.github.raw+json"},
            )
            if is_github_rate_limit_response(api_readme_resp):
                raise GitHubRateLimitError(
                    f"GitHub README API rate limit exceeded for {canonical_repo_id}",
                    retry_after_seconds=compute_rate_limit_wait_seconds(api_readme_resp),
                )
            if api_readme_resp.status_code == 200 and api_readme_resp.text.strip():
                readme_text = api_readme_resp.text
            else:
                for readme_name in ("README.md", "readme.md", "README.rst", "docs/README.md"):
                    r_resp = await client.get(
                        f"https://raw.githubusercontent.com/{canonical_repo_id}/{branch}/{readme_name}"
                    )
                    if r_resp.status_code == 200 and r_resp.text.strip():
                        readme_text = r_resp.text
                        break

            manifests = await fetch_manifests(
                client, canonical_repo_id, branch, [e.path for e in entries]
            )

            skill_md_text = ""
            skill_md_path = pick_primary_skill_md_path([e.path for e in entries])
            if skill_md_path:
                s_resp = await client.get(
                    f"https://raw.githubusercontent.com/{canonical_repo_id}/{branch}/{skill_md_path}"
                )
                if s_resp.status_code == 200:
                    skill_md_text = s_resp.text

        return {
            "meta": meta,
            "etag": meta_etag,
            "branch": branch,
            "commit_sha": commit_sha,
            "entries": entries,
            "readme_text": readme_text,
            "manifest_name": manifests.root_name,
            "manifest_content": manifests.root_content,
            "extra_manifests": manifests.extras,
            "skill_md_text": skill_md_text,
        }

    @staticmethod
    async def _fetch_truncated_fallback(
        client: httpx.AsyncClient,
        repo_id: str,
        branch: str,
    ) -> list[TreeEntry]:
        entries: list[TreeEntry] = []
        root_resp = await client.get(f"https://api.github.com/repos/{repo_id}/git/trees/{branch}")
        if root_resp.status_code != 200:
            return entries
        for item in root_resp.json().get("tree", []):
            if item.get("type") == "blob":
                entries.append(TreeEntry(path=item["path"], size=int(item.get("size", 0))))
            elif item.get("type") == "tree" and f"{item['path']}/" in PRIORITY_ROOT_DIRS:
                sub_resp = await client.get(
                    f"https://api.github.com/repos/{repo_id}/git/trees/{item['sha']}?recursive=1"
                )
                if sub_resp.status_code == 200:
                    prefix = item["path"]
                    for sub in sub_resp.json().get("tree", []):
                        if sub.get("type") == "blob":
                            entries.append(
                                TreeEntry(
                                    path=f"{prefix}/{sub['path']}",
                                    size=int(sub.get("size", 0)),
                                )
                            )
        return entries

    async def analyze(
        self,
        repo_id: str,
        url: str,
        *,
        source_track: SourceTrack = "manual",
        priority: Priority = "P0",
    ) -> PartRecord:
        """Run full E2E pipeline for repo_id and persist into CatalogDB."""
        t_start = time.perf_counter()
        stage = "github"
        t_github = 0.0
        t_decision = 0.0
        t_summary = 0.0
        t_embed = 0.0
        try:
            t0 = time.perf_counter()
            bundle = await self._fetch_github_bundle(repo_id)
            t_github = time.perf_counter() - t0
            meta = bundle["meta"]
            now = datetime.now(tz=UTC)
            pushed_at = datetime.fromisoformat(meta["pushed_at"].replace("Z", "+00:00"))
            created_at = datetime.fromisoformat(meta["created_at"].replace("Z", "+00:00"))

            topics_lower = {str(t).lower() for t in meta.get("topics", [])}
            desc_lower = str(meta.get("description") or "").lower()
            is_niche = bool(topics_lower & NICHE_TOPICS) or any(
                t in desc_lower for t in NICHE_TOPICS
            )
            existing_part = self.db.get_part(repo_id)
            community_source = existing_part.community_source if existing_part else ""
            min_stars = 0
            if source_track != "manual":
                if community_source:
                    min_stars = int(
                        self.db.get_config("gate.min_stars.community", str(COMMUNITY_MIN_STARS))
                        or COMMUNITY_MIN_STARS
                    )
                else:
                    min_stars = int(
                        self.db.get_config("gate.min_stars.niche", str(NICHE_MIN_STARS))
                        or NICHE_MIN_STARS
                        if is_niche
                        else self.db.get_config("gate.min_stars.default", str(DEFAULT_MIN_STARS))
                        or DEFAULT_MIN_STARS
                    )

            raw_paths = [e.path for e in bundle["entries"]]
            has_changelog = any(
                p.rsplit("/", 1)[-1].lower().startswith(("changelog", "releases"))
                for p in raw_paths
            )
            pre = preprocess_repository(
                repo_id=repo_id,
                readme_text=bundle["readme_text"],
                tree_entries=bundle["entries"],
                archived=bool(meta.get("archived", False)),
                is_template=bool(meta.get("is_template", False)),
                source_track=source_track,
                min_stars=min_stars,
                manifest_name=bundle["manifest_name"],
                manifest_content=bundle["manifest_content"],
                extra_manifests=bundle.get("extra_manifests") or (),
                stars=int(meta.get("stargazers_count", 0)),
                forks=int(meta.get("forks_count", 0)),
                main_language=str(meta.get("language") or "Unknown"),
                pushed_days_ago=max(0, (now - pushed_at).days),
                created_days_ago=max(1, (now - created_at).days),
                open_issues_count=int(meta.get("open_issues_count", 0)),
                has_releases=has_changelog,
                description=str(meta.get("description") or ""),
                topics=[str(t) for t in meta.get("topics", [])],
                blocked_keywords=self.db.list_active_blocked_keywords(),
            )

            if pre.dropped:
                if pre.drop_reason == "awesome_link_list":
                    self.db.add_awesome_seed(
                        repo_id,
                        domain_label="자동 편입 씨앗",
                        is_active=True,
                        source=source_track,
                    )
                skipped = PartRecord(
                    repo_id=repo_id,
                    url=url,
                    default_branch=bundle["branch"],
                    last_commit_sha=bundle["commit_sha"],
                    source_track=source_track,
                    priority=priority,
                    status="SKIPPED",
                    static_metrics=pre.static_metrics,
                    drop_stage="STAGE_2_STATIC",
                    drop_reason=pre.drop_reason,
                    community_source=community_source,
                )
                self.db.upsert_part(skipped)
                logger.info(
                    "analyze done repo=%s status=SKIPPED model=static github=%.1fs",
                    repo_id,
                    t_github,
                )
                return skipped

            stage = "decision"
            t0 = time.perf_counter()
            outcome = await self.router.evaluate(
                pre,
                priority=priority,
                source_track=source_track,
            )
            t_decision = time.perf_counter() - t0
            if outcome.status == "PENDING" or outcome.scores is None:
                pending = PartRecord(
                    repo_id=repo_id,
                    url=url,
                    default_branch=bundle["branch"],
                    last_commit_sha=bundle["commit_sha"],
                    source_track=source_track,
                    priority=priority,
                    status="PENDING",
                    static_metrics=pre.static_metrics,
                )
                self.db.upsert_part(pending)
                logger.info(
                    "analyze done repo=%s status=PENDING model=none github=%.1fs decision=%.1fs",
                    repo_id,
                    t_github,
                    t_decision,
                )
                return pending

            one_line_pitch = ""
            problem_solved = ""
            key_features: list[str] = []
            summary_is_provisional = False
            embedding_blob: bytes | None = None

            if outcome.status == "ANALYZED" and should_summarize(
                outcome.is_valuable_prob,
                outcome.scores.total_score,
                source_track,
            ):
                stage = "summary"
                t0 = time.perf_counter()
                topics = [str(t) for t in meta.get("topics", [])]
                summary = await self.summarizer.generate(
                    repo_id=repo_id,
                    sandboxed_readme=pre.sandboxed_readme,
                    description=str(meta.get("description") or ""),
                    topics=topics,
                    diet_readme_text=pre.diet_readme_text,
                    component_type=outcome.component_type,
                    core_paths=[
                        *outcome.core_code_paths,
                        *outcome.core_prompt_paths,
                        *outcome.core_spec_paths,
                    ],
                    main_language=pre.static_metrics.main_language,
                    dependency_summary=pre.static_metrics.dependency_summary,
                    core_code_paths=outcome.core_code_paths,
                    core_prompt_paths=outcome.core_prompt_paths,
                    core_spec_paths=outcome.core_spec_paths,
                    skill_md_excerpt=str(bundle.get("skill_md_text") or "")[:2500],
                )
                t_summary = time.perf_counter() - t0
                one_line_pitch = summary.one_line_pitch
                problem_solved = summary.problem_solved
                key_features = summary.key_features
                summary_is_provisional = summary.is_provisional

                stage = "embed"
                t0 = time.perf_counter()
                embed_text = f"{one_line_pitch}\n{problem_solved}\n{' '.join(key_features)}"
                vec = await self.embedder.embed(embed_text)
                t_embed = time.perf_counter() - t0
                if vec is not None:
                    embedding_blob = vector_to_blob(vec)

            tree_paths = [e.path for e in bundle["entries"]]
            skill_audit_report = evaluate_skill_static(
                tree_paths,
                bundle["readme_text"],
                str(bundle.get("skill_md_text") or ""),
            )
            files_to_scan: list[tuple[str, str]] = []
            if bundle["readme_text"]:
                files_to_scan.append(("README.md", bundle["readme_text"]))
            if bundle.get("skill_md_text"):
                files_to_scan.append(("SKILL.md", str(bundle["skill_md_text"])))
            sec_result = scan_security_hygiene(
                files_to_scan,
                tree_paths=tree_paths,
                has_license=bool(bundle["meta"].get("license")),
                stars=pre.static_metrics.stars,
                forks=pre.static_metrics.forks,
            )
            skill_audit_dict: dict[str, Any] | None = (
                skill_audit_report.model_dump()
                if (skill_audit_report.is_skill_repo or skill_audit_report.security_warnings)
                else None
            )
            if sec_result.high_warnings or sec_result.medium_flags:
                skill_audit_dict = dict(skill_audit_dict or {})
                existing_sec = list(skill_audit_dict.get("security_warnings") or [])
                for w in (*sec_result.high_warnings, *sec_result.medium_flags):
                    if w not in existing_sec:
                        existing_sec.append(w)
                skill_audit_dict["security_warnings"] = existing_sec
                skill_audit_dict["has_high_risk_security"] = (
                    bool(skill_audit_dict.get("has_high_risk_security"))
                    or sec_result.risk_level == "HIGH"
                )
                skill_audit_dict["risk_level"] = sec_result.risk_level

            now_utc = datetime.now(tz=UTC)
            now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")
            repo_created_at = bundle["meta"].get("created_at")
            repo_pushed_at = bundle["meta"].get("pushed_at")
            is_archived = bool(bundle["meta"].get("archived", False))
            repo_age_days = compute_days_ago(repo_created_at, now=now_utc)
            pushed_days = compute_days_ago(repo_pushed_at, now=now_utc)
            existing_part = self.db.get_part(repo_id)
            is_protected = bool(
                existing_part
                and (
                    existing_part.is_favorite
                    or existing_part.adoption_status == "ADOPTED"
                    or existing_part.use_count > 0
                )
            )
            sec_level = (
                "HIGH"
                if (
                    skill_audit_report.has_high_risk_security
                    or sec_result.risk_level == "HIGH"
                )
                else sec_result.risk_level
            )
            repo_health, health_reason, health_needs_review = resolve_repo_health(
                is_protected=is_protected,
                security_risk_level=sec_level,
                is_archived=is_archived,
                repo_age_days=repo_age_days,
                pushed_days_ago=pushed_days,
                metadata_days_ago=0,
                component_type=outcome.component_type,
            )
            readme_fp = (
                compute_readme_fingerprint(pre.diet_readme_text) if pre.diet_readme_text else ""
            )

            record = PartRecord(
                repo_id=repo_id,
                url=url,
                default_branch=bundle["branch"],
                last_commit_sha=bundle["commit_sha"],
                source_track=source_track,
                priority=priority,
                status=outcome.status,
                static_metrics=pre.static_metrics,
                is_valuable_prob=outcome.is_valuable_prob,
                is_standalone_component=outcome.is_standalone_component,
                has_mcp_support=outcome.has_mcp_support,
                has_reusable_prompts=outcome.has_reusable_prompts,
                component_type=outcome.component_type,
                taxonomy_l1=outcome.taxonomy_l1,
                taxonomy_l2=outcome.taxonomy_l2,
                scores=outcome.scores,
                core_code_paths=outcome.core_code_paths,
                core_prompt_paths=outcome.core_prompt_paths,
                core_spec_paths=outcome.core_spec_paths,
                one_line_pitch=one_line_pitch,
                problem_solved=problem_solved,
                key_features=key_features,
                embedding_blob=embedding_blob,
                drop_stage=outcome.drop_stage,
                drop_reason=outcome.drop_reason,
                analyzed_by=outcome.analyzed_by,
                is_provisional=outcome.is_provisional or summary_is_provisional,
                needs_review=(
                    outcome.needs_review
                    or skill_audit_report.has_high_risk_security
                    or health_needs_review
                ),
                skill_audit=skill_audit_dict,
                repo_health=repo_health,
                health_reason=health_reason,
                hygiene_flags=list(sec_result.medium_flags),
                github_etag=str(bundle.get("etag") or ""),
                repo_created_at=repo_created_at,
                repo_pushed_at=repo_pushed_at,
                metadata_refreshed_at=now_str,
                ai_analyzed_at=now_str,
                analyzed_commit_sha=bundle["commit_sha"],
                readme_sha256=readme_fp,
                needs_reanalysis=False,
                stars_at_analysis=pre.static_metrics.stars,
                community_source=community_source,
            )
            self.db.upsert_part(record)
            if record.status == "ANALYZED" and record.embedding_blob is not None:
                assign_dedup_group(self.db, record.repo_id)
            logger.info(
                "analyze done repo=%s status=%s model=%s "
                "github=%.1fs decision=%.1fs summary=%.1fs embed=%.1fs",
                repo_id,
                record.status,
                record.analyzed_by,
                t_github,
                t_decision,
                t_summary,
                t_embed,
            )
            return self.db.get_part(record.repo_id) or record
        except asyncio.CancelledError:
            logger.warning(
                "analyze cancelled repo=%s stage=%s elapsed=%.1fs",
                repo_id,
                stage,
                time.perf_counter() - t_start,
            )
            raise

    async def resummarize(self, repo_id: str) -> PartRecord:
        """Regenerate summary, keywords, and embedding for an existing catalog record."""
        existing = self.db.get_part(repo_id)
        if existing is None:
            raise ValueError(f"Part not found: {repo_id!r}")

        bundle = await self._fetch_github_bundle(repo_id)
        meta = bundle["meta"]
        pre = preprocess_repository(
            repo_id=repo_id,
            readme_text=bundle["readme_text"],
            tree_entries=bundle["entries"],
            source_track="manual",
            manifest_name=bundle["manifest_name"],
            manifest_content=bundle["manifest_content"],
            extra_manifests=bundle.get("extra_manifests") or (),
            main_language=str(
                meta.get("language") or existing.static_metrics.main_language or "Unknown"
            ),
            description=str(meta.get("description") or ""),
            topics=[str(t) for t in meta.get("topics", [])],
        )
        summary = await self.summarizer.generate(
            repo_id=repo_id,
            sandboxed_readme=pre.sandboxed_readme,
            description=str(meta.get("description") or ""),
            topics=[str(t) for t in meta.get("topics", [])],
            diet_readme_text=pre.diet_readme_text,
            component_type=existing.component_type,
            core_paths=[
                *existing.core_code_paths,
                *existing.core_prompt_paths,
                *existing.core_spec_paths,
            ],
            main_language=pre.static_metrics.main_language,
            dependency_summary=(
                pre.static_metrics.dependency_summary
                or existing.static_metrics.dependency_summary
            ),
            core_code_paths=existing.core_code_paths,
            core_prompt_paths=existing.core_prompt_paths,
            core_spec_paths=existing.core_spec_paths,
            skill_md_excerpt=str(bundle.get("skill_md_text") or "")[:2500],
        )
        preserve_existing_summary = summary.is_provisional and bool(existing.one_line_pitch.strip())

        skill_audit_report = evaluate_skill_static(
            [e.path for e in bundle["entries"]],
            bundle["readme_text"],
            str(bundle.get("skill_md_text") or ""),
        )
        skill_audit_dict = (
            skill_audit_report.model_dump()
            if (skill_audit_report.is_skill_repo or skill_audit_report.security_warnings)
            else None
        )

        if preserve_existing_summary:
            updated = existing.model_copy(
                update={
                    "skill_audit": skill_audit_dict,
                }
            )
            self.db.upsert_part(updated)
            return self.db.get_part(repo_id) or updated

        embed_text = (
            f"{summary.one_line_pitch}\n{summary.problem_solved}\n{' '.join(summary.key_features)}"
        )
        vec = await self.embedder.embed(embed_text)
        embedding_blob = vector_to_blob(vec) if vec is not None else existing.embedding_blob

        if summary.is_provisional:
            next_is_provisional = True
        elif existing.analyzed_by == "gemini-decision-1":
            next_is_provisional = False
        else:
            next_is_provisional = existing.is_provisional

        updated = existing.model_copy(
            update={
                "one_line_pitch": summary.one_line_pitch,
                "problem_solved": summary.problem_solved,
                "key_features": summary.key_features,
                "embedding_blob": embedding_blob,
                "skill_audit": skill_audit_dict,
                "is_provisional": next_is_provisional,
            }
        )
        self.db.upsert_part(updated)
        if (
            updated.status == "ANALYZED"
            and updated.embedding_blob is not None
            and not summary.is_provisional
        ):
            assign_dedup_group(self.db, repo_id)
        return self.db.get_part(repo_id) or updated

    async def reembed_all_analyzed(self, *, limit: int = 200) -> int:
        """Re-compute embeddings for ANALYZED records using existing summaries (0 LLM tokens)."""
        parts = self.db.list_parts(status="ANALYZED", limit=limit, include_excluded=False)
        count = 0
        for part in parts:
            embed_text = (
                f"{part.one_line_pitch}\n{part.problem_solved}\n{' '.join(part.key_features)}"
            ).strip() or part.repo_id
            vec = await self.embedder.embed(embed_text)
            if vec is None:
                continue
            updated = part.model_copy(update={"embedding_blob": vector_to_blob(vec)})
            self.db.upsert_part(updated)
            assign_dedup_group(self.db, part.repo_id)
            count += 1
        return count
