"""Single-process ASGI application hosting the Web management console and remote /mcp."""

import hmac
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from git_my_parts.config import get_settings
from git_my_parts.extractor.code_fetcher import CodeFetcher, LocalLruCache
from git_my_parts.mcp_server.server import (
    GitHubApiMetadataFetcher,
    PartsMcpService,
    create_mcp_server,
)
from git_my_parts.models import (
    FEEDBACK_TAGS,
    TAXONOMY_L2_LABELS,
    TAXONOMY_L2_TO_L1,
    AdoptionStatus,
    ComponentType,
    PartReview,
    PartStatus,
    derive_taxonomy_l1,
)
from git_my_parts.scorer.self_audit import GeminiAuditAdvisor, SelfAuditEngine
from git_my_parts.storage.db import CatalogDB

_TEMPLATES_DIR = Path(__file__).with_name("templates")
_PUBLIC_PATHS = frozenset({"/health", "/login"})


def _split_lines(raw: str) -> list[str]:
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def create_web_app(
    *,
    db: CatalogDB | None = None,
    service: PartsMcpService | None = None,
    bearer_token: str | None = None,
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

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next: Any) -> Response:
        if not expected_token or request.url.path in _PUBLIC_PATHS:
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        cookie_token = request.cookies.get("gmp_session", "")

        is_valid = (
            bool(token) and hmac.compare_digest(token, expected_token)
        ) or (
            bool(cookie_token) and hmac.compare_digest(cookie_token, expected_token)
        )
        if is_valid:
            return await call_next(request)

        if request.url.path.startswith("/mcp") or request.method != "GET":
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        return RedirectResponse(url="/login", status_code=303)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        stats = db.get_catalog_stats()
        return {"status": "ok", "parts_total": stats["total"], "analyzed": stats["analyzed"]}

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        return templates.TemplateResponse(request, "login.html", {"error": ""})

    @app.post("/login")
    async def login_submit(request: Request, token: str = Form(...)) -> Response:
        if expected_token and not hmac.compare_digest(token.strip(), expected_token):
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": "토큰이 올바르지 않습니다."},
                status_code=401,
            )
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie("gmp_session", token.strip(), httponly=True, samesite="lax")
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        q: str = "",
        status: str = "",
        component_type: str = "",
        min_stars: int = 0,
        needs_review: str = "",
    ) -> Response:
        parts = db.list_parts(
            status=status or None,
            component_type=component_type or None,
            needs_review=True if needs_review == "1" else None,
            min_stars=min_stars,
            query=q or None,
        )
        stats = db.get_catalog_stats()
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "parts": parts,
                "stats": stats,
                "q": q,
                "status": status,
                "component_type": component_type,
                "min_stars": min_stars,
                "needs_review": needs_review == "1",
            },
        )

    @app.post("/manual")
    async def add_manual(url: str = Form(...), analyze_now: str = Form("")) -> Response:
        await service.add_manual_repo(url=url.strip(), analyze_now=analyze_now == "1")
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

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request) -> Response:
        return templates.TemplateResponse(
            request,
            "settings.html",
            {
                "configs": db.list_all_config(),
                "keywords": db.list_all_keywords(),
                "missed_logs": db.list_missed_viral_logs(limit=50),
            },
        )

    @app.post("/settings/config")
    async def update_config(
        config_key: str = Form(...),
        config_value: str = Form(...),
    ) -> Response:
        db.set_config(config_key.strip(), config_value.strip(), source="manual")
        return RedirectResponse(url="/settings", status_code=303)

    @app.post("/settings/keywords")
    async def add_keyword(
        keyword: str = Form(...),
        track_target: str = Form("track1"),
    ) -> Response:
        db.add_keyword(keyword.strip(), track_target=track_target, source="manual")
        return RedirectResponse(url="/settings", status_code=303)

    @app.post("/settings/keywords/{keyword}/toggle")
    async def toggle_keyword(keyword: str, is_active: str = Form(...)) -> Response:
        db.toggle_keyword(keyword, is_active=is_active == "1")
        return RedirectResponse(url="/settings", status_code=303)

    @app.get("/parts/{repo_id:path}", response_class=HTMLResponse)
    async def part_detail(request: Request, repo_id: str) -> Response:
        part = db.get_part(repo_id)
        if part is None:
            raise HTTPException(status_code=404, detail="Part not found")
        return templates.TemplateResponse(
            request,
            "part_detail.html",
            {
                "part": part,
                "taxonomy_labels": TAXONOMY_L2_LABELS,
                "reviews": db.list_part_reviews(repo_id),
                "feedback_tags": FEEDBACK_TAGS,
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

    @app.post("/parts/{repo_id:path}/resummarize")
    async def part_resummarize(repo_id: str) -> Response:
        if service.manual_analyzer is None or not hasattr(service.manual_analyzer, "resummarize"):
            raise HTTPException(status_code=501, detail="Resummarize requires GEMINI_API_KEY")
        await service.manual_analyzer.resummarize(repo_id)
        return RedirectResponse(url=f"/parts/{repo_id}", status_code=303)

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
