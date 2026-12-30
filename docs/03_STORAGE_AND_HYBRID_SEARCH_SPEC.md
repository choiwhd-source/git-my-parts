# 03. 저장소 및 하이브리드 검색 명세서

## 1. 설계 목표 및 인프라 제약 조건
- **부품(Parts) 카탈로그 중심 스키마:** 단순 레포지토리 북마크가 아니라, **7대 루브릭 정밀 점수**, **고정 2단계 분류(`taxonomy_l1`, `taxonomy_l2`)**, **핵심 코드/프롬프트 파일 경로(`core_code_paths`, `core_prompt_paths`)**를 1급 컬럼으로 관리하여 다차원 필터링과 즉각적인 지연 추출(Lazy Extraction)을 지원한다.
- **저자원·고성능 단일 스토리지 (1GB RAM VPS 완벽 호환):**
  - 무거운 외부 Vector DB 데몬(ChromaDB 서버, Qdrant 컨테이너 등)을 별도로 띄우면 Oracle Cloud Always Free VM(1GB RAM)에서 OOM(Out-Of-Memory)이 발생할 수 있다.
  - 따라서 **SQLite3 (WAL 모드)** 단일 데이터베이스를 중심으로 **정형 메타데이터 + `FTS5` (BM25 키워드 전문 검색) + 경량 벡터 임베딩 인덱스(`sqlite-vec` 또는 정규화 Float32 BLOB 코사인 연산)**를 통합한다.
  - 수만 건 이하의 개인용 부품 아카이브 규모에서 이 구조는 메모리 50MB 미만으로 **10ms 이내(Sub-10ms)**의 하이브리드 검색 속도를 보장한다.

---

## 2. 데이터베이스 스키마 (SQLite DDL)

### 2.1 메인 카탈로그 테이블 (`parts_catalog`)

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
```

> **동시 쓰기 충돌 방어 (`SQLITE_BUSY` 방지):** `gmp-daemon`(배치 쓰기)과 `gmp-mcp`(`use_count` 갱신, `add_manual_repo` 쓰기)가 동시에 DB를 갱신하므로, 모든 연결은 `busy_timeout = 5000`을 설정하고 쓰기 트랜잭션 시작 시 `BEGIN IMMEDIATE`를 사용하여 잠금 경합을 안전하게 직렬화한다.

```sql

CREATE TABLE IF NOT EXISTS parts_catalog (
    repo_id TEXT PRIMARY KEY,                  -- 'owner/repo-name' (고유 식별자)
    url TEXT NOT NULL,                         -- 'https://github.com/owner/repo-name'
    default_branch TEXT NOT NULL DEFAULT 'main',
    source_track TEXT NOT NULL CHECK(source_track IN ('trend', 'evergreen', 'manual')),
    priority TEXT NOT NULL CHECK(priority IN ('P0', 'P1', 'P2')) DEFAULT 'P1',
    status TEXT NOT NULL CHECK(status IN ('PENDING', 'ANALYZED', 'SKIPPED', 'FAILED')) DEFAULT 'PENDING',
    last_commit_sha TEXT DEFAULT '',

    -- 1. 0토큰 정적 분석 지표 (Static Metrics)
    stars INTEGER DEFAULT 0,
    forks INTEGER DEFAULT 0,
    main_language TEXT DEFAULT 'Unknown',
    dependency_weight INTEGER DEFAULT 3 CHECK(dependency_weight BETWEEN 1 AND 5), -- 1(초경량) ~ 5(매우 무거움)
    dependency_summary TEXT DEFAULT '',        -- 패키지 수 및 주요 무거운 의존성 요약 문자열
    has_tests INTEGER DEFAULT 0,               -- Boolean (0 or 1)

    -- 2. AI 게이트키퍼, 부품 유형 및 고정 분류 (Decision Catalog)
    is_valuable_prob REAL DEFAULT 0.0,         -- 0.0 ~ 1.0
    is_standalone_component INTEGER DEFAULT 0, -- Boolean (0 or 1)
    has_mcp_support INTEGER DEFAULT 0,         -- Boolean (0 or 1)
    has_reusable_prompts INTEGER DEFAULT 0,    -- Boolean (0 or 1)
    component_type TEXT DEFAULT 'Code_Tool' CHECK(
        component_type IN ('Code_Tool', 'MCP_Server', 'Prompt_Skill', 'Planning_Spec_Workflow')
    ),
    taxonomy_l1 TEXT DEFAULT '',               -- 5대 대분류 중 1
    taxonomy_l2 TEXT DEFAULT '',               -- 세부 소분류 중 1

    -- 3. 7대 핵심 루브릭 정밀 점수 (1.00 ~ 5.00 연속 가중 점수)
    score_quality REAL DEFAULT 0.0,
    score_performance REAL DEFAULT 0.0,
    score_trend REAL DEFAULT 0.0,
    score_compatibility REAL DEFAULT 0.0,
    score_maintenance REAL DEFAULT 0.0,
    score_lightness REAL DEFAULT 0.0,
    score_future_value REAL DEFAULT 0.0,
    total_score REAL DEFAULT 0.0,              -- 기본 균등 가중 평균
    confidence REAL DEFAULT 0.0,               -- AI 판단 신뢰도 (0.0 ~ 1.0)

    -- 4. 핵심 부품 파일 경로 (JSON Array of Strings)
    core_code_paths_json TEXT DEFAULT '[]',    -- 확률 상위 3개 코드 파일 경로
    core_prompt_paths_json TEXT DEFAULT '[]',  -- 확률 상위 2개 프롬프트 파일 경로
    core_spec_paths_json TEXT DEFAULT '[]',    -- 확률 상위 2개 기획/설계 템플릿·워크플로우·AI 룰 파일 경로

    -- 5. 선별적 텍스트 요약 (통과 레포 전용)
    one_line_pitch TEXT DEFAULT '',
    problem_solved TEXT DEFAULT '',
    key_features_json TEXT DEFAULT '[]',       -- 핵심 기능 키워드 리스트

    -- 6. 벡터 임베딩, 중복 그룹핑, 탈락 추적 및 실사용(ROI) 운영 메타데이터
    embedding_blob BLOB DEFAULT NULL,          -- L2 정규화된 Float32 벡터 (gemini-embedding-001)
    primary_repo_id TEXT DEFAULT NULL,         -- 4조건 동일 중복 부품인 경우 최고점 대표 부품의 repo_id 기록 (자기 자신이 대표면 NULL)
    drop_stage TEXT DEFAULT NULL CHECK(
        drop_stage IS NULL OR drop_stage IN ('STAGE_2_STATIC', 'STAGE_3_DECISION')
    ),                                         -- 필터 탈락 단계 기록 ('Why Missed?' 진단용)
    drop_reason TEXT DEFAULT '',               -- 구체적 탈락 수치 및 사유 (예: 'is_valuable_prob(0.61) < 0.70')
    use_count INTEGER DEFAULT 0,               -- fetch_part_code로 실제 코드/템플릿을 추출해 간 실사용 횟수
    last_used_at TIMESTAMP DEFAULT NULL,       -- 최근 실사용 시각
    user_rating REAL DEFAULT NULL,             -- 최근 실사용 만족도 (1.0 ~ 5.0)
    adoption_status TEXT DEFAULT NULL CHECK(
        adoption_status IS NULL OR adoption_status IN ('TRIED', 'ADOPTED', 'DROPPED')
    ),                                         -- 실사용 채택 상태
    is_favorite INTEGER DEFAULT 0,             -- 즐겨찾기 (0/1). 사용자 토글 전용이며 upsert_part 재분석 경로는 값을 덮어쓰지 않는다
    analyzed_by TEXT DEFAULT '',               -- 'gemini-decision-1' | 'gemini-flash-lite' | 'gemini-flash'
    is_provisional INTEGER DEFAULT 0,          -- 폴백 모델로 임시 채점된 경우 1 (Self-Healing 대상)
    needs_review INTEGER DEFAULT 0,            -- confidence < 0.65 인 경우 1
    skill_audit_json TEXT DEFAULT '',          -- 스킬 호환성 및 공통 0토큰 보안 감사 결과 JSON
    repo_health TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(
        repo_health IN ('ACTIVE', 'STALE', 'PROBATION', 'ARCHIVED', 'SUNSET', 'QUARANTINED')
    ),                                         -- 생명주기 및 위생 격리 상태
    health_reason TEXT DEFAULT '',             -- 상태 전이 사유 ('http_404', 'archived', 'zombie_hype', 'security_high', 'user_dropped' 등)
    hygiene_flags_json TEXT DEFAULT '[]',      -- 0토큰 경고 플래그 JSON 배열 ('ZOMBIE_HYPE', 'LOW_ENGAGEMENT_RATIO', 'CORE_PATHS_DRIFTED' 등)
    github_etag TEXT DEFAULT '',               -- GitHub REST API If-None-Match 조건부 요청용 ETag (304 무료)
    repo_created_at TIMESTAMP DEFAULT NULL,    -- GitHub 저장소 생성일 (PROBATION 및 active_lifespan_days 계산용)
    repo_pushed_at TIMESTAMP DEFAULT NULL,     -- GitHub 마지막 푸시 시각
    metadata_refreshed_at TIMESTAMP DEFAULT NULL, -- 마지막 0토큰 GitHub 팩트 동기화 시각
    ai_analyzed_at TIMESTAMP DEFAULT NULL,     -- 마지막 AI 정성 분석/요약 시각 (마이그레이션 시 기존 ANALYZED는 updated_at 초기화)
    analyzed_commit_sha TEXT DEFAULT '',       -- AI가 마지막으로 해석한 커밋 SHA
    readme_sha256 TEXT DEFAULT '',             -- AI 분석 시점 다이어트된 README 지문 ('sha256:len')
    needs_reanalysis INTEGER DEFAULT 0,        -- Semantic Drift 감지 시 1 (여유 할당량 점진적 재분석 대상)
    stars_at_analysis INTEGER DEFAULT 0,       -- AI 분석 시점 스타 수 (2배 급증 Drift 및 성장 추세 판별용)
    retry_count INTEGER DEFAULT 0,             -- 일시적 네트워크/5xx 오류 재시도 횟수 (최대 3회 후 FAILED)
    next_retry_at TIMESTAMP DEFAULT NULL,      -- 지수 백오프 기반 다음 재시도 시각
    error_message TEXT DEFAULT '',
    manual_summarized_at TIMESTAMP DEFAULT NULL, -- 웹 UI에서 사용자가 직접 AI 요약 (재)생성을 실행한 최근 시각
    community_source TEXT DEFAULT '',          -- 커뮤니티 발굴 출처 배지 (예: 'HN 180pts', 'r/LocalLLaMA 95↑')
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
CREATE INDEX IF NOT EXISTS idx_parts_manual_summarized_at ON parts_catalog(manual_summarized_at DESC) WHERE manual_summarized_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_parts_stars ON parts_catalog(stars DESC, total_score DESC);
CREATE INDEX IF NOT EXISTS idx_parts_needs_review ON parts_catalog(needs_review) WHERE needs_review = 1;
CREATE INDEX IF NOT EXISTS idx_parts_health ON parts_catalog(repo_health);
CREATE INDEX IF NOT EXISTS idx_parts_reanalysis ON parts_catalog(needs_reanalysis) WHERE needs_reanalysis = 1;
CREATE INDEX IF NOT EXISTS idx_parts_meta_refreshed ON parts_catalog(metadata_refreshed_at ASC);
```

### 2.2 전문 검색 인덱스 (`parts_fts`)
기술 스택명(`FastMCP`, `STM32`, `Playwright`, `vLLM`, `PRD`, `CursorRules` 등)의 정확한 키워드 매칭을 위해 SQLite 내장 `FTS5` 가상 테이블을 연동한다.

```sql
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
```

- **FTS5 동기화 무결성 규칙:** `parts_catalog`에 `ANALYZED` 레코드를 Upsert하거나 Self-Healing으로 재채점할 때는 반드시 동일 트랜잭션 내에서 `DELETE FROM parts_fts WHERE repo_id = ?` 후 `INSERT`를 수행하여 중복 행 누적을 방지한다.
- **한국어 토크나이저 전략화 & 공백·구분자 무감각 보정:** `unicode61`은 공백/구두점 기반이므로 한국어 조사(예: `"파서를"`)나 붙여쓰기/케밥·스네이크 케이스 표기 차이(`"bug hunter"` vs `"bughunter"`/`"bug-hunter"`/`"bug_hunter"`) 매칭에 한계가 있다. 기본값은 `unicode61` + 한/영 공백 정규화 키워드(`key_features`)를 사용하되, `Fts5KeywordRetriever`에서 공백·`-`·`_` 제거 소문자 정규화 매칭을 병행 보정하고 `KeywordRetriever` 전략 인터페이스를 통해 `trigram` 토크나이저와 `gmp eval --module search`에서 성능을 비교·교체할 수 있게 설계한다.
- **무중단 SQLite WAL 스냅샷 백업:** 서비스 중단 없이 `VACUUM INTO`를 사용해 `data/backups/parts_catalog_YYYYMMDD.db` 스냅샷을 생성하고 최근 7일분만 롤링 보관한다 (`gmp backup` CLI 지원).
- **대소문자 무감각 `repo_id` 정규화 & 중복 병합:** `parts_catalog` 조회(`get_part`) 및 적재(`upsert_part`) 시 `LOWER(repo_id) = LOWER(?)`로 기존 정규 `repo_id`를 우선 매칭하여 대소문자 표기 차이로 인한 중복 저장을 방지한다. 기존 DB에 대소문자 충돌 행이 남아 있을 경우 `CatalogDB.deduplicate_case_collisions()`로 0토큰 병합(`ANALYZED`/고득점 생존, `use_count` 합산, 참조 테이블 재연결, `parts_fts` 동기화)한다.

### 2.3 일일 할당량 및 작업 큐 추적 테이블 (`quota_usage`)
Google AI Studio 모델별 일일 무료 할당량과 P0 예약제(20% 보호)를 정확히 통제하기 위한 카운터 테이블이다.

```sql
CREATE TABLE IF NOT EXISTS quota_usage (
    usage_date TEXT NOT NULL,                  -- 'YYYY-MM-DD' (UTC 기준, KST 09:00 리셋)
    model_tier TEXT NOT NULL CHECK(model_tier IN ('decision-1', 'flash-lite', 'flash', 'embedding')),
    p0_calls INTEGER DEFAULT 0,
    batch_calls INTEGER DEFAULT 0,             -- P1 + P2 호출 수
    daily_limit INTEGER NOT NULL,
    PRIMARY KEY (usage_date, model_tier)
);
```

### 2.4 바이럴 누락 오답노트 (`missed_viral_logs`) 및 동적 수집 키워드 (`dynamic_keywords`)
수동 URL 인입 시 0토큰 `Why Missed?` 진단기가 밝혀낸 누락 원인을 누적 기록하고, 월간 자가 진단(Self-Audit)에서 제안된 신규 키워드를 코드 재배포 없이 즉시 반영하기 위한 테이블이다.

```sql
-- 1. 바이럴 프로젝트 누락 원인 오답노트 테이블
CREATE TABLE IF NOT EXISTS missed_viral_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id TEXT NOT NULL,                     -- 'owner/repo-name'
    url TEXT NOT NULL,
    miss_category TEXT NOT NULL CHECK(
        miss_category IN (
            'KEYWORD_BLIND_SPOT',              -- 스타는 충분하나 수집 키워드/토픽 불일치로 검색 누락
            'STAR_VELOCITY_SHORTFALL',         -- 생성일 대비 스타 수가 Track 1/2 최소 기준 미달
            'STAGE_2_FALSE_NEGATIVE',          -- 0토큰 정적 필터(README 길이/외부 링크 등)에서 과잉 차단됨
            'STAGE_3_FALSE_NEGATIVE',          -- Decision 1 점수/확률 임계치 미달로 탈락했으나 사용자가 수동 복구함
            'RECENT_VIRAL_TIMING'              -- 조건은 충족하나 직전 배치 이후 급상승하여 다음 배치 대기 중이었음
        )
    ),
    diagnostic_detail TEXT NOT NULL,           -- 구체적 진단 메시지 (예: 'Missing topics: ["a2a", "context-engineering"]')
    repo_topics_json TEXT DEFAULT '[]',        -- 발견 당시 GitHub topics 배열 (신규 키워드 마이닝용)
    stars_at_discovery INTEGER DEFAULT 0,
    recovered_total_score REAL DEFAULT 0.0,    -- P0 강제 분석 완료 후 부여된 종합 점수
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN', 'RESOLVED')),
    resolved_at TIMESTAMP DEFAULT NULL,
    resolved_note TEXT DEFAULT '',
    reported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_missed_category ON missed_viral_logs(miss_category);
CREATE INDEX IF NOT EXISTS idx_missed_repo_id ON missed_viral_logs(repo_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_missed_status ON missed_viral_logs(status, id DESC);

-- 2. 재배포 없는 동적 수집 키워드 관리 테이블
CREATE TABLE IF NOT EXISTS dynamic_keywords (
    keyword TEXT PRIMARY KEY,                  -- 예: 'a2a', 'context-engineering', 'spec-kit'
    track_target TEXT NOT NULL DEFAULT 'track1' CHECK(track_target IN ('track1', 'track2', 'both')),
    is_active INTEGER NOT NULL DEFAULT 1,
    added_source TEXT DEFAULT 'manual',        -- 'seed' | 'manual' | 'self_audit'
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 3. 동적 임계치·검색 파라미터 설정 테이블 (Self-Audit 및 Eval 보정값 반영)
CREATE TABLE IF NOT EXISTS system_config (
    config_key TEXT PRIMARY KEY,               -- 예: 'threshold.is_valuable.default', 'dedup.cosine_threshold'
    config_value TEXT NOT NULL,
    updated_source TEXT DEFAULT 'seed',        -- 'seed' | 'manual' | 'self_audit' | 'eval'
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 4. 0토큰 제외 키워드 차단 테이블
CREATE TABLE IF NOT EXISTS blocked_keywords (
    keyword TEXT PRIMARY KEY,                  -- 예: 'crypto', 'web3', 'gambling'
    is_active INTEGER NOT NULL DEFAULT 1,
    added_source TEXT DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

- **즐겨찾기(`is_favorite`):** 후기 입력 비용이 커서 실사용 리뷰가 거의 쌓이지 않으므로, 한 번의 클릭으로 부품을 표시하는 0/1 컬럼을 둔다. `CatalogDB.set_favorite(repo_id, value)`만 값을 바꾸며(멱등, 없는 레포는 `False` 반환), `upsert_part`의 `ON CONFLICT` 갱신 목록에서는 제외하여 재분석·재수집이 값을 지우지 않는다. 기존 DB는 `initialize()`의 `ALTER TABLE ... ADD COLUMN`으로 이관하고, 중복 레포 병합 시에는 하나라도 즐겨찾기면 생존 레코드에 승계한다. `list_parts`/`count_parts`는 `favorite=True` 필터를 제공한다.
- **0토큰 `org_tier` 빅테크·공식 기관 분류 및 대시보드 필터:** `repo_id`의 `owner`를 정적 화이트리스트(`ENTERPRISE_OFFICIAL`, `VERIFIED_TEAM`, `COMMUNITY`)로 0토큰 분류하고, `CatalogDB.list_parts(org_tier=...)` 및 웹 대시보드에서 공식/검증 기관 필터와 배지를 제공한다. 화이트리스트에 없는 공식 조직(예: `google-antigravity`, `google-research`, `googlechrome`, `android`, `flutter`, `strands-agents`, `ai-dynamo`, `vercel-labs`, `tencent`, `volcengine`, `paddlepaddle`, `modelscope`, `ibm`, `jetbrains`, `mozilla`)은 `COMMUNITY`로 오분류되므로 `ENTERPRISE_OFFICIAL`에 브랜드와 함께 등록하고, 개명된 검증 조직(`openhands`)은 `VERIFIED_TEAM`에 등록한다. 신규 owner는 조직 계정의 이름·블로그 도메인이 브랜드와 일치하는지 사람이 확인한 뒤에만 추가한다.
- **오답노트(`missed_viral_logs`) 자동 해소 규격:** `RECENT_VIRAL_TIMING`(`auto:normal_timing`) 및 `STAR_VELOCITY_SHORTFALL`(`auto:star_gate_by_design`)은 기록 시 즉시 `status = 'RESOLVED'`로 저장해 비조치 노이즈를 차단하며, `CatalogDB.add_keyword()`로 새 수집 키워드 추가 시 일치하는 토픽을 가진 `OPEN` `KEYWORD_BLIND_SPOT` 행을 자동 `RESOLVED`(`keyword_added:<kw>`)로 전환한다.

- **기본 `system_config` 시드 키:**
  - `threshold.is_valuable.default` = `'0.70'`
  - `threshold.is_valuable.Planning_Spec_Workflow` = `'0.60'` (Self-Audit 보정 대상)
  - `gate.min_stars.default` = `'2000'`
  - `gate.min_stars.niche` = `'1000'`
  - `gate.min_stars.community` = `'1000'`
  - `community.subreddits` = `'ClaudeAI,ClaudeCode,mcp,AI_Agents,cursor,GeminiAI,LocalLLaMA,ollama,gamedev,Unity3D,PixelArt,reactjs,embedded,programming,selfhosted'`
  - `curated.feeds` = `DEFAULT_CURATED_FEEDS` (24개 기본 RSS/Atom/Trendshift/GitTrend 소스)
  - `dedup.cosine_threshold` = `'0.90'`
  - `search.bm25_k` = `'2.0'`
  - `search.fusion_mode` = `'linear'` (`'linear'` | `'rrf'`)

### 2.5 실사용 리뷰 및 AI 품질 피드백 테이블 (`part_reviews`)
실제 프로젝트에 부품을 적용한 뒤 만족도, 채택 여부, 트러블슈팅 메모, AI 요약/분류 피드백 태그를 누적 기록한다.

```sql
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
```

### 2.6 GitHub Trending 스냅샷 캐시 테이블 (`github_trending_cache`)
GitHub 공식 Trending(`daily`/`weekly`/`monthly`) 파싱 결과를 기간별 원자적 스냅샷으로 저장한다. 파싱 실패나 빈 응답 시 기존 스냅샷을 보존해 `/trends` 페이지의 무중단 폴백을 보장한다.

```sql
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
```

---

## 3. 3단 하이브리드 검색 및 목적별 동적 리랭킹 알고리즘

IDE에서 MCP 툴(`search_parts`)을 호출하면 단순 벡터 유사도가 아닌 아래 **3단 파이프라인**으로 최적의 후보 부품 2~5개를 반환한다.

### Step 1: 메타데이터 하드 필터링 (SQL `WHERE` 절)
- 기본 조건: `status = 'ANALYZED' AND repo_health IN ('ACTIVE', 'STALE', 'PROBATION')` *(P0 강제 승격 및 유형별 동적 임계치 완화로 통과한 부품도 검색에서 누락되지 않도록 `status`를 단일 진실 공급원으로 사용하되, `ARCHIVED`, `SUNSET`, `QUARANTINED` 상태 레포는 기본 검색에서 격리한다. `include_archived` / `include_sunset` 옵션이 명시적으로 `True`일 때만 해당 상태를 포함한다. `QUARANTINED`는 관리자 확인 및 격리 해제 전까지 기본 검색·추출에서 차단한다.)*
- **재수집 덮어쓰기 방지(Soft-Tombstone):** 크롤러(`trend`/`evergreen`/`community`/`feeds`)는 이미 `SUNSET` 또는 `QUARANTINED`로 분류된 `repo_id`를 `PENDING`/`ACTIVE`로 덮어쓰지 않고 보존한다.
- 선택 필터:
  - `component_type`: `'Code_Tool'` | `'MCP_Server'` | `'Prompt_Skill'` | `'Planning_Spec_Workflow'` (예: 기획/설계 템플릿만 정확히 필터링할 때 `'Planning_Spec_Workflow'` 지정)
  - `taxonomy_l1`, `taxonomy_l2` (정규 Enum 코드 기준) 일치 여부
  - `max_dep_weight`: 지정된 의존성 무게 이하만 통과 (예: 무거운 `torch`/`cuda` 의존 레포 제외)
  - `only_mcp`: `has_mcp_support = 1`
  - `only_prompts`: `has_reusable_prompts = 1`
  - `language`: 특정 프로그래밍 언어 필터
  - `min_stars`: `stars >= ?` (기본값 `0`, 검증된 대형 오픈소스만 걸러낼 때 지정)

### Step 2: 의미 검색(Vector) + 키워드 검색(FTS5 BM25) 결합
하드 필터를 통과한 후보군에 대해 다음 두 점수를 각각 `[0.0, 1.0]` 구간으로 정규화하여 산출한다:
1. **$S_{\text{semantic}}$ (의미 유사도):** 검색 쿼리 임베딩($\vec{q}$)과 레포지토리 요약 임베딩($\vec{v}$, `one_line_pitch + problem_solved + key_features`) 간의 코사인 유사도($\max(0.0, \vec{q} \cdot \vec{v})$).
2. **$S_{\text{keyword}}$ (키워드 매칭):** SQLite `bm25(parts_fts)` 반환값 $b$는 음수(작을수록 우수)이므로, 매칭된 행에 대해 포화 정규화 공식 $S_{\text{keyword}} = \frac{-b}{-b + k} \in [0.0, 1.0)$ (기본 $k = 2.0$, 미매칭 행은 $0.0$)를 적용한다.

### Step 3: 7대 루브릭 목적별 동적 가중치(Dynamic Rubric Profile) 결합
사용자의 검색 의도(`sort_preference`)에 따라 7대 루브릭의 가중치 벡터 $\vec{w}$ (합계 = `1.00`)를 동적으로 변경하여 루브릭 점수 $S_{\text{rubric}} \in [0.0, 1.0]$ ($\text{가중 평균} / 5.0$)을 계산한다.

| `sort_preference` 모드 | 7대 루브릭 가중치 배분 (합계 = `1.00`) | 활용 시나리오 |
| :--- | :--- | :--- |
| **`balanced` (기본값)** | 7대 지표 균등 (`1/7 ≈ 0.143`씩) | 일반적인 우수 부품 탐색 |
| **`lightweight` (이식성 최우선)** | **가벼움 0.35 + 호환성 0.30 + 퀄리티 0.20** + 유지보수 0.05 + 성능 0.04 + 미래가치 0.03 + 트렌드 0.03 | 내 프로젝트에 의존성 충돌 없이 빠르게 복사·이식할 때 |
| **`performance` (성능 최우선)** | **성능 0.40 + 퀄리티 0.30 + 유지보수 0.20** + 호환성 0.04 + 가벼움 0.02 + 미래가치 0.02 + 트렌드 0.02 | 고속 파서, 추론 엔진, 저지연 라이브러리를 찾을 때 |
| **`cutting_edge` (최신 트렌드)** | **트렌드 0.40 + 미래가치 0.30 + 호환성 0.20** + 퀄리티 0.04 + 성능 0.02 + 유지보수 0.02 + 가벼움 0.02 | 최신 MCP 스킬, 신규 에이전트 패턴, 시스템 프롬프트를 찾을 때 |
| **`production` (안정성 최우선)** | **유지보수 0.35 + 퀄리티 0.35 + 호환성 0.20** + 성능 0.04 + 가벼움 0.03 + 미래가치 0.02 + 트렌드 0.01 | 장기 운영 서비스에 도입할 신뢰도 높은 부품을 찾을 때 |

#### 최종 랭킹 결합 전략 (`ScoreFusionStrategy`)
- **기본 전략 (`linear`, 선형 가중합):**
  $$\text{FinalScore} = 0.50 \cdot S_{\text{semantic}} + 0.20 \cdot S_{\text{keyword}} + 0.30 \cdot S_{\text{rubric}}$$
- **대안 전략 (`rrf`, Reciprocal Rank Fusion):**
  $$\text{RRF}(d) = \frac{1}{60 + \text{rank}_{\text{sem}}(d)} + \frac{1}{60 + \text{rank}_{\text{kw}}(d)}, \quad \text{FinalScore} = 0.70 \cdot \text{Norm}(\text{RRF}(d)) + 0.30 \cdot S_{\text{rubric}}$$
- 두 전략은 `ScoreFusionStrategy` 인터페이스로 교체 가능하며, `gmp eval --module search` 벤치마크 결과에 따라 `system_config`의 `search.fusion_mode`로 전환한다.
- **실사용 리뷰 개인화 보정:** `ADOPTED`이면서 `user_rating >= 4.0`인 검증 부품에는 `+0.15` 부스트를, `DROPPED`이면서 `user_rating <= 2.0`인 비선호 부품에는 `-0.25` 감점을 적용하여 동일 시행착오를 방지한다.
- **신선도 및 숙성 상태 보정:** `PROBATION`(생성 30일 미만 신생 트렌드)은 기본 검색에 포함하되 `-0.12` 소폭 감점 및 `[PROBATION]` 경고 배지를 부여한다. `STALE`(장기 미갱신)은 `-0.10` 감점 및 신선도 경고 배지를 부여한다.

---

## 4. 0토큰 중복 부품 안전 그룹핑 (4-Condition Vector Grouping)

유사한 기능을 가진 레포지토리들이 검색 결과창을 도배하는 것을 막되, **프로그래밍 언어나 구현 형태(코드 vs 프롬프트)가 다른 대체재가 억울하게 삭제·누락되는 문제를 원천 방지**하기 위해 아래 규칙으로 0토큰 중복 정리를 수행한다.

### 4.1 중복 그룹핑 발동 4대 필수 조건 (모두 충족 시에만 묶음)
신규 부품 $A$의 임베딩이 생성된 직후, 기존 DB의 `ANALYZED` 부품 $B$ 중 아래 4가지가 **모두 일치**하는 항목만 동일 기능 중복 군집으로 판정한다:
1. **동일 주력 언어:** `A.main_language == B.main_language` (예: Python 파서와 TypeScript 파서는 절대 하나로 합치지 않음)
2. **동일 부품 유형:** `A.component_type == B.component_type` (예: `Code_Tool`과 `Planning_Spec_Workflow`는 합치지 않음)
3. **동일 세부 소분류:** `A.taxonomy_l2 == B.taxonomy_l2`
4. **초고밀도 의미 유사도:** 두 요약 임베딩의 코사인 유사도 $\text{CosineSim}(\vec{v}_A, \vec{v}_B) \ge \tau_{\text{dedup}}$ (기본값 `0.90`, `system_config`의 `dedup.cosine_threshold`로 실측 보정 가능)

### 4.2 대표 부품 선정, 2-hop 체인 방지 및 `alternatives` 노출 방식 (정보 손실 0%)
- 동일 군집 내에서 `total_score`가 가장 높은 레포지토리를 **대표 부품(`primary_repo_id = NULL`)**으로 유지하고, 점수가 낮은 나머지 레포지토리들은 `primary_repo_id = <대표 repo_id>`로 업데이트한다.
- **2-hop 체인 방지 규칙:** 신규 부품 `C`가 기존 대표 `A`(하위 `B` 보유)보다 점수가 높아 대표가 교체될 때는, 단일 트랜잭션에서 `A`뿐 아니라 기존 `primary_repo_id = A`였던 모든 하위 부품(`B` 포함)을 `primary_repo_id = C`로 일괄 갱신하여 다단계 참조 체인을 원천 차단한다.
- **Self-Healing 재평가 규칙:** 임시 채점(`is_provisional = 1`) 부품이 재채점되어 `total_score`가 변동되면 해당 군집의 대표 부품을 다시 선정한다.
- MCP `search_parts` 검색 시에는 기본적으로 대표 부품(`primary_repo_id IS NULL`)을 우선 랭킹하여 결과 다양성을 보장하고, 해당 대표 부품의 응답 JSON 내부에 `"alternatives": [{"repo_id": "owner/alt-repo", "total_score": 4.12}]` 형태로 하위 대안 부품을 함께 첨부하여 필요시 즉시 참조할 수 있게 한다.

---

## 5. 기존 `github_trend_vault` 시드 데이터 마이그레이션 규격

기존 프로젝트(`data/vault_state.db`)에 이미 수집되어 있던 레포지토리 자산은 버리지 않고 아래 절차로 `git-my-parts`에 이관한다.

1. **시드 추출:** 기존 `vault_state.db`의 `repos` 테이블에서 `status IN ('ARCHIVED', 'SAVING', 'NOTIFIED')`인 레포지토리의 `url`, `repo_full_name`, `total_stars` 목록을 추출한다.
2. **큐 적재:** `git-my-parts`의 `parts_catalog` 테이블에 `source_track = 'manual'`, `priority = 'P1'`(기존 `ARCHIVED` 항목은 `'P0'`), `status = 'PENDING'`으로 일괄 등록한다.
3. **무인 재인덱싱:** `git-my-parts`의 워커가 0토큰 전처리(Git Trees ≤250개 파일 압축)와 `Decision 1` 7대 루브릭 채점을 자동 수행하여 마크다운 보고서 없이도 모든 기존 자산을 즉시 부품 카탈로그로 변환한다.

---

## 6. 검색·중복그룹핑 모듈화 및 성능 평가(Benchmark) 규격

검색(`storage/hybrid_search.py`)과 중복 그룹핑(`storage/dedup_grouper.py`)은 교체 가능한 전략 인터페이스로 분리하여 한국어/영문 검색 품질과 지연시간을 정량 검증한다.

- **모듈 전략 인터페이스:**
  - `KeywordRetriever`: `unicode61` vs `trigram` FTS5 토크나이저 및 BM25 정규화($k$) 비교
  - `VectorRetriever`: 정규화 Float32 코사인 유사도 탐색
  - `ScoreFusionStrategy`: 선형 가중합(`linear`) vs RRF(`rrf`) 비교
  - `RubricReranker`: 5대 `sort_preference` 프로파일 적용
- **성능 평가 명령 및 기준:**
  - **`gmp eval --module search`:** 한/영 혼합 Golden Query 세트 기준 **Recall@5, MRR, nDCG@5**, 그리고 10,000건 규모 DB 기준 **P95 검색 지연(`< 10ms`) 및 피크 메모리(`< 50MB`)** 측정.
  - **`gmp eval --module dedup`:** 유사 레포 쌍 Golden Dataset 기준 코사인 임계치 스윕(`0.85`, `0.88`, `0.90`, `0.92`)별 **False Merge Rate(오묶음률)** 및 **Duplicate Recall** 측정 후 `dedup.cosine_threshold` 보정.
