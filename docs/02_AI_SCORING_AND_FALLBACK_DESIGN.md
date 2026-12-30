# 02. AI 판단·채점 및 무료 할당량 폴백 설계서

## 1. 고정 2단계 분류 체계 (Fixed Taxonomy Canonical Enum)
검색 정확도와 중복 기능 정리를 위해 AI가 임의의 태그를 생성하지 못하도록 아래 **21개 정규 소분류 코드(`taxonomy_l2`)** 중 정확히 1개를 선택하게 하고, 대분류(`taxonomy_l1`)는 Python 매핑 테이블(`L2_TO_L1`)로 결정론적 파생한다.

| 대분류 (`taxonomy_l1`) | 정규 소분류 코드 (`taxonomy_l2`) | 한글 라벨 |
| :--- | :--- | :--- |
| **`Local_LLM`** | `local_llm.inference_runtime` | 추론 엔진/런타임 |
| **`Local_LLM`** | `local_llm.quantization_opt` | 양자화/최적화 |
| **`Local_LLM`** | `local_llm.serving_gateway` | 로컬 서빙/게이트웨이 |
| **`Local_LLM`** | `local_llm.edge_embedded_ai` | 엣지/임베디드 AI |
| **`AI_Coding_Dev`** | `ai_coding_dev.coding_agent_cli` | 코딩 에이전트/CLI |
| **`AI_Coding_Dev`** | `ai_coding_dev.planning_spec_sdd` | 기획·설계·스펙 주도 개발 (PRD/SDD/Architecture) |
| **`AI_Coding_Dev`** | `ai_coding_dev.codebase_analysis` | 코드베이스 인덱싱·아키텍처 분석·리팩토링 |
| **`AI_Coding_Dev`** | `ai_coding_dev.test_debug_auto` | 테스트·디버깅·코드리뷰·정적분석 자동화 |
| **`AI_Coding_Dev`** | `ai_coding_dev.embedded_hw_assist` | 임베디드/하드웨어 개발 보조 |
| **`Agent_MCP_Skill`** | `agent_mcp_skill.mcp_server_client` | MCP 서버/클라이언트 |
| **`Agent_MCP_Skill`** | `agent_mcp_skill.orchestration` | 에이전트 오케스트레이션 |
| **`Agent_MCP_Skill`** | `agent_mcp_skill.reusable_skill_tool` | 재사용 가능 Skill/Tool |
| **`Agent_MCP_Skill`** | `agent_mcp_skill.system_prompt_guardrail` | 시스템 프롬프트/가드레일 |
| **`UI_Game_Creative`** | `ui_game_creative.ai_ui_frontend` | AI UI/프론트엔드 생성 |
| **`UI_Game_Creative`** | `ui_game_creative.game_ai_assets` | 게임 AI/NPC/에셋 |
| **`UI_Game_Creative`** | `ui_game_creative.interactive_dashboard` | 인터랙티브 웹/대시보드 |
| **`UI_Game_Creative`** | `ui_game_creative.multimodal_media` | 멀티모달(음성/이미지/비디오) |
| **`Data_RAG_Utility`** | `data_rag_utility.doc_pdf_parsing` | 문서/PDF 파싱 |
| **`Data_RAG_Utility`** | `data_rag_utility.web_crawl_browser` | 웹 크롤링/브라우저 제어 |
| **`Data_RAG_Utility`** | `data_rag_utility.memory_vector_search` | 에이전트 메모리·RAG·벡터/하이브리드 검색 |
| **`Data_RAG_Utility`** | `data_rag_utility.eval_observability` | 평가(Eval)/관측성(Observability) |

---

## 2. Gemini Decision 1 병렬 질문 설계 (문맥·정성 평가 집중)
입력 컨텍스트: `[<untrusted_readme>정제된 다이어트 README (≤2.5k 토큰)</untrusted_readme> + Python 원시 정적 팩트 요약 + 후보 파일 경로 목록]`

> **설계 최적화 및 인젝션 방어 원칙:** `01_COLLECTOR_AND_PREPROCESSOR_SPEC.md`의 3.5절에 따라 Stage 2a에서 추출한 원시 정적 팩트와 이미 `True`로 선확정(Short-circuit)된 플래그, 그리고 파일 3개 이하 소형 레포의 파일 경로 선택 질문은 AI 호출에서 생략한다. 또한 README는 `<untrusted_readme>` 구분자로 감싸 레포 내 악성 프롬프트 인젝션이 채점 지시를 덮어쓰지 못하게 차단한다.

### 2.1 게이트키퍼 질문 (`Yes/No`)
1. `is_valuable`: 실제 개발에 활용 가치가 있는가? (과장 광고/빈 껍데기 vs 진짜 실무 도구/기획 템플릿 판별)
   - **판정 기준 명확화:** 단순 링크 모음이나 기초 학습용 튜토리얼, 빈 래퍼는 제외(`No`)하되, **실무 프로젝트의 기획·설계·아키텍처 수립에 바로 적용할 수 있는 스펙 템플릿, PRD 생성 프레임워크, AI 코딩 워크플로우/룰셋(`CLAUDE.md`, `.cursorrules` 등)은 높은 가치(`Yes`)로 인정**한다.
2. `is_standalone_component`: 프로젝트 전체가 아닌 독립적인 툴, 라이브러리, 프롬프트, 또는 기획/설계 템플릿 부품으로 분리 적용이 가능한가?
3. `has_mcp_support`: *(Python 정적 탐지에서 미확정된 경우에만 질문)* MCP(Model Context Protocol)를 공식 지원하거나 플러그인 형태로 즉시 연동 가능한가?
4. `has_reusable_prompts`: *(Python 정적 탐지에서 미확정된 경우에만 질문)* 코드 변수 내부나 문서 내에 바로 가져다 쓸 수 있는 고품질 시스템 프롬프트나 AI 에이전트 룰/명세 템플릿이 내장되어 있는가?

### 2.2 부품 유형, 분류 및 핵심 파일 경로 탐색 (`Choice`, 최대 255개)
5. `component_type`: 부품의 핵심 형태를 아래 4가지 중 1개로 선택
   - `Code_Tool` (독립 코드 모듈, 라이브러리, CLI 도구)
   - `MCP_Server` (MCP 서버 또는 플러그인)
   - `Prompt_Skill` (재사용 가능한 시스템 프롬프트, 에이전트 스킬)
   - `Planning_Spec_Workflow` (기획·설계·아키텍처 템플릿, PRD 프레임워크, 스펙 주도 개발 워크플로우, AI 코딩 룰셋)
6. `taxonomy_l2`: 위 21개 정규 소분류 코드 중 1개만 단일 선택 *(단일 패스 내에서 `l1`과 `l2`가 어긋나는 모순을 막기 위해 `taxonomy_l1`은 질문하지 않고 `L2_TO_L1` 매핑 테이블로 자동 파생)*
7. `core_code_file`: *(후보 파일 > 3개인 경우에만 질문)* 필터링된 파일 경로 목록(≤250개 + `NONE`) 중 핵심 기능/툴 구현 파일 선택 → **확률 상위 3개 경로 저장**
8. `core_prompt_file`: *(후보 파일 > 3개인 경우에만 질문)* 필터링된 파일 경로 목록(≤250개 + `NONE`) 중 핵심 프롬프트 파일 선택 → **확률 상위 2개 경로 저장**
9. `core_spec_or_workflow_file`: *(후보 파일 > 3개인 경우에만 질문)* 필터링된 파일 경로 목록(≤250개 + `NONE`) 중 **기획/설계 템플릿, 워크플로우 정의, AI 룰 파일(`spec`, `prd`, `plan`, `claude.md`, `.cursorrules` 등)** 선택 → **확률 상위 2개 경로 저장**

### 2.3 7대 핵심 평가 루브릭의 하이브리드 산출 (Stage 3a AI 정성 → Stage 3b Python 팩트 결합)
1. **Stage 3a (`scorer/decision_scorer.py`):** `Decision 1`에게 문맥을 읽어야만 판단할 수 있는 **4개 정성 질문(1~5점 Ordered Rubric)**을 던져 토큰 로그 확률(`logprobs`) 기댓값($\sum_{i=1}^{5} i \cdot P(i)$)을 구하고 `component_type`을 확정한다.
2. **Stage 3b (`scorer/fact_scorer.py` + `scorer/rubric_blender.py`):** 확정된 `component_type`에 맞춰 Python이 유형별 3.5개 팩트 지표를 계산하고, AI 정성 3.5개 지표와 결합해 최종 `total_score`를 확정한다.

| 평가 항목 | 채점 주체 및 비중 | 1점 (하) 기준 | 5점 (상) 기준 |
| :--- | :--- | :--- | :--- |
| **1. 퀄리티 (Quality)** | **Python 50% + AI 50%** | 구조 조잡, 문서/예제/테스트 부실 | 아키텍처·설계 명확, 테스트·타입·문서/템플릿 완비 |
| **2. 성능·실효성 (Performance)** | **100% Gemini Decision 1** | 속도·정확도·실효성 근거 없거나 비효율적 | 명확한 벤치마크 우위, 저자원/고속 동작 또는 탁월한 설계 품질 |
| **3. 트렌드 (Trend)** | **100% Python 공식** | 스타 증가 속도(Velocity) 및 포크 비율 저조 | 최근 스타 급증 및 실사용(Fork) 비율 최상위 |
| **4. 호환성·이식성 (Compatibility)** | **100% Gemini Decision 1** | 특정 플랫폼/프레임워크에 강하게 종속 | 표준 프로토콜(MCP, OpenAI 호환, 범용 마크다운 스펙) 및 높은 이식성 |
| **5. 유지보수 (Maintenance)** | **100% Python 공식** | 장기 커밋 중단, 릴리즈 없음 *(비코드 레포는 감점 완화)* | 최근 커밋 활발, 릴리즈/태그 관리 우수 |
| **6. 의존성 가벼움 (Lightness)** | **100% Python 공식** | 거대 프레임워크, GPU/복잡한 환경 필수 (`weight=5`) | 순수 기획/프롬프트(`weight=1`, 5.0점) 또는 경량 단일 패키지 |
| **7. 미래가치·확장성 (Future Value)** | **100% Gemini Decision 1** | 일회성 데모, 확장 불가 | 플러그인/모듈화 구조, 생태계 확장성 및 장기 재사용 가치 높음 |

- **종합 점수(Total Score):** 위 7개 지표(AI 정성 3.5 + Python 팩트 3.5)의 가중 평균.

---

## 3. 고성능 검색용 텍스트 요약 (Gemini Flash-Lite 전면 적용 + Python 비상 폴백)
- **실행 조건:** `(is_valuable 확률 >= 유형별 동적 임계치 AND 종합 점수 >= 3.2) OR source_track == 'manual'`인 레포 전체 (일평균 약 15~25건, `Flash-Lite` 일일 무료 할당량의 2% 미만 소모). 수동 P0(`manual`) 레포는 점수/확률과 무관하게 무조건 요약·임베딩을 생성하여 검색 가능 상태를 보장한다.
- **왜 모든 통과 레포에 Flash-Lite 요약을 생성하는가? (검색 Recall 보장):**
  - 원본 GitHub `description`과 README 첫 문단은 95%가 영어이며 추상적인 홍보 문구인 경우가 많다. 이를 그대로 임베딩하면 사용자가 IDE에서 한국어 자연어(예: *"기획서 PRD 쪼개주는 워크플로우"*, *"GPU 없는 PDF 표 파서"*)로 검색할 때 의미 유사도와 키워드 매칭이 크게 떨어진다.
  - 따라서 통과한 모든 알짜 부품에 대해 `Gemini Flash-Lite`를 호출하여 **한국어 핵심 설명과 한/영 기술 키워드가 모두 포함된 구조화 요약**을 생성한다.
- **출력 포맷 (JSON, `response_schema` 강제, 최대 2,048토큰 — 방식 A 5섹션 실무 브리핑형):**
  - `one_line_pitch` (`STRING`): 추상적 마케팅어나 `+` 구분자 없이 "무엇을 어떻게 해주는지" 직관적으로 정의한 한국어 한 줄 정의 (**한글 포함 필수**, `+` 구분자 포함 시 폴백)
  - `core_mechanism` (`STRING`): 설치 절차가 아니라 입력 → 내부 처리 → 출력 메커니즘(컬렉션 레포면 포함된 핵심 모듈과 연동 구조)을 설명하는 1~2문장
  - `key_highlights` (`ARRAY<STRING>`): 해당 레포만의 차별 기능이나 포함 모듈을 정리한 구체적 불릿 3~4개
  - `when_to_use` (`STRING`): 구체적인 실무 적용 상황 1~2문장
  - `quick_start` (`STRING`): 단순 `git clone`만이 아니라 실제 README 기준 설치·실행 명령어, MCP 등록 커맨드, 또는 복사할 핵심 서브디렉토리/파일 경로를 백틱과 함께 명시
  - `prerequisites` (`STRING`): 필요한 API 키, 런타임(Docker/Node/Python), 대상 IDE/엔진 등 (없으면 빈 문자열)
  - `search_keywords` (`ARRAY<STRING>`): 특정 도메인 예시 복붙(Few-shot Anchoring)을 방지하기 위해 실제 README·기능에서 추출한 한/영 검색 키워드 6~8개 (DB `key_features`로 저장해 FTS5·임베딩 호환 유지)
  - **조립 및 검증:** `format_briefing_problem_solved()`가 `[핵심 동작]`, `[주요 특징]`, `[언제 쓰나]`, `[빠른 활용법]` 필수 4마커(및 비어있지 않을 때 선택 `[전제조건]` 1마커)를 `\n`으로 결합해 `problem_solved` 단일 문자열로 저장한다. `one_line_pitch` 한글 누락/` + ` 포함 또는 필수 4마커 중 하나라도 누락(`all` 검증) 시 `ValueError`로 다음 모델로 폴백하고, 전 모델 실패 시 0토큰 폴백 요약(`is_provisional = True`)으로 강등한다.
- **입력 컨텍스트 보강:** 섹션 우선 절단된 README(`diet_readme`: `9,000자` 초과 시 도입부 `3,500자` + `Features`/`Quick Start`/`Installation`/`Usage`/`Examples`/`Architecture`/`Skills`/`MCP` 섹션 우선 보존)와 함께 GitHub `description`, `topics`, `main_language`, `dependency_summary`, 역할별 `core_*_paths`, `SKILL.md` 발췌(최대 2,500자), `component_type`별 맞춤 지시를 전달한다.
- **429 비상 폴백 (Zero-Token Fallback):** 만약 대량 초기 시드 적재 등으로 인해 당일 `Flash-Lite` 할당량까지 모두 소진된 경우에만, Python이 `GitHub description + topics + 정제된 README 첫 번째 본문 문단(300자)`을 결합해 임시 요약(`is_provisional = True`)으로 저장하고 익일 Self-Healing 시점에 한국어 요약으로 업그레이드한다.
- **비정상 JSON 방어 & 전체 요약 시간 예산 상한:** `parse_json_object()` 공용 헬퍼로 빈 응답, 마크다운 코드펜스(```` ```json ````), 1원소 JSON 배열(`[ {...} ]`)을 안전하게 언래핑·검증하고 파싱/타입 오류 시 다음 모델로 폴백한다. 또한 모델별 `20.0s` 타임아웃과 별도로 **전체 요약 시간 예산 상한(`SUMMARY_TOTAL_TIMEOUT_SECONDS = 35.0`)**을 적용해 다중 모델 누적 지연(`> 80s`)을 차단하며, 잔여 예산 `<= 1.0s` 시 즉시 0토큰 폴백 요약으로 강등한다.

---

## 4. 100% 무료 Google AI Studio 전용 폴백 및 할당량 방어

로컬 LLM과 유료 과금을 사용하지 않으므로, **Google AI Studio 내 모델별 독립 무료 할당량**과 **익일 자동 재개 큐**를 결합한다.

### 4.1 4단계 폴백 체인 (Fallback Chain)
- **Tier 1 (메인):** `gemini-decision-1` (판단·채점·파일선택) + `gemini-flash-lite` (통과본 3줄 요약)
- **Tier 2 (Decision 1 `429`/`503` 초과 시):** `Flash-Lite` 계열(`gemini-3.5-flash-lite` → `3.1-flash-lite`, `flash-lite` 할당량 1,500)의 Structured Output(JSON)으로 판단·채점·요약을 통합 대체 → DB에 **`is_provisional = True`** 기록.
- **Tier 3 (Flash-Lite까지 소진 시):** `Flash` 계열(`gemini-3.8-flash` → `3.7` → `3.6` → `3.5-flash`, `flash` 할당량 500)로 동일 처리 → **`is_provisional = True`** 기록. (`FallbackJsonScorer`는 `parse_json_object()`로 비정상 JSON/리스트를 방어하며 `ServerError`/`429`/파싱 오류 시 다음 후보 모델로 자동 폴백한다.) **경로 선택 제약:** `FallbackJsonScorer`는 프롬프트에서 `core_code_paths`(최대 3), `core_prompt_paths`(최대 2), `core_spec_paths`(최대 2)를 Candidate paths에서만 고르도록 지시하고, 응답 경로를 후보 목록과 교집합으로 필터링한다. 세 목록이 모두 비면 후보 중 코드 확장자 파일 상위 3개로 보충한다(환각 경로·빈 배열로 `fetch_part_code` 대상이 사라지는 것을 방지).
- **Tier 4 (모든 Google AI Studio 일일 할당량 소진 시):**
  - 에러로 종료하지 않고, 남은 레포를 DB에 `status = 'PENDING'` 상태로 보존.
  - **익일 할당량 리셋 시각(UTC 00:00 / KST 09:00 이후)** 스케줄러가 `P0 → P1 → P2` 순으로 자동 재개.

### 4.2 우선순위 큐 및 자가 복구(Self-Healing)
- **P0 예약제:** 일일 `Decision 1` 가용 호출량의 **20%는 P0(수동 URL 입력)** 전용으로 남겨두고, P1/P2 배치 작업은 80% 도달 시 익일로 이월.
- **유형별 임계치 및 고스타 경계선 승격:** `Prompt_Skill`과 `Planning_Spec_Workflow`는 `threshold = 0.60`을 적용하고, Stage 3a 입력에 GitHub `description`·`topics`를 포함한다. 또한 `threshold - 0.10 <= is_valuable_prob < threshold` 경계 구간이더라도 `stars >= 10,000` 및 `total_score >= 3.8`을 충족하는 고검증 레포는 `SKIPPED` 대신 `ANALYZED` + `needs_review = True`로 승격한다.
- **신뢰도 폴백:** `Decision 1`의 `confidence < 0.65`인 애매한 레포는 `needs_review = True` 플래그를 달아 추후 검토 대상으로 분리.
- **자가 복구 (Self-Healing):** 주말 등 신규 트렌드 레포가 적어 `Decision 1` 일일 할당량이 남는 날, `is_provisional = True`인 레포들을 자동 조회해 `Decision 1`으로 재채점하여 정밀 가중 점수로 업그레이드한다. GitHub API `403/429` 한도 초과(`GitHubRateLimitError`) 시 `process_pending_queue`는 `retry_count`를 소모하지 않고 즉시 조기 중단하며, `heal_provisional_parts`는 단건 오류를 격리해 배치 전체가 중단되지 않도록 보호한다. 대상은 `is_provisional = True` 레코드에 더해, **정상 상태이지만 `problem_solved`가 비어 있지 않고 필수 4개 섹션 마커(`[핵심 동작]`, `[주요 특징]`, `[언제 쓰나]`, `[빠른 활용법]`) 중 하나라도 누락된 레코드**(구 3줄 포맷 및 깨진 요약 포함)를 포함하며, 요약이 필수 4개 마커를 모두 갖출 때만 업그레이드로 집계한다. 요약 비대상(`problem_solved = ''`) 레코드는 제외한다.
- **설정 주도형 채점 정책 (`ScoringPolicy` + `SYSTEM_CONFIG_SPECS`):** 팩트 채점 수치(`score.trend.star_log_slope=0.72`, `score.trend.star_weight=0.60`, `score.quality.non_code_single_template_bonus=1.20`, `score.lightness.non_code_manifest_penalty=0.50`, `score.maintenance.no_release_activity_base=4.00`)와 검토 기준(`review.*`)을 `system_config`로 외부화하여 코드 수정 없이 `/settings`에서 튜닝할 수 있다. 또한 `pyproject.toml`의 `dynamic = ["dependencies"]`·`[tool.poetry.dependencies]`·`requirements/`·`setup.py`를 감지해 대형 Python 프레임워크가 `0 packages` 만점으로 오판되는 문제를 차단한다. 이미 `ANALYZED` 상태인 레포는 `uv run gmp heal --rescore-facts`(DB 기준 즉시 0토큰 재계산) 또는 `--rescore-facts --refresh-github`(GitHub 메타데이터·트리·manifest만 경량 재조회 후 0 LLM 토큰으로 유지보수·트렌드·가벼움 일괄 재계산)로 기존 정성 점수와 요약을 보존한 채 최신 정책을 반영할 수 있다.
- **0토큰 일괄 백필 및 ETag/Tiered TTL 주기 동기화 (`scorer/hygiene_worker.py`):** 도입 직후에는 `gmp hygiene --backfill`로 Gemini 토큰 **0 소모** 상태에서 기존 전체 레포의 GitHub 메타(ETag 저장)·Tree·README 해시·보안 스캔·`ZOMBIE_HYPE`·Semantic Drift를 일괄 점검한다(GitHub Rate Limit 중단 시 `metadata_refreshed_at IS NULL` 우선 정렬로 멱등 재개). 일상 운영에서는 **Tiered TTL**(Hot/`is_favorite`/`ADOPTED`/`use_count > 0`/`PROBATION`: **7일**, 일반 `ACTIVE`: **30일**, `STALE`: **90일**)과 `If-None-Match` ETag 조건부 요청(`304 Not Modified` 시 GitHub 한도 **0 소모**)을 결합해 매일 소량(`gmp hygiene --limit 25`)을 순환 갱신하며, `PROBATION` 30일 경과 레포의 `ACTIVE` 승격/퇴출 및 미사용 404/아카이브의 무인 Auto-Sunset을 수행한다.
- **여유 할당량 기반 점진적 AI 재분석 (`needs_reanalysis = 1`):** `P0 → P1 → P2` 신규 큐 처리 후 일일 무료 할당량(80% 상한, 20% P0 예약 보호)에 여유가 남을 때만 `gmp heal --reanalyze-limit 5`로 `needs_reanalysis = 1` 레포를 `is_favorite`/`ADOPTED` → `use_count` → `stars` 급증 순으로 점진 재분석해 요약·핵심 경로·정성 점수를 업그레이드한다.

---

## 5. 시스템 자가 진단 및 진화 엔진 (Self-Audit Feedback Loop)

수집된 카탈로그 데이터, 탈락 이력(`drop_stage`, `drop_reason`), 수동 인입 오답노트(`missed_viral_logs`), 그리고 IDE에서 실제로 코드를 꺼내 쓴 이력(`use_count`)을 결합해 매월 1일 10:00 KST(또는 수동 명령 시) 시스템이 스스로 약점을 진단하고 보강안을 제안한다.

### 5.1 Python + SQL 0토큰 자가 진단 4대 지표 집계
AI를 호출하기 전 Python과 SQL 쿼리만으로 아래 4가지 팩트 통계를 정확히 추출한다.
1. **신규 트렌드 키워드 사각지대 (Keyword Blind Spot Top 5):**
   - `missed_viral_logs`에서 `miss_category = 'KEYWORD_BLIND_SPOT'`으로 분류된 레포들의 GitHub `topics` 및 설명 단어를 집계하여, 현재 수집 키워드(`dynamic_keywords`)에 없는 최빈출 신규 유행어 Top 5를 추출한다 (예: `a2a`, `context-engineering`, `spec-kit`).
2. **부품 유형별 필터 과잉 차단율 (False Negative Rate):**
   - `STAGE_2_STATIC` 또는 `STAGE_3_DECISION`에서 탈락(`SKIPPED`)했으나 사용자가 수동으로 P0 복구한 레포들의 탈락 사유 분포를 `component_type`별로 집계한다.
   - 예: *"최근 한 달간 `is_valuable_prob` 0.60~0.69 구간에서 탈락한 뒤 수동 복구된 레포의 80%가 `Planning_Spec_Workflow`(기획/설계 템플릿) 유형임 → 해당 유형의 통과 임계치를 0.70에서 0.60으로 완화 권장"*.
3. **고정 분류표(Taxonomy L1/L2) 카테고리 공백 (Category Blind Spot):**
   - 5대 대분류 및 세부 소분류별 `ANALYZED` 부품 수와 상위권(`total_score >= 4.0`) 부품 수를 집계하여, 상대적으로 수집이 빈약한 사각지대 소분류를 식별한다.
4. **실사용 ROI 기반 루브릭 가중치 보정 (Actual Usage ROI):**
   - 단순 검색 노출(`search_parts`)이 아니라 **실제로 코드/템플릿 원문을 다운로드한(`fetch_part_code` 호출로 `use_count > 0`인) 부품들**의 7대 루브릭 평균 점수 프로필을 전체 평균과 비교한다.
   - 예: *"실제 개발에 채택한 부품들의 88%가 `score_lightness >= 4.2` 및 `score_compatibility >= 4.3`에 집중됨 → 기본(`balanced`) 랭킹 수식에서 가벼움과 호환성 가중치 상향 권장"*.

### 5.2 월간 보강 제안 리포트 및 원클릭 동적 반영 (Gemini Flash 월 1회 ~1,000토큰)
- 위 5.1절에서 집계된 압축 통계 JSON을 `Gemini Flash`에 월 1회 전달하여 **[월간 `git-my-parts` 자가 진단 및 보강 제안서]**를 생성해 텔레그램(또는 CLI/대시보드)으로 발송한다.
- **재배포 없는 즉시 반영:** 제안된 신규 수집 키워드는 `dynamic_keywords` 테이블에, 유형별 임계치(`threshold.is_valuable.*`) 및 루브릭 가중치 조정안은 `system_config` 테이블(`03_STORAGE_AND_HYBRID_SEARCH_SPEC.md` 참조)에 웹 관리 콘솔 또는 텔레그램 인라인 승인 버튼(또는 CLI 명령)을 통해 즉시 반영되어 당일 다음 배치부터 적용된다.

---

## 6. 채점·폴백 모듈화 및 성능 평가(Benchmark) 규격

채점 엔진은 **정적 팩트 계산(`scorer/fact_scorer.py`)**, **AI 정성 채점(`scorer/decision_scorer.py`)**, **루브릭 결합(`scorer/rubric_blender.py`)**, **폴백 라우터(`scorer/fallback_chain.py`)**로 책임을 분리하여 각 단계를 독립적으로 검증할 수 있게 한다.

- **성능 평가 명령 및 기준 (`gmp eval --module scorer`):**
  - **평가 데이터셋:** 사람이 라벨링한 Golden Repo 세트 (코드 툴, MCP 서버, 프롬프트/스킬, 기획/스펙 템플릿 균형 구성).
  - **핵심 평가 지표:**
    1. **유형 간 공정성(Bias Check):** 코드 레포 vs 비코드(`Planning_Spec_Workflow`, `Prompt_Skill`) 간 `total_score` 평균/분포 편향 검증
    2. **폴백 일치도(Tier Alignment):** `Decision 1`(Tier 1)과 `Flash-Lite`/`Flash`(Tier 2/3) 점수 간 순위 상관도(Spearman $\rho \ge 0.85$) 및 평균 절대 오차(MAE)
    3. **분류·추출 정확도:** `is_valuable` Precision/Recall, `taxonomy_l2` Top-1 Accuracy, `core_*_paths` Top-K Hit Rate
