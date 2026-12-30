# 04. 개인용 MCP 서버 및 스마트 코드 추출 아키텍처

## 1. 아키텍처 의사결정 기록 (ADR: 왜 별도 프로젝트와 런타임 분리인가?)

### 1.1 기존 `github_trend_vault`로부터의 완전 분리 배경
- **패러다임 전환:** 기존 프로젝트는 사람이 텔레그램/웹에서 수동으로 `[저장]`을 눌러야만 심층 분석이 돌아가고 긴 마크다운 보고서를 Git에 커밋하는 **'수동 큐레이션 위키'**였다. 반면 `git-my-parts`는 사람의 개입 없이 100% 무인 파이프라인으로 부품 카탈로그를 구축하고, 코딩 중 IDE의 AI가 MCP로 즉시 부품을 검색·조립하는 **'자율형 부품 검색 엔진'**이다.
- **저장소 순수성 유지:** 수집된 데이터(마크다운 수백 개)와 소스코드가 한 Git 저장소에 뒤섞이던 기존 구조를 탈피하여, `git-my-parts`는 순수 소프트웨어 엔진으로 관리한다.

### 1.2 런타임 분리 원칙 (Background Scorer vs Low-Latency MCP Server)
- **수집·채점 데몬 (`gmp-daemon`):** 스케줄러 기반으로 동작하며 GitHub API 호출, 전처리, Gemini 채점, 폴백 및 Self-Healing을 수행한다.
- **개인용 MCP 서버 (`gmp-mcp`):** Cursor, Claude Code, Antigravity 등 IDE가 호출하는 프로세스로, 크롤링이나 배치 작업에 의해 이벤트 루프가 절대 블로킹되지 않도록 독립 진입점으로 구동된다. `search_parts`는 읽기 전용으로 **0.5초 이내**에 응답하며, `fetch_part_code`(`use_count` 갱신) 및 `add_manual_repo`(오답노트·카탈로그·할당량 쓰기) 시에는 SQLite WAL + `PRAGMA busy_timeout = 5000` + `BEGIN IMMEDIATE` 트랜잭션을 적용해 `gmp-daemon`과의 동시 쓰기 충돌(`SQLITE_BUSY`)을 원천 차단한다.

---

## 2. 개인용 MCP 서버 (`FastMCP`) 툴 상세 규격

Python `FastMCP` SDK를 사용하여 로컬(`stdio`, MVP 기본) 및 원격(`SSE / Streamable HTTP`) 모드를 지원한다. 원격 모드로 노출할 경우 반드시 **Bearer 토큰 인증 필수(또는 로컬호스트/Tailscale·SSH 터널 바인딩 전용)**로 제한하여 무단 접근을 차단한다.

### 2.1 Tool 1: `search_parts` (카탈로그 하이브리드 부품 탐색)
코딩이나 기획·설계 중 필요한 기능, 스펙 템플릿, 워크플로우, 해결하려는 문제를 자연어로 입력하면 최적의 부품 후보와 핵심 파일 경로를 반환한다.

- **Parameters:**
  - `query` (`str`, 필수): 찾고자 하는 부품의 기능, 해결할 문제, 기획/설계 템플릿 키워드 (예: `"GPU 없이 빠른 PDF 표 마크다운 추출 파서"`, `"실무 프로젝트용 PRD 및 스펙 주도 개발(SDD) 기획 템플릿"`)
  - `component_type` (`str | None`, 선택): `'Code_Tool'` | `'MCP_Server'` | `'Prompt_Skill'` | `'Planning_Spec_Workflow'` 중 택 1 (기획/설계 템플릿이나 AI 코딩 워크플로우만 찾을 때 `'Planning_Spec_Workflow'` 지정)
  - `taxonomy_l1` (`str | None`, 선택): `Local_LLM`, `AI_Coding_Dev`, `Agent_MCP_Skill`, `UI_Game_Creative`, `Data_RAG_Utility` 중 택 1
  - `taxonomy_l2` (`str | None`, 선택): 21개 정규 소분류 코드 중 택 1 (예: `"ai_coding_dev.planning_spec_sdd"`)
  - `language` (`str | None`, 선택): 특정 프로그래밍 언어 필터 (예: `"Python"`, `"TypeScript"`, `"Markdown"`)
  - `sort_preference` (`str`, 기본값 `"balanced"`): `"balanced"` | `"lightweight"` | `"performance"` | `"cutting_edge"` | `"production"`
  - `max_dep_weight` (`int`, 기본값 `5`): 허용할 최대 의존성 무게 (1~5). 가벼운 순수 코드나 기획 템플릿만 원할 때 `2` 이하로 지정.
  - `only_mcp` (`bool`, 기본값 `False`): MCP 공식 지원 부품만 필터링 여부
  - `only_prompts` (`bool`, 기본값 `False`): 재사용 가능한 시스템 프롬프트/룰셋 포함 부품만 필터링 여부
  - `min_stars` (`int`, 기본값 `0`): 최소 GitHub 스타 수 필터
  - `include_archived` (`bool`, 기본값 `False`): GitHub 공식 아카이브(`ARCHIVED`) 부품 포함 여부
  - `include_sunset` (`bool`, 기본값 `False`): 퇴출(`SUNSET`) 부품 포함 여부
  - `limit` (`int`, 기본값 `3`, 최대 `10`): 반환할 후보 개수
- **Return Schema (JSON):**
  ```json
  {
    "matches": [
      {
        "repo_id": "owner/repo-name",
        "url": "https://github.com/owner/repo-name",
        "component_type": "Planning_Spec_Workflow",
        "taxonomy_l1": "AI_Coding_Dev",
        "taxonomy_l2": "ai_coding_dev.planning_spec_sdd",
        "taxonomy_label": "AI_Coding_Dev > 기획·설계·스펙 주도 개발 (PRD/SDD/Architecture)",
        "one_line_pitch": "AI 코딩 에이전트를 위한 PRD 생성, 아키텍처 설계(ADR) 및 단계별 TDD 태스크 분해 워크플로우 템플릿",
        "problem_solved": "개발자가 초기 기획과 설계를 구조화하지 못해 AI 코딩 품질이 흔들릴 때 표준 스펙 문서와 룰셋으로 일관된 설계를 유도.",
        "key_features": ["PRD template", "spec-driven development", "CLAUDE.md rules", "ADR workflow"],
        "main_language": "Markdown",
        "dependency_weight": 1,
        "dependency_summary": "0 packages (Pure Spec/Prompt/Workflow).",
        "scores": {
          "final_rank_score": 0.93,
          "total_rubric": 4.55,
          "quality": 4.70,
          "performance": 4.20,
          "trend": 4.40,
          "compatibility": 4.80,
          "maintenance": 4.50,
          "lightness": 5.00,
          "future_value": 4.65
        },
        "core_code_paths": [],
        "core_prompt_paths": ["prompts/architect_interview.md"],
        "core_spec_paths": ["templates/PRD_TEMPLATE.md", ".claude/CLAUDE.md"],
        "alternatives": [
          {"repo_id": "owner/alt-spec-kit", "total_score": 4.12}
        ],
        "repo_health": "ACTIVE",
        "hygiene_flags": [],
        "metadata_days_ago": 3,
        "analyzed_days_ago": 12,
        "freshness_tier": "FRESH"
      }
    ]
  }
  ```

---

### 2.2 Tool 2: `fetch_part_code` (실시간 지연 추출 및 스마트 컨텍스트 슬라이싱)
`search_parts` 결과에서 개발자(또는 IDE의 AI)가 선택한 후보의 `core_code_paths` / `core_prompt_paths` / `core_spec_paths`를 GitHub Raw API로 실시간 다운로드하여 반환한다.

- **Parameters:**
  - `repo_id` (`str`, 필수): `'owner/repo-name'`
  - `file_paths` (`list[str] | None`, 선택): 추출할 파일 경로 목록. 생략 시 DB에 저장된 `core_code_paths` + `core_prompt_paths` + `core_spec_paths` 전체를 자동 선택.
  - `mode` (`str`, 기본값 `"smart"`):
    - `"smart"`: **기획/설계 템플릿·AI 룰셋·프롬프트 파일(`.md`, `.mdc`, `.cursorrules`, `.txt`, `.yaml`)과 500줄 이하 코드 파일은 손실 없이 전문(Full Text) 반환.** 500줄 초과 대형 코드 파일만 `extractor/slicer.py`의 언어별 전략으로 슬라이싱한다:
      - **Python (`.py`):** 표준 라이브러리 `ast` 기반 정밀 슬라이싱(모듈 독스트링 + imports + 상수/프롬프트 문자열 변수 전문 + 클래스/함수 시그니처 및 핵심 메서드 본문).
      - **비-Python (`.ts`, `.js`, `.c`, `.cpp`, `.h`, `.go`, `.rs`):** 1GB RAM 경량 원칙에 따라 외부 네이티브 파서 없이 정규식·중괄호/들여쓰기 기반 경량 심볼·시그니처 슬라이서를 적용한다.
    - `"full"`: 줄 수 제한 없이 원본 전체 반환 (최대 안전 상한 100KB/파일).
    - `"outline"`: 문서의 마크다운 헤더 목차(`#`, `##`, `###`) 또는 코드의 함수/클래스 시그니처와 독스트링 구조만 빠르게 확인.
- **실패 복구, 보안, 캐싱 및 실사용(ROI) 트래킹 전략:**
  1. **보안 격리 차단 (`QUARANTINED`):** `repo_health == 'QUARANTINED'` 레포는 추출 요청을 즉시 거부하고 격리 사유(`health_reason`, 보안 감사 요약)를 반환해 악성/인젝션 부품의 IDE 유입을 원천 차단한다.
  2. **커밋 SHA 폴백 및 리다이렉트 추종 (+ Drift 자동 감지):** 이전·이름 변경 저장소 대응을 위해 Raw URL 추출 클라이언트에 `follow_redirects=True, max_redirects=5`를 적용한다. 기본 브랜치(`HEAD`)에서 파일 경로가 이동·삭제되어 `404 Not Found`가 발생할 경우, DB에 기록된 분석 시점의 `last_commit_sha` 기준으로 Raw URL(`https://raw.githubusercontent.com/{repo_id}/{last_commit_sha}/{path}`)을 재요청하여 **100% 추출 성공률**을 보장한다. 이때 SHA 폴백이 발생했다는 것 자체가 경로 리팩터링/삭제의 증거이므로, DB에 `needs_reanalysis = 1`과 `CORE_PATHS_DRIFTED` 플래그를 자동 기록하고 응답 메타(`"core_paths_drifted": true`)로 경고한다.
  3. **경로 순회(Path Traversal) 방어:** `file_paths` 입력 및 로컬 캐시 저장 시 `..`, 절대 경로, null 바이트를 거부하고 `Path.resolve()` 결과가 캐시 루트(`.cache/raw_files/`) 하위인지 검증한다.
  4. **로컬 디스크 LRU 캐시:** 한 번 가져온 파일은 로컬 `.cache/raw_files/{repo_id}/{sha}/`에 캐싱(최대 용량 200MB 상한, LRU 정리)하여 동일 부품 재조회 시 네트워크 대기 시간 **0초**로 응답한다.
  5. **실사용 카운트(`use_count`) 자동 기록:** 단순 검색 목록 노출(`search_parts`)과 구분하여, 실제로 코드나 기획 템플릿을 꺼내 간 `fetch_part_code` 호출 시점에만 `parts_catalog`의 `use_count = use_count + 1` 및 `last_used_at = CURRENT_TIMESTAMP`를 갱신한다. 이 데이터는 월간 자가 진단(Self-Audit)에서 내가 실제로 선호하는 부품의 루브릭 가중치를 역산하는 핵심 지표로 활용된다.

---

### 2.3 Tool 3: `add_manual_repo` (0토큰 `Why Missed?` 누락 원인 자동 진단 + 즉시 P0 등록 통합)
개발이나 SNS(X, 레딧, 스레드 등) 탐색 도중 발견한 유용한 GitHub 레포지토리를 에디터를 벗어나지 않고 즉시 등록하는 툴이다. 불필요하게 진단 툴과 등록 툴을 쪼개지 않고, **수동 URL을 넣는 즉시 "왜 기존 파이프라인에서 이 레포를 놓쳤는가?"를 0토큰으로 먼저 진단해 오답노트(`missed_viral_logs`)에 기록한 뒤 P0 즉시 분석까지 원스톱으로 수행**한다.

- **Parameters:**
  - `url` (`str`, 필수): GitHub 레포지토리 URL (예: `"https://github.com/owner/viral-repo"`)
  - `analyze_now` (`bool`, 기본값 `True`): `True`일 경우 P0 예약 할당량을 사용해 즉시 정적 분석 및 채점을 수행하고 진단 결과와 채점 카탈로그를 한 번에 반환.
- **원스톱 실행 흐름 및 반환 예시 (Return Schema):**
  1. **0토큰 `Why Missed?` 역추적 진단:**
     - DB에 `SKIPPED`로 존재하면 당시 `drop_stage`와 `drop_reason`(예: `is_valuable_prob(0.61) < 0.70`)을 추출.
     - DB에 아예 없으면 GitHub API 메타데이터(`stars`, `created_at`, `topics`)를 현재 Track 1/2 기준과 대조하여 `KEYWORD_BLIND_SPOT`(신규 토픽 미등록), `STAR_VELOCITY_SHORTFALL`(초기 스타 미달), `RECENT_VIRAL_TIMING`(직전 배치 이후 급상승) 중 원인을 정확히 판별하고 `missed_viral_logs`에 자동 기록.
  2. **P0 즉시 분석 및 강제 복구:** 해당 레포를 즉시 분석(또는 `SKIPPED → ANALYZED` 승격)하여 카탈로그에 등록.
  ```json
  {
    "repo_id": "owner/viral-repo",
    "status": "ANALYZED",
    "why_missed_diagnosis": {
      "miss_category": "KEYWORD_BLIND_SPOT",
      "explanation": "스타(640개)와 최근 커밋 기준은 충족했으나, 기존 수집 키워드에 없는 신규 토픽 ['context-engineering', 'a2a']만 달려 있어 Track 1 검색에서 누락되었습니다.",
      "suggested_new_keywords": ["context-engineering", "a2a"],
      "logged_to_missed_viral_logs": true
    },
    "catalog_summary": {
      "component_type": "Planning_Spec_Workflow",
      "taxonomy_l1": "AI_Coding_Dev",
      "taxonomy_l2": "ai_coding_dev.planning_spec_sdd",
      "total_score": 4.48,
      "core_spec_paths": ["specs/CONTEXT_BLUEPRINT.md", ".claude/CLAUDE.md"]
    }
  }
  ```

### 2.4 Tool 4: `record_part_review` (실사용 리뷰 및 만족도 기록)
IDE에서 부품을 실제 프로젝트에 적용해 본 뒤, 만족도·채택 상태·트러블슈팅 메모·AI 피드백 태그를 즉시 기록한다. 기록된 최신 리뷰는 이후 `search_parts` 및 `fetch_part_code`의 `my_review` 필드로 자동 반환되어 AI가 과거 함정 메모를 사전 참고할 수 있게 한다.

- **Parameters:** `repo_id` (`str`), `satisfaction` (`1~5`), `adoption_status` (`'TRIED' | 'ADOPTED' | 'DROPPED'`), `project_name` (`str`, 선택), `review_note` (`str`, 선택), `feedback_tags` (`list[str] | None`, 선택)
- **즉시 격리 규칙:** `adoption_status == 'DROPPED'`이면서 `feedback_tags`에 `'security_risk'`가 포함되면 즉시 `repo_health = 'QUARANTINED'`, `'broken'`이 포함되면 즉시 `repo_health = 'SUNSET'`(`health_reason = 'user_dropped'`)으로 전환하여 단순 감점에 그치지 않고 검색 풀에서 격리한다.

---

## 3. 추출·슬라이싱 모듈화 및 성능 평가(Benchmark) 규격

네트워크 추출·캐싱(`extractor/code_fetcher.py`)과 순수 코드/문서 슬라이싱(`extractor/slicer.py`)을 분리하여 언어별 슬라이싱 품질을 독립 검증한다.

- **성능 평가 명령 및 기준 (`gmp eval --module slicer`):**
  - **평가 데이터셋:** Python, TypeScript, C/C++, Markdown(>500줄 대형 파일 포함) 샘플 세트.
  - **핵심 평가 지표:**
    1. 500줄 초과 코드 파일의 토큰 압축률 (목표: `>= 50%`)
    2. 핵심 클래스/함수 시그니처 및 프롬프트 상수 문자열 보존율 (목표: `100%`)
    3. 문서/룰셋(`.md`, `.cursorrules`, `.yaml`) 무손실 전문 보존 확인
    4. 파일당 슬라이싱 CPU 지연시간(`ms/file`) 및 로컬 LRU 캐시 히트 응답시간

---

## 4. Oracle VPS 원격 MCP, 경량 Web 관리 콘솔 및 배포 아키텍처 (Phase 4)

Oracle Cloud Always Free VPS(Ubuntu, 1GB RAM) 단일 서버 위에서 **자동 수집·채점(Timer) + 원격 MCP 서빙 + 경량 Web 관리 콘솔**을 동시에 운영한다.

### 4.1 원격 MCP 서버 (`Streamable HTTP / SSE`)
- 로컬 개발 머신의 IDE(`Cursor`, `Claude Code`, `Antigravity`)에서 Oracle VPS의 `gmp-mcp`에 원격 접속할 수 있도록 `Streamable HTTP` 트랜스포트를 지원한다.
- **보안:** `GMP_MCP_BEARER_TOKEN` 환경변수를 통한 **Bearer 토큰 인증 필수**(또는 `127.0.0.1`/Tailscale VPN + `tailscale serve` 자동 HTTPS 프록시 바인딩 전용). `gmp serve`는 루프백(`127.0.0.1`, `::1`, `localhost`) 이외의 호스트에 바인딩할 때 인증 토큰이 비어 있으면 기동을 거부(Fail-Closed)한다(`--allow-insecure-no-auth` 명시 시에만 예외). OAuth 미사용 서버이므로 `/.well-known/*` 탐색 경로는 리다이렉트 없이 즉시 `404`를 반환한다.

### 4.2 경량 Web 관리 콘솔 (`FastAPI + Jinja2/HTMX`, `src/git_my_parts/web/`)
- **저자원 원칙:** 무거운 SPA 빌드/Node 서버 없이 `FastAPI + Jinja2 + HTMX` 서버 사이드 렌더링으로 추가 메모리 30~50MB 이내에서 동작한다.
- **인증 보호:** 관리자 비밀번호/토큰 기반 세션 쿠키(또는 Basic/Bearer 인증)로 외부 무단 수정 차단. HTTPS 및 신뢰된 로컬 프록시(`X-Forwarded-Proto: https`, `forwarded_allow_ips="127.0.0.1,::1"`) 환경에서는 `gmp_session` 쿠키에 `Secure`, `HttpOnly`, `SameSite=lax`, `Max-Age=2592000`(30일)을 자동 부여하며, 멱등 `POST /logout`으로 세션을 해제한다. 모든 응답에 `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` 보안 헤더를 포함한다.
- **핵심 관리 기능:**
  1. **카탈로그 열람·필터·페이지네이션·반응형 UI:** 상단 영문 메뉴(`Parts`, `Trends`, `Audit`, `System`, `Settings`) 및 6개 클릭형 컴팩트 KPI 카드(`ALL`, `ANALYZED`, `REVIEW`, `PENDING`, `SKIPPED`, `EXCLUDED` — `--review` 강조 및 재클릭 토글 해제/`Reset` 지원), `status`/`needs_review`/`source`/`component_type`/`org_tier`/`org_brand`/`min_stars`/`favorite`(즐겨찾기만 보기 — 체크박스 변경 시 즉시 자동 제출)별 조회, 목록·상세의 ☆/★ 즐겨찾기 토글(`POST /parts/{repo_id}/favorite`, `value=1|0`, `next_url`은 내부 상대 경로만 허용), 조건부 1줄 공식 빅테크 브랜드 칩 바(데스크톱 `flex-wrap`, 모바일 숨김 스크롤바 + 활성 칩 중앙 자동 복원) 및 소셜 출처 배지(`HN`, `r/...`, `Lobsters`) 지원, **방식 A 요약 셀 미리보기(한 줄 정의 + 주요 특징 상위 2개 + 빠른 활용법 인라인 커맨드/복사, 데스크톱 `Summary` 컬럼 최우선 폭 44% 배분)**. 기본 정렬은 **추가일 최신순(`added`)**이며 `page`/`per_page`(25/50/100) 페이지네이션, 모바일(`<= 768px`) 필터 2열 그리드·카드형 스택, `.table-wrap` 및 `16px` 입력창을 적용한다.
  2. **트렌딩 피드 (`/trends`, `POST /trends/refresh`):** SNS 스타일의 일간·주간·월간 카드 피드로 `GitHub Trending` 뷰(`view=github`, `period=daily|weekly|monthly`, 캐시 TTL 6시간 초과/비어 있을 때 온디맨드 갱신 및 실패 시 기존 캐시 보존 폴백)와 `내 수집 다이제스트` 뷰(`view=catalog`, 최근 1·7·30일 신규 분석 레포)를 제공한다. `내 관심 주제만(interest=1)` 필터(활성 `dynamic_keywords` + `DEFAULT_COMMUNITY_INTEREST_KEYWORDS` 기준 매칭, `blocked_keywords` 제외)와 카드별 `관심 주제` 배지를 제공해 자동 수집과 동일한 단일 기준을 공유한다. 각 카드에 순위·기간별 스타 증가량(`+Δ★`)·공식/팀 배지를 표시하며, 내 DB 매칭 시 종합 점수·한국어 한 줄 요약(`one_line_pitch`)·핵심 기능 2개와 상세 링크를, 미수집 시 원클릭 카탈로그 추가·분석 폼(`POST /manual` + 안전한 내부 `next_url` 복귀)을 제공한다. 상단 `[마크다운 복사]` 버튼으로 SNS/노션 공유용 0토큰 요약본을 복사하고 `pageshow` bfcache 버튼 복원을 적용한다.
  3. **부품 수정·보완·정리:** **상세 페이지 최상단 읽기 전용 방식 A 5섹션 실무 브리핑 카드(`[핵심 동작]`, `[주요 특징]`, `[언제 쓰나]`, `[빠른 활용법]` 인라인 코드 복사 버튼, `[전제조건]` 및 키워드 칩; 구 포맷 안전 폴백 포함)**, **기본 접힘 상태의 편집 아코디언(`<details class="edit-accordion">`) 내부** `component_type`, `taxonomy_l2`(`taxonomy_l1` 자동 재파생), `one_line_pitch`, `problem_solved`(확장 편집 영역 `rows=10`), `key_features`, `core_*_paths` 직접 편집, `AI 요약 재생성`(`POST /parts/{repo_id}/resummarize` 및 `GET` 안전 리다이렉트, `in_progress`·`rate_limited`·`timeout`·`repo_unavailable`·`resummarized` 배너, 삭제·비공개·리다이렉트 루프 실패 시 기존 요약 보존 및 `pageshow` bfcache 버튼 복구), `SKIPPED ↔ ANALYZED` 상태 전환(`/rescue` 내부 요약 재생성에도 동일 동시성·타임아웃·예외 방어 적용), 중복 군집 대표(`primary_repo_id`) 재지정(편집 시 `parts_fts` 트랜잭션 재동기화 보장), **상세 페이지 `Analyzed By` 정식 채점/임시 폴백 배지·스킬 호환/보안 정적 진단 카드(`skill_audit`: 0~100점·호환 하네스·보안 경고) 및 분석 진행 중(`in_progress`)·한도 초과(`rate_limited`)·외부 오류(`error`) 안전 배너**, **실사용 리뷰 및 품질 피드백 태그(`summary_unclear`, `missing_keywords`, `wrong_category`, `overrated`, `collection_noise`) 기록·열람**.
  4. **수동 URL 즉시 분석 & 오답노트:** 웹 폼으로 GitHub URL 제출(`Why Missed?` + P0 분석, `missed_viral_logs`는 동일 `repo_id` 중복 없이 최신 상태로 멱등 갱신) 및 누적 이력 확인. URL 형식이 아닌 일반 키워드 입력 시 대시보드 검색(`/?q=...`)으로 자동 유도한다.
  5. **4탭 구조화 설정 콘솔 (`/settings?tab=sources|keywords|scoring|missed`):** `Sources`(Awesome 씨앗 + Reddit 서브레딧 전용 태그 칩 추가/삭제 및 모바일 확대 `×` 터치 영역), `Keywords`(`dynamic_keywords` + `blocked_keywords`), `Scoring & Gates`(`SYSTEM_CONFIG_SPECS` 수치/선택형 설정만 통일 폭 유지), `Missed Logs`(`OPEN`/`RESOLVED`/`ALL` 상태 분리 및 원클릭 해결/복원) 4탭으로 분리 운영하며 모바일에서는 1줄 가로 터치 스와이프 탭으로 전환된다.
  6. **위생 정리(Hygiene Triage) 콘솔 (`/hygiene`) & 보호 레포 대체품 추천:** `QUARANTINED`, `ZOMBIE_HYPE`, `STALE`, `PROBATION`, `ARCHIVED`, `SUNSET`, `NEEDS_REANALYSIS` 버킷별 필터와 체크박스 일괄 처리(`SUNSET` / `KEEP` / 격리 해제)를 제공한다. `/hygiene`과 상세 페이지는 Health·사유·플래그 코드를 한국어 배지와 툴팁(`title`, 원시 코드 포함)으로 표시하고(미등록 코드는 원문), `전체 대상` 수와 목록은 `SUNSET`을 제외한 고유 레포 기준으로 일치시킨다. 목록은 `Repository`·`Stars`·`Meta Refreshed`·`AI Analyzed` 헤더 클릭으로 정렬한다(`?sort=name|name_desc|stars|stars_asc|refreshed|refreshed_desc|analyzed|analyzed_desc`; 첫 클릭은 이름 A→Z, Stars 많은 순, 날짜 오래된 순이며 미기록이 맨 위). 정렬은 150건 상한을 자르기 전에 SQL에서 적용하고, 미지정·미등록 값은 기본 위험도순이며, 일괄 처리 후에는 유지하고 버킷 카드를 누르면 기본순으로 돌아간다. `Health`·`Flags / Reason`은 정렬하지 않는다. 상세 페이지에는 신선도(`FRESH`/`AGING`/`STALE`)·보안 배지와 명시적 **"지금 최신화(Refresh Now)"** 버튼을 추가하며, 보호 레포(`is_favorite=1` / `ADOPTED` / `use_count > 0`)가 `404`/`ARCHIVED`/`QUARANTINED`로 전이된 경우 동일 `taxonomy_l2` 내 `ACTIVE` 상위 대체품을 자동 추천한다.

### 4.3 Oracle VPS 무인 운영 (`deploy/`)
- `gmp-crawl.timer` (매일/매주): `gmp crawl --track all --limit 20 || true; gmp hygiene --limit 25 || true; gmp heal --pending-limit 40 --reanalyze-limit 5; rc=$?; gmp backup --keep-days 7 || true; exit $rc` 구조로 크롤링·위생 동기화 일시 실패 시에도 일일 힐링·점진 재분석과 무중단 SQLite WAL 스냅샷 백업(`data/backups/`, 7일 롤링)이 독립 실행되며, `.env`에 공개 저장소 읽기 전용 `GITHUB_TOKEN`(Fine-grained PAT)을 설정해 `core 5,000/hr`, `search 30/min` 한도를 확보한다.
- `gmp-server.service` (`--host 127.0.0.1 --port 8765`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, `MemoryMax=550M`): 외부 포트를 닫고 로컬 루프백에만 바인딩한 뒤 `tailscale serve --bg 8765`로 자동 HTTPS 서빙. SQLite WAL + `busy_timeout = 5000`으로 타이머 배치와 충돌 없이 상시 서빙.

### 4.4 크롬 확장 원클릭 수집 연동 (Chrome Extension, Manifest V3)
GitHub 저장소 페이지에서 매번 URL을 복사·붙여넣기하지 않고, 브라우저 툴바 아이콘 클릭(또는 단축키) 한 번으로 수동 수집 및 즉시 분석을 트리거하는 경량 연동 구조다.
- **서버 측 JSON 엔드포인트 (`POST /api/manual`):**
  - 기존 웹 폼 엔드포인트(`POST /manual`)가 `303 RedirectResponse`를 반환하는 것과 달리, 확장 프로그램이 결과를 직접 파싱해 UI에 표시할 수 있도록 JSON 응답을 반환한다.
  - 기존 `auth_middleware`의 `Authorization: Bearer <GMP_MCP_BEARER_TOKEN>` 검증을 그대로 재사용한다.
  - 요청 바디(`{"url": "https://github.com/owner/repo", "analyze_now": true}`)를 받아 `service.add_manual_repo(url=..., analyze_now=...)`를 호출하며, 이미 `ANALYZED` 상태인 저장소는 LLM을 재호출하지 않고 `already_existed: true`, `previous_status: "ANALYZED"`를 반환(멱등성/No-Op)한다.
  - 잘못된 URL(`400`/`422`), 인증 실패(`401`), 외부 API 한도 초과·타임아웃(`429`/`504`) 시 구조화된 JSON 오류 메시지를 반환한다.
- **크롬 확장 측 최소 구성 (`extension/`, Manifest V3):**
  - `manifest.json`: `activeTab`, `storage` 권한 및 `host_permissions`에 대상 서버 주소(`http://localhost:8000/*` 또는 VPS URL)를 선언해 CORS 제약 없이 `fetch()` 호출을 수행한다.
  - `popup.html` / `popup.js`: 현재 탭 URL이 `https://github.com/<owner>/<repo>`(하위 경로 포함)인지 판별하고, `즉시 분석` 옵션과 함께 `POST /api/manual`을 호출해 결과(`신규 수집`, `이미 분석됨`, `재분석`, `오류`)를 팝업 및 아이콘 배지로 즉시 표시한다.
  - `options.html` / `options.js`: 서버 URL과 Bearer 토큰을 `chrome.storage.local`에 저장·관리한다.

---

## 5. 권장 프로젝트 디렉터리 구조 (`git-my-parts`)

```plaintext
git-my-parts/
├── pyproject.toml                  # uv 패키지 및 의존성 정의
├── .env.example                    # GITHUB_TOKEN, GEMINI_API_KEY 등 환경변수 템플릿
├── docs/                           # Living SDD 상세 사양서
│   ├── 00_MASTER_PLAN.md           # 전체 마스터 기획서
│   ├── 01_COLLECTOR_AND_PREPROCESSOR_SPEC.md # 3-Track 수집 & 0토큰 Git Trees 전처리 사양
│   ├── 02_AI_SCORING_AND_FALLBACK_DESIGN.md  # Decision 1 7대 루브릭 & 4단계 무료 폴백 사양
│   ├── 03_STORAGE_AND_HYBRID_SEARCH_SPEC.md  # SQLite + FTS5 + Vector + 동적 루브릭 리랭킹 사양
│   └── 04_MCP_SERVER_AND_EXTRACTOR_ARCH.md   # FastMCP 3대 툴, 스마트 지연 추출 & Web/VPS 아키텍처
├── deploy/                         # Oracle VPS systemd 서비스/타이머 및 배포 스크립트 (Phase 4)
├── src/
│   └── git_my_parts/
│       ├── __init__.py
│       ├── config.py               # Pydantic Settings 환경 설정
│       ├── models.py               # 불변 도메인 모델 (Pydantic / Frozen Dataclass)
│       ├── pipeline.py             # 단일 레포 E2E 분석 오케스트레이터
│       ├── storage/                # SQLite 카탈로그, FTS5, 벡터 검색, 중복 그룹핑 및 할당량 관리
│       │   ├── db.py
│       │   ├── schema.sql
│       │   ├── hybrid_search.py    # KeywordRetriever / VectorRetriever / ScoreFusionStrategy / RubricReranker
│       │   └── dedup_grouper.py    # 4조건 중복 그룹핑 및 2-hop 체인 방지
│       ├── collector/              # Track 1(Trend), Track 2(Evergreen/Awesome), Track 3(Manual/Seed)
│       │   ├── trending.py
│       │   ├── evergreen.py
│       │   ├── migration.py
│       │   ├── preprocessor.py     # 0토큰 전처리 및 Stage 2a 원시 정적 팩트 추출
│       │   └── diagnostics.py      # 0토큰 Why Missed? 누락 원인 역추적 진단기
│       ├── scorer/                 # AI 판단·채점 및 무료 할당량 폴백 엔진
│       │   ├── fact_scorer.py      # Stage 3b 유형별 3.5개 팩트 루브릭 수식 계산
│       │   ├── decision_scorer.py  # Stage 3a Gemini Decision 1 정성 평가 & 핵심 파일 선택
│       │   ├── rubric_blender.py   # AI 정성(3.5) + Python 팩트(3.5) 7대 루브릭 결합
│       │   ├── summarizer.py       # 통과본 한/영 3줄 요약 및 임베딩 생성
│       │   ├── fallback_chain.py   # Tier 1~4 폴백 라우터
│       │   ├── self_healing.py     # P0->P1->P2 큐 처리 및 provisional 재채점 워커
│       │   └── self_audit.py       # 월간 4대 지표 SQL 집계 및 보강 리포트 (Phase 4)
│       ├── extractor/              # GitHub Raw 지연 추출, SHA 폴백, 다중 언어 슬라이싱, LRU 캐시
│       │   ├── code_fetcher.py
│       │   └── slicer.py
│       ├── mcp_server/             # FastMCP 기반 IDE 연동 서버 (gmp-mcp)
│       │   └── server.py
│       ├── web/                    # 경량 FastAPI + Jinja2/HTMX 웹 관리 콘솔 (Phase 4)
│       │   └── app.py
│       └── cli.py                  # CLI 진입점 (gmp crawl, migrate-vault, heal, analyze, eval)
├── eval/                           # 모듈별 독립 성능 평가(Benchmark) 하네스 및 Golden Dataset
│   ├── runner.py
│   └── datasets/
└── tests/                          # TDD 단위 및 통합 테스트 스위트
```
