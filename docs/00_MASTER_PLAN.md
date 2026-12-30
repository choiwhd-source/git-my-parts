# 프로젝트 마스터 기획서: git-my-parts (GitMyParts)
> **GitHub 오픈소스 자동 수집·정밀 채점 및 IDE 즉시 조립을 위한 나만의 코드·프롬프트 부품 아카이브 & MCP 시스템**

---

## 1. 프로젝트 개요

### 1.1 추진 배경 및 문제 정의 (As-Is vs To-Be)
기존의 GitHub 트렌드 수집 및 LLM 요약 보고서 방식(`github_trend_vault`)은 정보 습득과 열람에는 유리하나, 실제 개발 프로젝트에 필요한 코드나 프롬프트를 즉시 찾아 이식하는 단계에서 구조적 한계가 존재했다. 이에 따라 기존 프로젝트와 완전히 분리된 **순수 부품 카탈로그 및 IDE 전용 MCP 엔진**으로 `git-my-parts`를 구축한다.

| 구분 | 기존 방식 (`github_trend_vault`) | 신규 설계 (`git-my-parts`) |
| :--- | :--- | :--- |
| **패러다임** | 사람이 읽는 뉴스레터 & 마크다운 위키 | **IDE 코딩 AI가 실시간 쿼리하는 자율형 부품 검색 엔진(MCP)** |
| **수집 범위** | 일간/주간 급상승 트렌드 위주 (기존 명작 누락) | **3트랙 수집** (트렌드 + 검증된 명작 Evergreen + 수동 P0 URL 인입) |
| **워크플로우** | 텔레그램/웹 수동 승인 대기 후 분석 (병목 발생) | **100% 무인 자동화 파이프라인** (전처리 → 채점 → 핵심 경로 인덱싱) |
| **저장 단위** | 레포지토리 단위 비정형 마크다운 보고서 & Git Push | **고정 2단계 분류 + 7대 루브릭 정밀 점수 + 핵심 파일 경로 카탈로그** |
| **토큰/비용** | 코드/문서 전체 요약 시 높은 API 비용 및 할당량 소진 | **0토큰 정적 분석 + Decision 1(출력 토큰 0) + 4단계 무료 폴백** |
| **검색 및 적용** | 보고서 직접 검색 및 수동 코드 포팅의 어려움 | **개인용 MCP 서버(`git-my-parts-mcp`)**를 통한 하이브리드 검색 및 실시간 코드 추출·이식 |

### 1.2 핵심 목표
1. **수집-저장-적용 단위의 일치:** 레포지토리를 통째로 관리하지 않고, 즉시 재사용 가능한 **'기획/설계/스펙 템플릿'**, **'프롬프트/룰셋'**, 그리고 **'독립 툴/코드'** 부품(Parts) 단위로 인덱싱한다.
2. **초저비용·무중단 파이프라인:** 정적 분석과 `Gemini Decision 1`(로그 확률 기반 가중 채점)을 결합해 토큰 소모를 극소화하고, 할당량 소진 시에도 멈추지 않는 자가 복구(Self-Healing) 아키텍처를 구축한다.
3. **IDE 네이티브 워크플로우:** 코딩이나 설계 중 에디터(Cursor, Claude Code, Antigravity 등)에서 자연어 및 부품 유형(`component_type`)으로 아카이브를 검색하고, 필요한 파일 코드나 스펙 템플릿만 지연 추출(Lazy Extraction)하여 내 프로젝트에 즉시 조립한다.

---

## 2. 전체 시스템 아키텍처

```text
[1. 3-Track 수집기] (GitHub API / CLI / Telegram Bot)
  ├─ Track 1 (P1): 일간/주간 트렌드 (키워드: ai, llm, skill, agent, mcp, spec-driven, prd, architecture, workflow, planning, claude-code, cursorrules 등)
  ├─ Track 2 (P2): 검증된 명작(Evergreen) 정기 검색 & Awesome 리스트 파싱
  └─ Track 3 (P0): 수동 URL 입력 & 기존 Vault 시드 데이터 인입 (최우선 큐 적재)
          │
          ▼
[2a. 0토큰 전처리 & 원시 정적 팩트 추출] (Pure Python: collector/preprocessor.py)
  ├─ 중복/빈 레포/순수 외부 북마크(Awesome) 1차 컷 (내부 파일 목차 링크와 외부 타 레포 링크 구분, is_template 보호)
  ├─ Git Trees API로 Clone 없이 전체 파일 구조 획득 & 노이즈 제거 (후보 ≤ 250개 압축, truncated 폴백, ≤ 3개 소형 레포 경로 자동 확정)
  ├─ 의존성 매니페스트 파싱 & 불리언 플래그(has_mcp, has_prompts) Python 정규식 선(先)확정 (Short-circuit)
  ├─ 원시 정적 팩트(StaticMetrics) 추출 (유형별 팩트 점수 계산은 3a에서 component_type 확정 직후 수행)
  └─ README 60~80% 다이어트 (다국어 중복·배지·HTML·기여자 제거, ≤ 2,500토큰, <untrusted_readme> 샌드박싱)
          │
          ▼
[3. 지능형 판단·정성 채점 & 팩트 결합 엔진] (우선순위 큐 + 무료 할당량 폴백 + Self-Healing)
  ├─ Tier 1 (메인, 3a): Gemini Decision 1 (1회 호출, 문맥 이해와 정성 평가에만 집중)
  │    • [Yes/No] 저장 가치(과장 광고 vs 진짜 실무 도구/기획 템플릿 판별) + Python 미확정 플래그 보완
  │    • [Choice] 부품 유형 (Code_Tool | MCP_Server | Prompt_Skill | Planning_Spec_Workflow)
  │    • [Choice] 고정 21개 정규 소분류(taxonomy_l2) 단일 선택 → Python 매핑으로 taxonomy_l1 결정론적 파생
  │    • [Score]  3.5개 정성 루브릭(성능 우위·호환성·미래가치·아키텍처/문서 퀄리티 50%) 1~5 logprobs 가중 채점
  │    • [Choice] (파일 4개 이상 레포만) 후보 경로 중 핵심 코드(Top-3), 프롬프트(Top-2), 기획/설계/워크플로우(Top-2) 경로 추출
  ├─ Stage 3b (Python 결합): 확정된 component_type별 3.5개 팩트 지표 산출(fact_scorer) + AI 점수 결합(rubric_blender)
  ├─ Tier 2 (폴백): Gemini Flash-Lite Structured Output (is_provisional=True 기록)
  ├─ Tier 3 (폴백): Gemini Flash / 가용 무료 모델 (is_provisional=True 기록)
  └─ Tier 4 (이월): PENDING 상태 보존 후 익일 할당량 리셋 시각(KST 09:00) 자동 재개
          │ ((is_valuable >= 동적 임계치 AND 종합 점수 >= 3.2) OR P0 수동 인입 레포만 진행)
          ▼
[4. 고품질 검색 요약 & 임베딩 + 4조건 중복 그룹핑] (Gemini Flash-Lite + Python Vector Grouping)
  ├─ 통과 레포 및 P0 수동 레포에 대해 한/영 키워드 통합 3줄 요약 JSON 생성 (429 비상시에만 Python 첫 문단 추출 폴백)
  └─ [동일 언어 + 동일 부품유형 + 동일 소분류 + 코사인 유사도 ≥ 임계치] 4조건 일치 시 최고점 대표 부품 중심으로 alternatives 그룹핑 (2-hop 체인 방지)
          │
          ▼
[5. 경량 하이브리드 저장소] (SQLite WAL + busy_timeout + FTS5 + Vector Index)
  └─ 카탈로그 메타데이터 + 7대 루브릭 점수 + 핵심 파일 경로 + 전문 검색(BM25) + 벡터 임베딩 + system_config 통합 저장
          │
          ▼
[6. 개인용 MCP 서버 (git-my-parts-mcp)] (FastMCP) ◀───▶ [개발 IDE: Cursor / Claude Code / Antigravity]
  ├─ Tool 1: search_parts()      → 카테고리/의존성 필터 + 의미/키워드 하이브리드 결합(선형 가중합 기본 / RRF 벤치마크 선택) + 루브릭 동적 가중치 탐색
  ├─ Tool 2: fetch_part_code()   → 선택된 부품의 핵심 파일만 실시간 Raw 추출 & 다중 언어 스마트 슬라이싱 (use_count + 1 기록)
  └─ Tool 3: add_manual_repo()   → 수동 URL 인입 시 [0토큰 'Why Missed?' 누락 원인 자동 진단 + 오답노트 기록 + P0 즉시 분석] 원스톱 처리
          │
          ▼
[7. 자가 진화 피드백 루프 (Self-Evolving Audit Engine)] (월 1회 정기 배치 또는 수동 트리거)
  └─ 오답노트(missed_viral_logs) + 탈락 이력(drop_stage) + 실사용(use_count) SQL 집계 → 신규 유행 키워드/임계치/공백 영역 보강 제안 & 원클릭 동적 반영
```

---

## 2.5 역할 분담 원칙: Python 팩트 계산(0토큰) vs Gemini AI 문맥 평가

숫자·구조·키워드 패턴으로 알 수 있는 영역은 **100% Python으로 계산하여 LLM 환각(Hallucination)을 원천 차단**하고, Gemini AI는 오직 **'문맥 이해, 가치 판별, 정성 평가, 한/영 검색 요약'**에만 집중 투자하여 정확도와 비용 효율을 동시에 극대화한다.

| 작업 단계 | Python 스크립트 (토큰 0원 · 팩트 기반 100% 객관성) | Gemini AI (최소 토큰 집중 투자 · 고차원 문맥 추론) |
| :--- | :--- | :--- |
| **1차 필터링** | 스타/커밋/아카이브/빈 레포 컷 + **외부 타 레포 링크 밀도 기반 순수 북마크(Awesome) 컷** (내부 파일 목차 링크는 보존) | - |
| **입력 정제** | README **다국어(중국어/일본어 등) 중복 블록·배지·HTML·기여자 제거(60~80% 압축)**, 파일트리 ≤250개 압축 | - |
| **플래그 탐지** | `has_mcp`, `has_prompts` 정규식/매니페스트 **선(先)확정 (Short-circuit)** | `is_valuable` (과장 광고 vs 진짜 실무 도구/기획 템플릿 판별) + Python 미확정 플래그 문맥 보완 |
| **카테고리 분류** | `taxonomy_l2` → `taxonomy_l1` 결정론적 매핑 파생 | **Decision 1:** 문맥 기반 21개 정규 `taxonomy_l2` 단일 선택 & `component_type` 4종 선택 |
| **7대 점수 채점** | **Stage 2a** 원시 팩트 추출 → **Stage 3b** `component_type` 확정 후 3.5개 팩트 지표 계산 *(코드 vs 기획/프롬프트 수식 분리)* | **Stage 3a:** 3.5개 정성 지표(성능/벤치마크 우위, 호환성, 미래가치/확장성, 아키텍처·문서 완성도 50%) |
| **핵심 파일 선택** | 후보 파일 **3개 이하 소형 알짜 레포는 경로 자동 확정** | **Decision 1:** 후보 파일 4개 이상 레포에서 코드(Top-3)/프롬프트(Top-2)/기획·스펙(Top-2) 지목 |
| **검색용 요약** | `429` 할당량 비상 고갈 시에만 `description + topics + README 첫 문단` 추출 폴백; 섹션 우선 README 정제(`diet_readme`) | **Flash-Lite:** 통과 레포 및 P0 수동 레포 전체에 대해 **방식 A 5섹션 실무 브리핑(`[핵심 동작]`, `[주요 특징]`, `[언제 쓰나]`, `[빠른 활용법]`, `[전제조건]`) + 한/영 검색 키워드 생성** |
| **중복 부품 정리** | **`동일 언어 + 동일 부품유형 + 동일 소분류 + 코사인 유사도 ≥ 임계치`** 4조건 충족 시 최고점 대표 부품 중심 `alternatives` 그룹핑 | - |
| **누락 진단 & 자가 진화** | 수동 URL 인입 시 **0토큰 `Why Missed?` 역추적 시뮬레이션** & 월간 4대 지표(신규 토픽·과잉 차단·분류 공백·실사용 ROI) SQL 집계 | **Gemini Flash (월 1회 ~1k 토큰):** 집계된 통계 JSON 기반 월간 시스템 보강 제안 리포트 생성 |

---

## 2.6 모듈화 및 모듈별 성능 평가(Eval Harness) 전략

핵심 알고리즘 품질과 지연시간을 코드 수정 전후로 정량 비교할 수 있도록, 프로덕션 런타임(`1GB RAM VPS`)과 분리된 독립 평가 하네스(`eval/` + `gmp eval`)를 운영한다.

| 평가 모듈 (`--module`) | 핵심 검증 대상 | 주요 측정 지표 |
| :--- | :--- | :--- |
| **`preprocessor`** | README 다이어트, Awesome 필터, 트리 압축 | 토큰 압축률(`≥60%`), 키워드 보존율(`≥95%`), 오탐률(`0%`), `ms/repo` |
| **`scorer`** | `fact_scorer` + `decision_scorer` + `rubric_blender` + 폴백 | 코드 vs 비코드 편향, Tier 간 Spearman $\rho$ (`≥0.85`), `is_valuable` Precision/Recall |
| **`search` / `dedup`** | `unicode61` vs `trigram`, 선형합 vs RRF, 중복 임계치 스윕 | 한/영 Golden Query Recall@5·MRR·nDCG@5, P95 지연(`<10ms`), 오묶음률 |
| **`slicer`** | 다중 언어(>500줄) 스마트 슬라이싱 & 캐시 | 토큰 압축률(`≥50%`), 핵심 심볼·프롬프트 보존율(`100%`), `ms/file` |

---

## 3. 문서 구성 및 상세 명세서 체계 (`docs/`)

본 프로젝트의 상세 설계는 역할과 파이프라인 단계에 따라 아래 4개의 문서로 분할 관리된다.

1. **[01_COLLECTOR_AND_PREPROCESSOR_SPEC.md](01_COLLECTOR_AND_PREPROCESSOR_SPEC.md)**
   - 언어 제한 없는 3-Track 수집 기준(Quality Gate), Git Trees API 기반 ≤250개 경로 압축 알고리즘, 의존성 무게 정적 계산, README 다이어트 규칙.
2. **[02_AI_SCORING_AND_FALLBACK_DESIGN.md](02_AI_SCORING_AND_FALLBACK_DESIGN.md)**
   - 고정 2단계 분류 체계(5대 L1), `Gemini Decision 1` 병렬 질문 및 7대 평가 루브릭, 선별적 3줄 요약, 100% 무료 Google AI Studio 전용 4단계 폴백 및 자가 복구(Self-Healing) 설계.
3. **[03_STORAGE_AND_HYBRID_SEARCH_SPEC.md](03_STORAGE_AND_HYBRID_SEARCH_SPEC.md)**
   - 부품(Parts) 중심 SQLite DDL 스키마, 저자원(1GB RAM 서버 호환) 하이브리드 검색(`FTS5` 키워드 + 벡터 유사도 + 7대 루브릭 목적별 동적 리랭킹) 수식, 기존 `github_trend_vault` 시드 마이그레이션 규격.
4. **[04_MCP_SERVER_AND_EXTRACTOR_ARCH.md](04_MCP_SERVER_AND_EXTRACTOR_ARCH.md)**
   - 수집/채점 데몬과 MCP 서버의 런타임 분리 구조, `FastMCP` 기반 3대 툴 인터페이스, 대용량 코드 컨텍스트 폭발을 방지하는 스마트 코드 슬라이싱(AST/심볼 추출) 및 로컬 캐싱, Oracle VPS 원격 MCP·경량 Web 관리 콘솔 아키텍처.

---

## 4. 추천 기술 스택 (경량·고성능 중심)

*   **언어 및 패키지 관리:** Python 3.11+, `uv`
*   **HTTP & 비동기 파이프라인:** `httpx` (Async HTTP), `APScheduler` (또는 시스템 Cron)
*   **AI / LLM 엔진:**
    *   판단/채점/파일선택: `Gemini Decision 1` (메인 logprobs 루브릭 채점), `Gemini Flash-Lite` / `Gemini Flash` (무료 폴백 체인)
    *   텍스트 요약 및 임베딩: `Gemini Flash-Lite`, `gemini-embedding-001`
*   **데이터베이스 & 검색 엔진:**
    *   **SQLite3 (WAL 모드) + SQLite `FTS5` (BM25 키워드 검색) + `sqlite-vec` (또는 경량 NumPy/FAISS 코사인 유사도)**
    *   외부 무거운 DB 데몬 없이 단일 파일/저메모리(100MB 이하)로 메타데이터 필터링, 키워드 검색, 벡터 의미 검색을 통합 수행.
*   **IDE 연동:** **FastMCP (Python MCP SDK)** → Cursor / Claude Code / Antigravity 연결 (`stdio` 로컬 + `Streamable HTTP` 원격)
*   **Web 관리 콘솔 & 알림 인터페이스:** `FastAPI + Jinja2/HTMX` 경량 웹 관리 콘솔 (1GB RAM VPS 호환, 추가 메모리 ~30~50MB) 및 선택적 Telegram Bot API (`python-telegram-bot`)

---

## 5. 단계별 개발 로드맵 (MVP 4주 + Phase 4~5 확장)

### Phase 1 (1~2주차, MVP): 0토큰 전처리 및 Stage 2a/3a/3b 채점 파이프라인 구축
*   프로젝트 초기 세팅(`pyproject.toml`, SQLite 스키마 초기화) 및 GitHub API 연동 (`Git Trees API` ≤250개 압축기, README 다이어트, 의존성 무게 파서 구현).
*   `Gemini Decision 1` 정성 채점(`decision_scorer`), `component_type` 확정 후 유형별 Python 팩트 채점(`fact_scorer`, `rubric_blender`), 4단계 무료 할당량 폴백 체인 구현.
*   통과 및 P0 레포 대상 `Flash-Lite` 3줄 요약 및 임베딩 저장, `gmp eval --module preprocessor/scorer` 검증 완료.

### Phase 2 (3주차, MVP): 하이브리드 검색 엔진 및 로컬 `stdio` MCP 서버 구현
*   SQLite 메타데이터 필터 + `FTS5` 키워드 + 벡터 유사도 + 7대 루브릭 동적 가중치 리랭킹(`hybrid_search`) 및 4조건 중복 그룹핑(`dedup_grouper`) 구현.
*   `FastMCP` 기반 `git-my-parts-mcp` 로컬 `stdio` 서버 구축 (`search_parts`, `fetch_part_code`, `add_manual_repo`).
*   GitHub Raw 실시간 지연 추출기 및 다중 언어 스마트 슬라이서(`slicer`) 구현, `gmp eval --module search/dedup/slicer` 검증 후 IDE 연결 테스트.

### Phase 3 (4주차, MVP 완성): 3-Track 수집 자동화 및 무중단 자가 복구 고도화
*   Track 1(트렌드), Track 2(Evergreen 명작 및 Awesome 리스트 파서), Track 3(수동 URL P0 큐 & 기존 `github_trend_vault` 시드 데이터 일괄 이관) 완비.
*   일일 할당량 20% P0 예약제 및 여유 할당량 기반 `is_provisional = True` 항목 자동 재채점(Self-Healing) 스케줄러 완성 및 실제 데이터 E2E 실측 검증.

### Phase 4 (Post-MVP 확장): Oracle VPS 원격 MCP · 경량 Web 관리 콘솔 · 무인 배포
*   **원격 MCP 서버:** Oracle Cloud Always Free VPS에서 `gmp-mcp`를 `Streamable HTTP / SSE` + Bearer 토큰 인증(`GMP_MCP_BEARER_TOKEN`) 또는 Tailscale/SSH 터널 바인딩으로 상시 구동하여 다중 PC IDE에서 원격 접속.
*   **경량 Web 관리 콘솔 (`src/git_my_parts/web/`):** `FastAPI + Jinja2/HTMX` 기반 인증 보호 웹 UI 구축 — 카탈로그 검색·필터(`ANALYZED`/`PENDING`/`SKIPPED`/`needs_review`), 개별 부품 정보(분류·요약·키워드·`core_*_paths`·중복 대표) 수정 및 상태 승격/제외, `system_config`(`min_stars` 등)·`dynamic_keywords`(수집 키워드) 및 `blocked_keywords`(AI 호출 전 0토큰 수집 제외 키워드, `01` 3절 참조) 편집, 수동 URL 즉시 분석 및 `missed_viral_logs` 오답노트 열람.
*   **크롬 확장 원클릭 수집 연동 (`POST /api/manual` + Manifest V3):** GitHub 페이지 URL 복사/붙여넣기 없이 브라우저 확장 아이콘 클릭(또는 단축키)만으로 현재 탭 저장소를 Bearer 토큰 인증으로 즉시 수동 인입(`service.add_manual_repo`)하고 JSON 응답으로 신규·중복·분석 상태를 표시.
*   **Oracle VPS 무인 운영 (`deploy/`):** `systemd` 서비스(`gmp-mcp.service`, `gmp-web.service`, `MemoryMax=600M`) 및 `systemd timer`(`gmp-crawl.timer`로 `gmp crawl` → `gmp heal` 주기 실행) 구성.
*   **월간 자가 진화 & 알림:** 월간 Self-Audit 4대 지표 SQL 집계 및 `Gemini Flash` 보강 제안 리포트 생성(웹 콘솔 반영 및 선택적 Telegram 알림).

### Phase 5 (차기 고도화): 근거 기반 분석 · 0토큰 다중 분류 · 가중치 하이브리드 검색 업그레이드

*   **Phase 0 (평가 베이스라인 고정):** `eval/datasets/`에 `overrated`/`underrated`/복합 도메인/구체 기능 쿼리 20~30건을 추가하고 현재 Recall@5·MRR·분류 정확도 베이스라인 실측.
*   **Phase 1 (0토큰 다중 분류 · 기술 스택 + 가중치 FTS5):** `Decision 1` 확률 분포에서 `secondary_taxonomy_l2` 0토큰 수확, `_parse_manifest_packages()` 보존 기반 0토큰 `tech_stack`, README 기능 지문(`capability_index_text`) 0토큰 수확, `parts_fts` 멱등 재구축 및 `bm25()` 컬럼별 가중치, `build_embed_text()` 단일 헬퍼 통합.
*   **Phase 2 (조건부 Micro-Probe · 요약 근거 주입):** 기존 `CodeFetcher` + `slicer.py(outline)`(64KB 캡, 429 가드)를 재사용해 짧은 README(`<600자`)/P0 레포 Pre-Stage 3a 1파일 프로브 및 통과 레포 요약 시 `core_*_paths` 1~2개 근거 주입, `[차별점]` 1줄 + `SUMMARY_MAX_OUTPUT_TOKENS=1536` 반영.
*   **Phase 3 (점진 백필 & 정량 검증):** `profile_version` 기반 `gmp heal` 잔여 할당량 소량 백필(20~30건/일, P0 20% 예약 보호) 및 실제 `data/parts_catalog.db` Grounded Real-Data Gate 검증.

### Phase 6 (품질·신선도·보안 위생): Freshness & Hygiene 파이프라인

*   **Phase A (기반·즉시 격리):** `parts_catalog`에 `repo_health` 6종 상태(`ACTIVE`/`STALE`/`PROBATION`/`ARCHIVED`/`SUNSET`/`QUARANTINED`) 및 신선도·지문 컬럼을 도입한다. `HybridSearchEngine` 기본 필터에서 `ARCHIVED`/`SUNSET`/`QUARANTINED`를 제외하고 `PROBATION`/`STALE`은 배지·소폭 감점과 함께 노출한다. `record_part_review`의 `DROPPED` + 위험 사유 즉시 퇴출/격리, MCP 신선도·보안 배지, `fetch_part_code` 404 SHA 폴백 시 Drift 자동 마킹을 적용한다.
*   **Phase B (0토큰 자동화 & 일괄 정리):** ETag(`If-None-Match` / `304`) + Tiered TTL 일일 0토큰 동기화, 도입 직후 0토큰 일괄 백필(`gmp hygiene --backfill`), 무인 Auto-Sunset(404/미사용 아카이브), `ZOMBIE_HYPE`·0토큰 보안 스캔(`skill_audit_json` 재활용), 웹 `/hygiene` 일괄 정리(Triage) 콘솔을 제공한다.
*   **Phase C (정밀화 & 입구 숙성):** README/Tree/스타 기반 Semantic Drift 감지(`needs_reanalysis = 1`) 후 일일 여유 무료 할당량으로만 점진적 AI 재분석(`gmp heal --reanalyze-limit 5`)을 수행하고, 신생 트렌드 30일 `PROBATION` 숙성 필터를 적용한다.
