CREATE TABLE IF NOT EXISTS parts_catalog (
    repo_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    default_branch TEXT NOT NULL DEFAULT 'main',
    source_track TEXT NOT NULL CHECK(source_track IN ('trend', 'evergreen', 'manual')),
    priority TEXT NOT NULL CHECK(priority IN ('P0', 'P1', 'P2')) DEFAULT 'P1',
    status TEXT NOT NULL CHECK(status IN ('PENDING', 'ANALYZED', 'SKIPPED', 'FAILED')) DEFAULT 'PENDING',
    last_commit_sha TEXT DEFAULT '',

    stars INTEGER DEFAULT 0,
    forks INTEGER DEFAULT 0,
    main_language TEXT DEFAULT 'Unknown',
    dependency_weight INTEGER DEFAULT 3 CHECK(dependency_weight BETWEEN 1 AND 5),
    dependency_summary TEXT DEFAULT '',
    has_tests INTEGER DEFAULT 0,

    is_valuable_prob REAL DEFAULT 0.0,
    is_standalone_component INTEGER DEFAULT 0,
    has_mcp_support INTEGER DEFAULT 0,
    has_reusable_prompts INTEGER DEFAULT 0,
    component_type TEXT DEFAULT 'Code_Tool' CHECK(
        component_type IN ('Code_Tool', 'MCP_Server', 'Prompt_Skill', 'Planning_Spec_Workflow')
    ),
    taxonomy_l1 TEXT DEFAULT '',
    taxonomy_l2 TEXT DEFAULT '',

    score_quality REAL DEFAULT 0.0,
    score_performance REAL DEFAULT 0.0,
    score_trend REAL DEFAULT 0.0,
    score_compatibility REAL DEFAULT 0.0,
    score_maintenance REAL DEFAULT 0.0,
    score_lightness REAL DEFAULT 0.0,
    score_future_value REAL DEFAULT 0.0,
    total_score REAL DEFAULT 0.0,
    confidence REAL DEFAULT 0.0,

    core_code_paths_json TEXT DEFAULT '[]',
    core_prompt_paths_json TEXT DEFAULT '[]',
    core_spec_paths_json TEXT DEFAULT '[]',

    one_line_pitch TEXT DEFAULT '',
    problem_solved TEXT DEFAULT '',
    key_features_json TEXT DEFAULT '[]',

    embedding_blob BLOB DEFAULT NULL,
    primary_repo_id TEXT DEFAULT NULL,
    drop_stage TEXT DEFAULT NULL CHECK(
        drop_stage IS NULL OR drop_stage IN ('STAGE_2_STATIC', 'STAGE_3_DECISION')
    ),
    drop_reason TEXT DEFAULT '',
    use_count INTEGER DEFAULT 0,
    last_used_at TIMESTAMP DEFAULT NULL,
    user_rating REAL DEFAULT NULL,
    adoption_status TEXT DEFAULT NULL CHECK(
        adoption_status IS NULL OR adoption_status IN ('TRIED', 'ADOPTED', 'DROPPED')
    ),
    analyzed_by TEXT DEFAULT '',
    is_provisional INTEGER DEFAULT 0,
    needs_review INTEGER DEFAULT 0,
    is_favorite INTEGER DEFAULT 0,
    skill_audit_json TEXT DEFAULT '',
    repo_health TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(
        repo_health IN ('ACTIVE', 'STALE', 'PROBATION', 'ARCHIVED', 'SUNSET', 'QUARANTINED')
    ),
    health_reason TEXT DEFAULT '',
    hygiene_flags_json TEXT DEFAULT '[]',
    github_etag TEXT DEFAULT '',
    repo_created_at TIMESTAMP DEFAULT NULL,
    repo_pushed_at TIMESTAMP DEFAULT NULL,
    metadata_refreshed_at TIMESTAMP DEFAULT NULL,
    ai_analyzed_at TIMESTAMP DEFAULT NULL,
    analyzed_commit_sha TEXT DEFAULT '',
    readme_sha256 TEXT DEFAULT '',
    needs_reanalysis INTEGER DEFAULT 0,
    stars_at_analysis INTEGER DEFAULT 0,
    retry_count INTEGER DEFAULT 0,
    next_retry_at TIMESTAMP DEFAULT NULL,
    error_message TEXT DEFAULT '',
    manual_summarized_at TIMESTAMP DEFAULT NULL,
    community_source TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_parts_status_priority ON parts_catalog(status, priority);
CREATE INDEX IF NOT EXISTS idx_parts_component_type ON parts_catalog(component_type);
CREATE INDEX IF NOT EXISTS idx_parts_taxonomy ON parts_catalog(taxonomy_l1, taxonomy_l2);
CREATE INDEX IF NOT EXISTS idx_parts_total_score ON parts_catalog(total_score DESC);
CREATE INDEX IF NOT EXISTS idx_parts_primary ON parts_catalog(primary_repo_id);
CREATE INDEX IF NOT EXISTS idx_parts_use_count ON parts_catalog(use_count DESC) WHERE use_count > 0;
CREATE INDEX IF NOT EXISTS idx_parts_provisional ON parts_catalog(is_provisional) WHERE is_provisional = 1;
CREATE INDEX IF NOT EXISTS idx_parts_created_at ON parts_catalog(created_at DESC, LOWER(repo_id));
CREATE INDEX IF NOT EXISTS idx_parts_updated_at ON parts_catalog(updated_at DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_parts_stars ON parts_catalog(stars DESC, total_score DESC);
CREATE INDEX IF NOT EXISTS idx_parts_needs_review ON parts_catalog(needs_review) WHERE needs_review = 1;

CREATE VIRTUAL TABLE IF NOT EXISTS parts_fts USING fts5(
    repo_id UNINDEXED,
    one_line_pitch,
    problem_solved,
    key_features_json,
    component_type,
    taxonomy_l1,
    taxonomy_l2,
    main_language,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS quota_usage (
    usage_date TEXT NOT NULL,
    model_tier TEXT NOT NULL CHECK(model_tier IN ('decision-1', 'flash-lite', 'flash', 'embedding')),
    p0_calls INTEGER DEFAULT 0,
    batch_calls INTEGER DEFAULT 0,
    daily_limit INTEGER NOT NULL,
    PRIMARY KEY (usage_date, model_tier)
);

CREATE TABLE IF NOT EXISTS missed_viral_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id TEXT NOT NULL,
    url TEXT NOT NULL,
    miss_category TEXT NOT NULL CHECK(
        miss_category IN (
            'KEYWORD_BLIND_SPOT',
            'STAR_VELOCITY_SHORTFALL',
            'STAGE_2_FALSE_NEGATIVE',
            'STAGE_3_FALSE_NEGATIVE',
            'RECENT_VIRAL_TIMING'
        )
    ),
    diagnostic_detail TEXT NOT NULL,
    repo_topics_json TEXT DEFAULT '[]',
    stars_at_discovery INTEGER DEFAULT 0,
    recovered_total_score REAL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN', 'RESOLVED')),
    resolved_at TIMESTAMP DEFAULT NULL,
    resolved_note TEXT DEFAULT '',
    reported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_missed_category ON missed_viral_logs(miss_category);
CREATE INDEX IF NOT EXISTS idx_missed_repo_id ON missed_viral_logs(repo_id, id DESC);

CREATE TABLE IF NOT EXISTS dynamic_keywords (
    keyword TEXT PRIMARY KEY,
    track_target TEXT NOT NULL DEFAULT 'track1' CHECK(track_target IN ('track1', 'track2', 'both')),
    is_active INTEGER NOT NULL DEFAULT 1,
    added_source TEXT DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS blocked_keywords (
    keyword TEXT PRIMARY KEY,
    is_active INTEGER NOT NULL DEFAULT 1,
    added_source TEXT DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS system_config (
    config_key TEXT PRIMARY KEY,
    config_value TEXT NOT NULL,
    updated_source TEXT DEFAULT 'seed',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS part_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id TEXT NOT NULL,
    project_name TEXT DEFAULT '',
    adoption_status TEXT NOT NULL CHECK(adoption_status IN ('TRIED', 'ADOPTED', 'DROPPED')),
    satisfaction INTEGER NOT NULL CHECK(satisfaction BETWEEN 1 AND 5),
    feedback_tags_json TEXT DEFAULT '[]',
    review_note TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_reviews_repo_id ON part_reviews(repo_id, id DESC);

CREATE TABLE IF NOT EXISTS awesome_seeds (
    repo_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    domain_label TEXT DEFAULT '커스텀 씨앗',
    domain_query TEXT DEFAULT 'mcp OR agent OR skill',
    is_active INTEGER NOT NULL DEFAULT 1,
    snapshot_repos_json TEXT DEFAULT '[]',
    last_harvested_at TIMESTAMP DEFAULT NULL,
    harvested_count INTEGER DEFAULT 0,
    added_source TEXT DEFAULT 'seed',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS github_trending_cache (
    period TEXT NOT NULL CHECK(period IN ('daily', 'weekly', 'monthly')),
    rank INTEGER NOT NULL CHECK(rank >= 1),
    repo_id TEXT NOT NULL,
    url TEXT NOT NULL,
    description TEXT DEFAULT '',
    language TEXT DEFAULT 'Unknown',
    stars INTEGER DEFAULT 0,
    forks INTEGER DEFAULT 0,
    stars_delta INTEGER DEFAULT 0,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (period, rank)
);

CREATE INDEX IF NOT EXISTS idx_trending_cache_period_repo
    ON github_trending_cache(period, LOWER(repo_id));
