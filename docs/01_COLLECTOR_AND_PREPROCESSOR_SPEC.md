# 01. GitHub 수집 및 0토큰 전처리 명세서

## 1. 수집 원칙 및 타겟 범위
- **언어 제한 없음:** Python, TypeScript/JS, C/C++(임베디드 포함), Go, Rust, 순수 프롬프트/마크다운 레포지토리 모두 수집.
- **검증된 프로젝트 우선(Quality Gate):** 무분별한 크롤링을 막기 위해 트랙별 최소 인기도 및 활성도 기준을 적용하여 '검증되고 많이 활용되는' 프로젝트만 선별 수집한다.

---

## 2. 3-Track 수집 파이프라인

### Track 1: 트렌드 수집기 (매일 1회, 02:00 KST)
- **목적:** 현재 주목받는 신규 AI/Agent/MCP/코딩 도구 및 기획·설계·스펙 주도 개발(SDD) 프레임워크 발굴
- **대상 키워드/토픽 (기본 시드 + DB `dynamic_keywords` 동적 병합):**
  - 기본 시드: `ai`, `llm`, `agent`, `mcp`, `skill`, `local-llm`, `coding-agent`, `prompt`, `spec-driven`, `prd`, `architecture`, `workflow`, `planning`, `claude-code`, `cursorrules`, `methodology`
  - **동적 확장:** 코드 재배포 없이 SQLite `dynamic_keywords` 테이블에 추가된 신규 유행 키워드(예: `a2a`, `context-engineering`, `spec-kit` 등)를 매 크롤링 시 자동으로 병합하여 쿼리한다.
- **검증 기준 (1차 필터 — 검증된 인기 프로젝트 전용):**
  - 일반 분야(`Code_Tool` 등): `stars >= 2,000` AND `pushed >= 최근 180일`
  - 특화 분야(`mcp`, `spec-driven`, `prd`, `claude-code`, `cursorrules`, `embedded`, `stm32`, `firmware`, `gamedev`, `unity`, `godot`, `unreal`): `stars >= 1,000` AND `pushed >= 최근 180일`
  - *(초기 저스타·단기 바이럴 레포는 자동 수집 대상에서 제외한다)*
- **GitHub Search API 속도 제한 및 상한 방어:**
  - Search API의 **분당 30회 제한**(Core REST API 5,000 req/hr와 별도)을 준수하기 위해, 키워드는 `OR`로 묶어 쿼리 수를 최소화한다(GitHub 쿼리 길이 256자 및 부울 연산자 5개 제한 준수).
  - 매 응답의 `X-RateLimit-Remaining`과 `403`/`429` 응답의 `Retry-After` 헤더를 파싱해 비동기 지수 백오프를 적용한다.
  - 단일 쿼리 결과가 GitHub Search API 상한(1,000건)에 근접하면 `created:`/`pushed:` 날짜 구간을 분할해 누락 없이 수집한다.
- **우선순위:** `P1`

### Track 1b: 커뮤니티 바이럴 발굴기 (`CommunityCollector`, 키리스 3대 소스)
- **목적:** GitHub 검색 쿼리에 잡히기 전에 개발자 커뮤니티에서 높은 반응을 얻고 GitHub에서도 스타·유지보수로 검증된 유명·유용 오픈소스 부품을 선포착하여 `PENDING (P1)` 큐에 적재한다.
- **3대 무인증(Keyless) 수집 소스 (1GB VPS 안전 · `httpx` 경량 호출):**
  1. **Hacker News (Algolia API):** `hn.algolia.com/api/v1/search` (인기순, `tags=story`, `query=github.com`, 최근 30일, `points >= 100`, `Show HN` 포함 모든 글에 단어 경계(`\b`) 관심 키워드 필터 적용, `score` 내림차순 정렬).
  2. **Reddit (Arctic Shift 공개 API):** `arctic-shift.photon-reddit.com/api/posts/search` (`query=github.com`, 최근 30일, `limit=100`, `score >= 50` 필터, `score` 내림차순 정렬). 대상 서브레딧은 `system_config`의 `community.subreddits`로 동적 관리하며, 422/타임아웃 시 해당 서브레딧만 격리 스킵한다.
  3. **Lobste.rs:** `lobste.rs/hottest.json` (개발자 큐레이션 피드, `score >= 15` 필터, 단어 경계(`\b`) 관심 키워드 매칭, `score` 내림차순 정렬).
- **URL 정규화 · 다중 언급 승격 · 소스 균형 선발 & 전용 게이트:**
  - `/blob/...`, `/issues/...`, `.git` 및 비저장소 경로(`/topics`, `/orgs` 등)를 0토큰 제거해 `owner/repo`로 정규화한다.
  - 여러 글/커뮤니티에서 중복 언급된 레포는 언급 횟수(`mentions`)를 집계해 `mentions >= 2` 후보를 최우선으로 승격한다.
  - 단일 언급 후보는 Reddit 다수 서브레딧을 라운드로빈 통합 풀 1개로 묶어 HN / Reddit / Lobste.rs 3대 소스 간 균형 라운드로빈으로 선발한다.
  - `community_source` 컬럼(`HN 180pts`, `r/LocalLLaMA 95↑`, `Lobsters 42↑`)을 기록하며, GitHub 메타 조회 상한 `min(limit * 5, 50)` 내에서 `gate.min_stars.community = 1000` (최근 90일 커밋, 비아카이브·비포크)을 적용한다.

### Track 1c: 큐레이션 피드 수집기 (`CuratedFeedCollector`, RSS/Atom + Trendshift + GitTrend)
- **목적:** 로그인·헤드리스 브라우저 없이 1GB VPS에서 0토큰으로 주요 테크 큐레이터·트렌딩 피드에서 검증된 GitHub 오픈소스를 정기 수집해 `PENDING (P1)` 큐에 적재한다.
- **기본 24개 소스 (`system_config`의 `curated.feeds`로 동적 관리):**
  - RSS/Atom/웹 8종: `GH Trending Weekly`, `GH Trending Monthly` (`mshibanami/GitHubTrendingRSS`), `GeekNews` (`news.hada.io/rss/news`), `Simon Willison` (`simonwillison.net/atom/everything/`), `Latent Space` (`latent.space/feed`), `Changelog News` (`changelog.com/news/feed`), `GitHub Blog AI` (`github.blog/ai-and-ml/feed/`), `Trendshift` (`trendshift.io/`).
  - `gittrend.io` `/best/*` 15종: `ai-agent`, `ai-workflow`, `ai-skills`, `ai-coding-assistant`, `mcp`, `local-llm`, `ai-memory`, `headless-browser`, `game-development`, `ui-components`, `design-system`, `iot`, `self-hosted`, `rag`, `static-analysis`.
  - `gittrend.io` 신생 급상승 1종: `GitTrend Rising` (`/rising`).
- **파싱 · 필터링 · 장애 격리 · 선발 규칙:**
  - Python 표준 라이브러리 `xml.etree.ElementTree`로 RSS 2.0(`<item>`) / Atom(`<entry>`)을 파싱한다.
  - 비XML(HTML) 응답(`Trendshift`, `gittrend.io` 등)은 Schema.org `@type: ItemList` JSON-LD를 최우선 추출하고, 없을 경우 `/repo/{owner}/{repo}` 상대 경로 및 `github.com/{owner}/{repo}` 링크 폴백을 적용한다(1.5MB 상한).
  - 동일 호스트(`gittrend.io` 등) 연속 요청 시 **1.5초 딜레이**를 적용해 Cloudflare `429`를 방어하며, 피드당 최대 30개 아이템, 아이템당 최대 3개 레포 추출 상한 및 피드별 장애 격리 스킵을 적용한다.
  - `gittrend.io/best/` URL 패턴 및 고선별 큐레이터 피드는 키워드 필터를 자동 면제하고, 범용 피드(`GH Trending`, `Changelog News`, `GitHub Blog AI`, `GitTrend Rising`)에는 단어 경계(`\b`) 관심 키워드 필터를 추가 적용한다. 모든 후보는 `gate.min_stars.community = 1000` (최근 90일 커밋, 비아카이브·비포크)을 통과해야 적재한다.
  - 다중 피드 중복 언급(`mentions >= 2`) 레포를 최우선 승격한 뒤 피드 간 라운드로빈으로 균형 선발하고, `community_source`에 피드 라벨(예: `GeekNews`, `GitTrend AI Agent`)을 기록한다.

### Track 1d: GitHub 공식 Trending 수집기 (`GitHubTrendingCollector`)
- **목적:** GitHub 공식 REST/GraphQL API에 없는 일간·주간·월간 급상승(`stars today / this week / this month`) 순위를 직접 확보해 `/trends` 페이지에 제공하고, 관심 키워드 일치 신규 레포만 선별적으로 카탈로그 큐에 편입한다.
- **수집 대상 및 파싱 계약:**
  - `https://github.com/trending?since=daily|weekly|monthly` 3개 페이지를 신규 외부 의존성 없이 `httpx` + Python 표준 라이브러리(`re`, `html`)로 파싱한다(타임아웃 `15s`, `User-Agent: git-my-parts/1.0`).
  - 각 항목에서 `rank`, `repo_id`, `url`, `description`, `language`, `stars`, `forks`, `stars_delta`를 추출해 `github_trending_cache` 테이블에 기간별 원자적 스냅샷으로 저장한다.
  - HTTP 오류 또는 파싱 결과 0건일 때는 **기존 캐시를 삭제·덮어쓰지 않고 보존**하며, 한 기간의 실패가 나머지 기간 및 타 크롤링 트랙을 중단시키지 않도록 장애 격리한다.
- **하이브리드 자동 편입 규칙 (무료 할당량 방어):**
  - 캐시된 전체 항목은 `/trends` 페이지에 모두 노출해 내 DB 매칭(`parts_catalog`) 결과를 함께 보여 준다.
  - `PENDING` 자동 편입은 `dynamic_keywords`(`track1`) + `DEFAULT_COMMUNITY_INTEREST_KEYWORDS` 중 하나 이상이 `repo_id`/`description`에 단어 경계 매칭되고, `blocked_keywords`에 걸리지 않으며, DB에 미등록(대소문자 무시)인 신규 레포에 한해 `source_track='trend'`, `priority='P1'`, `status='PENDING'`, `community_source='github_trending'`으로 최대 `limit`건만 등록한다.

### Track 2: 검증된 명작(Evergreen) 수집기 (매주 일요일 03:00 KST)
- **목적:** 예전부터 검증되었고 현재도 활발히 유지보수되는 핵심 오픈소스 및 실무 기획/설계 방법론 확보
- **GitHub Search API 쿼리 예시 (실행일 기준 동적 상대 기간 `TODAY - 180d` 적용):**
  - `topic:mcp-server stars:>1000 pushed:>{TODAY - 180d} archived:false`
  - `topic:llm-agent stars:>2000 pushed:>{TODAY - 180d} archived:false`
  - `(local-llm OR ollama OR vllm OR llama.cpp) stars:>2000 pushed:>{TODAY - 180d}`
  - `(embedded OR stm32 OR firmware) (ai OR llm OR mcp) stars:>1000 pushed:>{TODAY - 180d}`
  - `(spec-driven OR prd OR cursorrules OR claude-code OR architecture-decision-record) stars:>1000 pushed:>{TODAY - 180d} archived:false`
  - `(unity-mcp OR godot-mcp OR unreal-mcp OR gamedev) in:name,description stars:>1000 pushed:>{TODAY - 180d} archived:false`
- **보조 수집:** 유명 `awesome-*` 큐레이션 레포지토리의 README 링크를 아래 **Track 2b (2단계 고속 수확)** 규격으로 파싱하여 스타/커밋 기준 통과 시 적재.
- **쿼리별 균등 할당 (라운드로빈):** `EvergreenCollector.collect(limit)`는 각 도메인 쿼리에서 후보를 조회한 뒤 교차 중복을 제거하며 라운드로빈 순서로 `limit`건을 선발하여, 앞선 쿼리(`mcp-server`, `llm-agent`)가 뒤쪽 도메인(`embedded`, `spec-driven`, `gamedev`)을 굶기는(Starvation) 편향을 방지한다.
- **우선순위:** `P2`

#### Track 2b: Awesome 씨앗 리스트(Seed Lists) 동적 관리 및 2단계 고속 수확 사양
`awesome-*` 레포지토리 자체는 코드나 프롬프트 부품이 아닌 **외부 링크 모음집(목차)**이므로 AI 채점(`Decision 1`)이나 MCP 검색 결과에서 제외하고, 내부의 검증된 프로젝트를 발굴하는 **수집원(Seed List)**으로 분기(Routing)한다.

1. **초기 7대 기본 씨앗 리스트 및 유입 제어 (기본 `ON` 2개 / `OFF` 5개):**
   초기 카탈로그 과부하를 막기 위해 7개 씨앗을 기본 시딩하되 핵심 2개만 기본 활성화(`is_active = 1`)하고, 나머지 5개는 웹 콘솔 `/settings`에서 필요 시 `ON`으로 전환하거나 개별 수확한다.

   | 분야 | 저장소 (`repo_id`) | 기본 상태 | 연결 도메인 쿼리 키워드 |
   | :--- | :--- | :---: | :--- |
   | **MCP 서버** | `punkpeye/awesome-mcp-servers` | **ON** | `mcp`, `mcp-server` |
   | **코딩 에이전트/스킬** | `hesreallyhim/awesome-claude-code` | **ON** | `claude-code`, `agent`, `skill` |
   | **에이전트 스킬** | `ComposioHQ/awesome-claude-skills` | OFF | `claude`, `skill`, `mcp` |
   | **서브에이전트/룰** | `VoltAgent/awesome-claude-code-subagents` | OFF | `claude-code`, `subagent`, `prompt` |
   | **AI 코딩 룰셋** | `PatrickJS/awesome-cursorrules` | OFF | `cursorrules`, `rules`, `prompt` |
   | **게임 개발 (Godot)** | `Calinou/awesome-godot` | OFF | `godot`, `gamedev` |
   | **게임 개발 (Unity)** | `insthync/awesome-unity3d` | OFF | `unity`, `unity3d`, `gamedev` |

2. **설계 배경 (실측 근거 — 단건 순차 조회 금지):**
   - `punkpeye/awesome-mcp-servers` 단일 README에만 고유 GitHub 레포 링크가 **4,979개** 존재하며, 이 중 95% 이상은 스타 10~300개 미만의 소규모 실험 프로젝트다.
   - 4,979개 링크를 위에서부터 하루 3~5개씩 단건 REST API(`GET /repos/{owner}/{repo}`)로 순차 조회하면 전체 스캔에 3년 이상이 걸리고 API 할당량이 저스타 레포 조회에 낭비된다.

3. **2단계 고속 수확 알고리즘 (0토큰, API 1~2회 / 3초 완료):**
   - **1단계 — 초기 명작 수확 (역방향 교집합, Reverse Intersection):**
     1. 씨앗 레포의 `README.md` Raw 텍스트에서 `extract_awesome_github_repos()` 정규식으로 고유 `owner/repo` 집합($S_{\text{awesome}}$)을 0.1초 만에 추출한다.
     2. GitHub Search API(`per_page=100`, `sort=stars`, `stars:>={min_stars}`, `pushed:>={TODAY - 180d}`, `archived:false`)로 해당 씨앗 도메인의 고스타 레포 목록($S_{\text{high\_star}}$)을 단 1~2회 호출로 가져온다.
     3. Python 메모리에서 **교집합($S_{\text{awesome}} \cap S_{\text{high\_star}}$)**을 구하고, 이미 `parts_catalog`에 존재하는 레포는 0토큰으로 제외한 뒤 신규 검증 레포만 `PENDING (P2)` 큐에 적재한다(1회 수확 상한 `harvest_limit` 기본 10건).
     4. 동시에 추출된 전체 링크 집합($S_{\text{awesome}}$)을 해당 씨앗의 베이스라인 스냅샷(`snapshot_repos_json`)으로 DB에 저장한다.
   - **2단계 — 주기적 증분 수확 (스냅샷 차집합, Weekly Snapshot Diff):**
     1. 이후 주간 수확 시에는 현재 README 링크 집합에서 직전 스냅샷을 뺀 **차집합($\Delta = S_{\text{current}} \setminus S_{\text{snapshot}}$)**만 계산한다(주간 신규 PR 등재분은 보통 5~15개 이내).
     2. 신규 추가된 $\Delta$ 링크 중 `parts_catalog` 미등록 건에 대해서만 GitHub 메타데이터를 조회해 1차 게이트(`2,000★` / 특화 `1,000★`, `180일 이내 커밋`) 통과 시 `PENDING (P2)` 큐에 적재하고 스냅샷을 갱신한다.

4. **정기 배치(`gmp crawl`) 및 웹 콘솔(`/settings`) · 수동 URL 인입(Track 3) 연동:**
   - `gmp crawl --track all` 및 `gmp crawl --track seeds` 실행 시 `AwesomeSeedHarvester.harvest_active_seeds()`가 호출되어 활성 씨앗에서 검증된 레포를 정기 수확한다.
   - `/settings`에서 씨앗 리스트 목록 조회, `ON/OFF` 토글, 신규 `awesome-*` URL 추가, 씨앗별 `[즉시 수확]` 버튼을 제공한다.
   - Track 3 수동 URL 등록 시 3.1절 규칙에 의해 `awesome_link_list`로 판정된 레포는 부품 카탈로그에서 `SKIPPED`(`drop_reason = 'awesome_link_list'`)로 격리하되, 자동으로 씨앗 리스트에 등록하여 내부 검증 링크를 수확한다.

### Track 3: 수동 URL 인입구 및 자동 누락 진단기 (`Why Missed?`) (실시간)
- **목적:** 개발이나 SNS 탐색 중 직접 발견한 레포지토리를 즉시 분석(스타 수 제한 없음)함과 동시에, **"왜 이 프로젝트가 기존 자동 수집/필터 파이프라인에서 누락되었는가?"**를 0토큰으로 역추적하여 시스템의 오답노트(`missed_viral_logs`)에 기록한다.
- **입력 방식:** IDE MCP `add_manual_repo(url)` 툴, 텔레그램 봇 URL 전송(또는 `/why <url>`), 오라클 서버 경량 API 엔드포인트.
- **우선순위 및 강제 승격 규칙:** `P0` (최우선 즉시 처리). `source_track = 'manual'`(P0) 레포는 Stage 2/3 자동 탈락 게이트를 우회하여 기존 `SKIPPED` 레포라도 강제 승격(`ANALYZED`)하며, 무조건 3줄 요약·임베딩 생성·카탈로그 등록까지 완료한다.

#### Track 3 인입 시 0토큰 `Why Missed?` 자동 역추적 로직
수동 URL이 입력되면 AI 채점을 돌리기 직전에 Python 스크립트가 아래 2가지 케이스로 누락 원인을 0토큰 진단한다:
1. **Case A — DB에 이미 `SKIPPED` 상태로 기록이 남아 있는 경우 (수집은 됐으나 필터에서 탈락):**
   - `parts_catalog`의 `drop_stage`(`STAGE_2_STATIC` 또는 `STAGE_3_DECISION`)와 `drop_reason`(예: `is_valuable_prob(0.61) < 0.70`)을 즉시 조회하여 안내하고, `missed_viral_logs`에 **`STAGE_2_FALSE_NEGATIVE`** 또는 **`STAGE_3_FALSE_NEGATIVE`**로 기록한 뒤 P0 강제 분석으로 승격한다.
2. **Case B — DB에 아예 레코드가 없는 경우 (Track 1/2 수집 쿼리 자체에서 누락):**
   - GitHub API로 해당 레포의 메타데이터(`stars`, `created_at`, `pushed_at`, `topics`, `description`)를 가져와 현재 Track 1/2 조건과 0토큰 시뮬레이션 대조를 수행한다:
     - **`STAR_VELOCITY_SHORTFALL`**: 생성일 대비 스타 수가 Track 1/2 최소 기준(7일 100개, 30일 300개, 주간 500개)에 아직 도달하지 못한 초기 프로젝트인 경우.
     - **`KEYWORD_BLIND_SPOT`**: 스타와 최근 커밋 기준은 모두 통과했으나, 레포의 `topics` 및 `description`에 현재 등록된 수집 키워드가 하나도 없어 검색 쿼리에서 빠진 경우 → **해당 레포의 `topics`와 핵심 단어를 추출해 신규 키워드 후보로 오답노트에 기록.**
     - **`RECENT_VIRAL_TIMING`**: 모든 수집 조건을 충족하나 직전 정기 크롤링(02:00 KST) 이후에 조건을 돌파하여 단순히 다음 배치 대기 중이었던 경우.

---

## 3. 0토큰 전처리 및 팩트 기반 정량 채점 규칙 (Pure Python)
단순히 Google AI Studio 무료 할당량을 아끼는 것을 넘어, **LLM이 README 홍보 문구만 보고 환각(Hallucination)으로 점수를 잘못 매기는 문제를 차단**하기 위해 정량·구조·패턴 분석은 100% Python 코드로 수행한다.

### 3.1 1차 폐기(Drop), 중복 체크 및 외부 북마크(Awesome) 정밀 분리
아래 조건에 해당하면 `SKIPPED` 처리하고 AI API를 호출하지 않는다.
1. `archived == True`인 경우 *(주의: `is_template == True`는 실무 PRD/SDD·MCP 스타터 킷 등 템플릿 레포에서 널리 쓰이므로 일괄 폐기하지 않는다)*
2. `source_track != 'manual'`이고 `stars < min_stars` (`system_config`의 `gate.min_stars.default=2000`, 특화 분야 `gate.min_stars.niche=1000`)인 경우 0토큰 즉시 폐기(`below_min_stars`)
3. DB에 이미 존재하며 `last_commit_sha`가 동일하고, 마지막 분석 후 30일이 지나지 않은 경우
3. `README.md`가 없거나 정제 후 길이가 **200자 미만**인 경우 *(GitHub 공식 `/repos/{repo_id}/readme` API를 우선 조회해 `docs/README.md`·대소문자 변형을 자동 해소하며, `STAGE_2_STATIC` 탈락 시에도 `stars`/`forks`/`main_language` 기본 메타데이터는 DB에 보존한다)*
4. 코드 파일 및 프롬프트/기획 문서 파일이 전무한 빈 레포지토리
5. **순수 외부 링크 모음(Awesome 리스트) 정밀 필터링 (오탐 방지 규칙 적용):**
   - 레포 이름이 `awesome-`으로 시작하거나 README 내 링크 밀도가 높더라도, **'외부 타 레포지토리/도메인 링크(`https://github.com/타인/타레포`)'**와 **'레포 내부 파일 상대 경로 링크(`./specs/a.md`, `blob/main/prompts/b.md`)'**를 엄격히 구분한다.
   - **외부 타 레포 링크가 전체 줄 수 대비 0.6개/줄 이상이고 레포 내부에 자체 코드/프롬프트/기획 템플릿 파일이 없는 경우**에만 순수 북마크 모음집으로 판정해 Track 2의 시드 링크 추출기로 넘긴 뒤 본 분석에서는 `SKIPPED` 처리한다.
   - 반대로 **내부 상대 경로 링크(목차)가 많은 레포는 부품이 잘 모듈화된 고품질 기획·프롬프트·룰셋 레포이므로 절대 차단하지 않고 우선 보존**한다.
6. **영어·한국어 주력 점유율 게이트 (Language Dominance Gate, 0토큰):**
   - `source_track != 'manual'`인 레포의 `description`과 README 순수 본문(미닫힘 펜스 포함 코드 블록·인라인 코드·URL·HTML 태그 제거 후)에서 영어(`[A-Za-z]`) + 한국어(`[\uac00-\ud7af]`) 점유율이 **70% 미만**이면서 비타겟 외국어 문자(한자·가나·키릴·아랍 문자)가 최소 안전 기준(`description >= 10자` 또는 `README 본문 >= 50자`) 이상이면 AI 호출 전 `STAGE_2_STATIC`에서 즉시 `SKIPPED` (`non_en_ko_dominant`) 처리한다.
   - 글로벌 영문 프로젝트 상단의 `[简体中文]` / `[日本語]` 번역 링크 등은 최소 문자 수 안전장치(50자)로 오탐 없이 통과한다.
7. **0토큰 제외 키워드 게이트 (Blocked Keywords Gate):**
   - `source_track != 'manual'`인 레포의 `repo_id`, `description`, `topics`, README 본문에 활성화된 `blocked_keywords` 항목이 단어 경계(`(?<![A-Za-z0-9_]){kw}(?![A-Za-z0-9_])`, 대소문자 무관)로 매칭되면 AI 호출 전 `STAGE_2_STATIC`에서 `SKIPPED` (`blocked_keyword(<kw>)`) 처리한다. 단어 경계 적용으로 `"go"`가 `"google"`에 오탐 매칭되는 현상을 차단한다.

### 3.2 Git Trees API 기반 파일 구조 압축 (≤ 255개 제한 준수)
`Gemini Decision 1`의 `Choice` 질문(최대 255개 선택지)에 파일 경로를 그대로 넣기 위해, 레포를 Clone하지 않고 GitHub `Git Trees API`로 파일 목록만 받아 아래 규칙으로 필터링한다.

1. **제외 패턴 (Noise Removal):**
   - 디렉토리: `node_modules/`, `.git/`, `tests/`, `test/`, `__pycache__/`, `docs/images/`, `assets/`, `dist/`, `build/`, `vendor/`, `.github/` (단, `docs/` 내부의 기획·스펙·아키텍처 마크다운과 `.cursor/`, `.claude/` 등 AI 룰 디렉토리는 절대 제외하지 않음)
   - 확장자: `.png`, `.jpg`, `.gif`, `.svg`, `.ico`, `.lock`, `.pdf`, `.zip`, `.woff`, `.map`, `.min.js`
2. **우선 보존 대상 (Signal):**
   - 경로 또는 파일명에 아래 핵심 키워드 포함 시 최우선 보존:
     - **코드/에이전트/툴 신호:** `prompt`, `system`, `agent`, `tool`, `mcp`, `skill`, `core`, `server`, `cli`, `main`
     - **기획/설계/워크플로우 신호:** `spec`, `prd`, `plan`, `design`, `arch`, `workflow`, `template`, `rule`, `claude.md`, `agents.md`, `gemini.md`, `.cursorrules`
   - 허용 확장자: `.py`, `.ts`, `.js`, `.c`, `.cpp`, `.h`, `.go`, `.rs`, `.sh`, `.yaml`, `.yml`, `.json`, `.txt`, `.md`, `.mdc`, `.cursorrules`
3. **255개 초과 시 압축 규칙:**
   - 최상위 디렉토리 및 `src/`, `lib/`, `pkg/`, `prompts/`, `specs/`, `templates/`, `docs/`, `.cursor/`, `.claude/` 내부의 우선 보존 키워드 매칭 파일 최우선
   - 남은 항목 중 파일 크기(byte) 상위 순으로 정렬하여 **최대 250개**로 컷팅 (여유분 5개는 `NONE / 해당 없음` 등 선택지용)
   - **코드 슬롯 예약 (문서 쏠림 방지):** 컷팅 시 소스 코드 파일(`.py`, `.ts`, `.js`, `.c`, `.cpp`, `.h`, `.go`, `.rs`, `.sh`)에 전체 슬롯의 40%(100개)를 먼저 예약한다. 코드 후보는 얕은 경로 깊이 → 진입점 파일명(`main`, `lib`, `mod`, `index`, `server`, `cli`, `app`) → 파일 크기 순으로 고르고, 문서·룰 후보는 기존 신호 우선순위로 고른다. 코드 후보가 예약분보다 적으면 남는 슬롯은 문서에 돌려준다.
   - **반환 순서 인터리브:** AI 프롬프트는 후보 앞쪽 80개만 사용하므로, 반환 리스트는 코드 후보와 문서 후보를 번갈아 배치해 앞쪽 80개에 두 계열이 모두 포함되게 한다.
   - **언어 힌트:** 유형·분류 판정 프롬프트에 GitHub `main_language`를 함께 전달한다(`.claude/` 폴더만 보고 AI 코딩 도구로 오분류하는 것을 방지).
4. **소형 알짜 레포(후보 파일 ≤ 3개) 자동 경로 확정 (AI 파일 선택 질문 생략):**
   - 노이즈 제거 후 남은 유효 후보 파일이 **총 1~3개 이하**인 소형 프로젝트는 `Decision 1`에게 파일 선택 Choice 질문을 던지지 않고, Python이 확장자 및 경로 키워드에 따라 즉시 `core_code_paths`, `core_prompt_paths`, `core_spec_paths`로 자동 확정한다.
5. **초대형 모노레포 `truncated: true` 폴백:**
   - Git Trees API 응답이 `"truncated": true`를 반환할 경우, 비재귀 루트 트리 조회 후 핵심 디렉터리(`src/`, `lib/`, `pkg/`, `prompts/`, `specs/`, `templates/`, `docs/`, `.cursor/`, `.claude/`)만 1~2뎁스 선택적 조회하여 250개 후보를 구성한다.
6. **이전·이름 변경 저장소 리다이렉트 추종(301/302):**
   - GitHub API 조회 클라이언트에 `follow_redirects=True, max_redirects=5` 상한을 적용하고, 메타데이터 응답의 `full_name`을 정규화된 `canonical_repo_id`로 추출해 후속 Git Trees·README·매니페스트·`SKILL.md` 조회에 사용한다(기존 DB PK `repo_id`는 유지).

### 3.3 의존성 무게(Dependency Weight) 정적 추출
- 루트 디렉토리의 매니페스트 파일 1개만 Raw API로 조회:
  - Python: `pyproject.toml`, `requirements.txt`
  - Node/TS: `package.json`
  - Rust/Go/C++: `Cargo.toml`, `go.mod`, `CMakeLists.txt`
- **워크스페이스 모노레포 보강 조회:** 루트 매니페스트가 존재하지만 패키지가 0개이거나(`pnpm`/`cargo` 워크스페이스 루트는 `dependencies`가 비어 있음) 루트 매니페스트가 없는 경우에만, Git Trees에서 깊이 1~3의 하위 매니페스트(`apps/*/package.json` 등)를 경로·이름 순으로 **최대 3개** 추가 조회해 패키지를 합집합으로 집계한다. `node_modules/`, `vendor/`, `tests/`, `examples/`, `fixtures/`, `docs/` 등 노이즈 경로는 제외한다. 요약 문자열에는 `+ N workspace manifests`를 표기한다. 루트에 패키지가 1개 이상이면 추가 조회하지 않으며(기존 동작 유지), 샘플링(최대 3개)이므로 하위 패키지 전체를 센 값이 아니다.
- **순수 기획/설계/프롬프트 레포 예외 처리:** 매니페스트 파일이 존재하지 않고 마크다운/템플릿/룰 파일 위주로 구성된 레포지토리는 외부 런타임 의존성이 없으므로 `dependency_weight = 1` (초경량, `"0 packages (Pure Spec/Prompt/Workflow)"`)로 자동 부여한다.
- **자동 요약 생성:** 패키지 총 개수 및 무거운 의존성(`torch`, `tensorflow`, `cuda`, `playwright`, `docker`, `langchain`, `ray` 등) 포함 여부를 1~2줄 텍스트로 압축하여 AI 입력에 첨부하고, 정량 점수(`dependency_weight`: 1~5 등급)로도 함께 기록한다.

### 3.4 README 60~80% 정밀 다이어트 (문맥 희석 방지 및 토큰 절감)
LLM의 'Lost in the Middle(문맥 중간 희석)' 현상을 방지하고 채점 정확도를 높이기 위해 불필요한 노이즈를 정규식으로 제거한다.
1. **다국어 중복 섹션 제거:** 한 README 파일 내에 영어/중국어/일본어 등이 중복 작성된 경우, CJK(중국어/일본어) 비중이 높은 중복 문단 블록을 제거하고 영어 및 한국어 본문만 보존한다.
2. **시각·메타 노이즈 블록 도려내기:** 배지 이미지(`[![...]]`), 마크다운 이미지(`![alt](...)`, alt 텍스트 포함), HTML 레이아웃 태그(`<img>`, `<picture>`, `<table>`, `<div align="center">`), 텍스트 300자 이하의 HTML `<table>` 블록(내비게이션 카드 표: 태그만 지우면 `Start here / Hardware / Models` 같은 메뉴 단어가 첫 문단으로 남기 때문에 블록째 제거), Contributors(기여자 아바타 목록), Star History 차트, Changelog(버전별 단순 변경 이력), License 전문 섹션을 제거한다.
3. **핵심 문맥 보존 및 프롬프트 인젝션 방어:** 프로젝트 핵심 설명, 아키텍처 요약, 기능 목록, 설치/사용법(Quickstart), 벤치마크 위주로 **최대 2,500토큰(약 8,000~10,000자)** 이내로 압축한다. 공개 README에 악의적 지시문이 포함될 수 있으므로, AI 입력 전달 시 반드시 `<untrusted_readme>...</untrusted_readme>` 구분자로 샌드박싱하여 지시문 해석을 차단한다.

### 3.5 불리언 플래그 선(先)탐지 (Stage 2a) 및 유형별 팩트 점수 산출 (Stage 3b)
> **순환 의존성 방지 원칙:** `component_type`(`Code_Tool`, `MCP_Server`, `Prompt_Skill`, `Planning_Spec_Workflow`)은 다음 단계인 Stage 3a(`Decision 1` 또는 폴백)에서 확정된다. 따라서 **Stage 2a에서는 원시 정적 팩트(Raw Static Facts)만 추출**하고, **유형별 분기 수식 계산은 `component_type` 확정 직후 Stage 3b(`scorer/fact_scorer.py`)에서 실행**한다.

#### (1) Stage 2a: 불리언 플래그 선탐지 (Positive Short-circuit) 및 원시 정적 팩트 추출
Python 정규식과 파일 트리로 100% 확신할 수 있는 경우 즉시 `True`로 확정하고, **Python이 발견하지 못한 경우(`False`)에만 `Decision 1`의 README 문맥 판단 결과를 수용**하여 재현율(Recall) 구멍을 메운다.
- **`has_mcp_support = True` 즉시 확정 조건:**
  - `package.json`에 `@modelcontextprotocol/sdk` 포함, `pyproject.toml`/`requirements.txt`에 `mcp` 또는 `fastmcp` 포함, 또는 README에 `"mcpServers"` 설정 JSON 블록이 존재하는 경우.
- **`has_reusable_prompts = True` 즉시 확정 조건:**
  - Git Trees 경로에 `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.cursorrules`, `.cursor/rules/`, `prompts/` 디렉터리 내 `.md`/`.txt`/`.yaml` 파일이 존재하는 경우.
- **Stage 2a 추출 원시 정적 팩트(`StaticMetrics`):**
  - `pushed_days_ago`, `created_days_ago`, `stars`, `forks`, `open_issues_count`, `has_releases`, `dependency_weight`, `has_tests`, `has_ci`, `has_license`, `has_linter`, `structured_template_count`, `has_usage_guide_section`.

#### (2) Stage 3b: 7대 루브릭 중 3.5개 정량 지표의 Python 팩트 수식 (코드 vs 기획/프롬프트 분기)
Stage 3a에서 `component_type`이 확정된 직후, `scorer/fact_scorer.py`가 Stage 2a의 `StaticMetrics`를 입력받아 아래 3.5개 지표를 `1.00 ~ 5.00` 연속 점수로 산출한다.

1. **유지보수 (`score_maintenance`, 100% Python):**
   - **코드/MCP 부품 (`Code_Tool`, `MCP_Server`):** 최근 커밋 경과일(`pushed_at`: 14일 이내 5.0점, 30일 4.5점, 90일 3.5점, 180일 2.5점, 1년 초과 1.0점) 70% + 릴리즈/태그 존재 여부 및 이슈 관리 활성도 30% 합산.
   - **기획/설계/프롬프트 부품 (`Planning_Spec_Workflow`, `Prompt_Skill`):** 완성된 기획 템플릿이나 프롬프트는 잦은 코드 패치가 불필요하므로, 커밋 경과일 감점 폭을 절반으로 완화(180일 이내까지 4.0점 이상 유지)하여 명작 템플릿이 억울하게 감점되지 않도록 보호한다.
2. **인기도·검증도 (`score_trend`, 100% Python):**
   - 반짝 바이럴 편향을 막기 위해 일평균 속도 대신 **누적 스타 규모($\log_{10}(\max(1, \text{stars}))$, 60%)**와 **실사용 포크 규모/비율(40%)**을 결합하여 `1.00 ~ 5.00`을 산출한다(예: 1k→5k→20k+ 검증 프로젝트일수록 높은 점수).
3. **의존성 가벼움 (`score_lightness`, 100% Python):**
   - 3.3절의 `dependency_weight`(1~5 등급) 및 세부 패키지 수를 기반으로 $6.0 - \text{dependency\_weight}$ 연속 점수 산출.
   - 순수 기획/설계/스펙 템플릿 및 프롬프트 부품은 외부 런타임 의존성이 0이므로 자동으로 **`5.00` 만점**을 부여한다.
4. **기초 엔지니어링 퀄리티 (`score_quality`의 50% 비중, Python + AI 하이브리드):**
   - **코드/MCP 부품:** Git Trees 내 `tests/` 존재(+1.5), `.github/workflows/` CI 존재(+1.0), `LICENSE` 존재(+0.5), 타입/린터 설정(`pyproject.toml`, `ruff.toml`, `tsconfig.json`, `.eslintrc` 등) 존재(+1.0), 기본 1.0점을 합산해 기초 점수(`1.0 ~ 5.0`) 산출.
   - **기획/설계/프롬프트 부품:** 코드 테스트 폴더 대신 **구조화된 템플릿/예제 파일(`.md`, `.yaml`, `.cursorrules`)이 2개 이상 모듈화되어 있는지(+2.0)**, `LICENSE` 존재(+0.5), README 내 실제 적용 가이드/예시 섹션 존재(+1.5), 기본 1.0점으로 대체 산출한다.
   - 이후 `Decision 1`이 채점한 **'아키텍처 및 문서 완성도 점수(1~5점)'**와 `50% : 50%`로 평균하여 최종 `score_quality`를 확정한다.

---

#### (3) Stage 2a 스킬 호환성·보안 위생 0토큰 정적 진단 (`SkillEvaluator` Tier 1 영감)
- `SKILL.md`, `.claude-plugin/`, `.claude/skills/`, `.agents/skills/`, `.cursor/rules/`, `.cursorrules` 등이 감지된 스킬/룰셋 레포에 대해 외부 의존성 없이 0토큰으로 `skill_audit`을 산출한다.
  1. **Harness 호환성 체크:** `SKILL.md` YAML frontmatter(`name`, `description`) 파싱, `description` 1,024자 상한 검증, 표준 스캔 경로 기준 호환 에이전트(`claude-code`, `codex`, `opencode`, `cursor`, `antigravity`) 및 `.agents/skills` 미스캔 주의 경고 생성.
  2. **프롬프트 보안 위생 체크 (최대 32KB 상한 스캔):** 숨겨진 Unicode/BiDi 제어 문자(프롬프트 인젝션), 플레이스홀더를 제외한 실제 시크릿 패턴(`sk-`, `ghp_`, `github_pat_`, `AIza`, `AKIA`), 원격 쉘 파이프 실행(`curl ... | sh` / `wget ... | sh`) 탐지. 단, 결합 이모지(Emoji ZWJ Sequence) 내부에서 앞·뒤 문자가 모두 이모지 구성 문자(이모지 심볼, Variation Selector `U+FE0F`, 피부톤 수정자 `U+1F3FB`~`U+1F3FF`)인 `U+200D`(ZWJ)는 정상 이모지로 허용해 오탐을 방지한다. 일반 텍스트 인접·문자열 경계·연속 ZWJ 및 `U+200B/200C/200E/200F`, BiDi 제어 문자는 계속 고위험으로 탐지한다.
  3. **고위험 보안 경고 시 검토 플래그:** 숨겨진 Unicode/BiDi 또는 실제 시크릿이 감지되면 `needs_review = True`를 자동 활성화해 IDE 조립 전 사람 확인을 보장한다.

---

#### (4) 전체 부품 공통 0토큰 보안·신뢰 위생 및 반짝 유행(`ZOMBIE_HYPE`)·Semantic Drift 진단 (`collector/hygiene_scanner.py`)
500개 이상 축적된 카탈로그에서 반짝 유행 후 방치된 레포, 악성·인젝션 위험 레포, 대개편으로 설명이 낡아진 레포를 **Gemini API 0토큰**으로 판별한다. 모든 검사는 I/O 없는 순수 함수로 구현하며, 기존 `skill_audit_json` 컬럼을 공통 보안 감사 결과 저장소로 재활용한다.

1. **공통 보안·신뢰 위생 스캔 (`scan_security_hygiene`, 파일당 최대 100KB / 최대 5개 파일 상한):**
   - **`HIGH` 위험 (`repo_health = 'QUARANTINED'`, 검색·추출 즉시 차단):**
     - 숨겨진 Unicode/BiDi 제어 문자(정상 Emoji ZWJ 시퀀스 제외) 기반 프롬프트 인젝션 패턴.
     - 설치·실행 스크립트/스킬 문서 내 원격 쉘 파이프(`curl ... | sh` / `wget ... | bash`) + 난독화(`base64 -d`, `eval`) 조합.
     - `.env`, `~/.ssh`, 브라우저 쿠키·토큰 등 민감 자격증명을 외부 URL로 `POST`/`curl` 전송하는 패턴.
   - **`MEDIUM` 경고 (`hygiene_flags_json` 기록 + UI/MCP 배지 노출):**
     - `NO_LICENSE_BINARY`: 라이선스 부재(`has_license = False`)이면서 실행 바이너리(`.exe`, `.dll`, `.so`, `.bin`) 포함.
     - `LOW_ENGAGEMENT_RATIO`: `stars >= 500`인데 `forks / stars < 0.01`(봇 스타·바이럴 빈껍데기 의심).
2. **반짝 인기 후 사망(`ZOMBIE_HYPE`) 0토큰 판별:**
   - **발동 조건 (모두 충족 시 `ZOMBIE_HYPE` 플래그 부여):** `active_lifespan_days = (repo_pushed_at - repo_created_at) < 30` AND `pushed_days_ago > 180` AND 릴리스 없음(`has_releases = False`) AND `use_count == 0`.
   - **비코드 차별 금지 가드:** `component_type in {'Prompt_Skill', 'Planning_Spec_Workflow'}`는 완성 후 커밋이 적은 것이 정상이므로 **`ZOMBIE_HYPE` 및 `pushed_days > 365` 기반 `STALE` 판정에서 명시적으로 제외**한다.
3. **Semantic Drift 0토큰 판별 (`detect_semantic_drift` → `needs_reanalysis = 1`):**
   - 아래 4개 조건 중 1개라도 충족하면 AI 재분석 대상으로 예약한다(실제 호출은 일일 여유 무료 할당량으로만 점진 처리).
     1. **README 급변:** `readme_sha256` 해시가 변경되고 본문 길이가 ±25% 이상 변화.
     2. **핵심 경로 소실:** 기존 `core_code_paths` / `core_prompt_paths` / `core_spec_paths` 중 1개 이상이 최신 Git Tree에서 사라짐(또는 `fetch_part_code`에서 `HEAD` 404 → `last_commit_sha` 폴백 발생).
     3. **역할 변화:** 기존에 없던 MCP/Skill/Prompt 핵심 시그니처(`SKILL.md`, `.cursorrules`, `mcp` 매니페스트 등) 신규 등장.
     4. **인기도 급변:** `stars_at_analysis >= 50`이고 현재 `stars >= stars_at_analysis * 2`.
4. **상태 전이 2D Truth Table (`is_protected` × 신호 우선순위):**
   - 보호 여부: `is_protected = (is_favorite == 1) OR (adoption_status == 'ADOPTED') OR (use_count > 0)`.
   - 단순 `if` 조기 반환으로 상태가 덮어씌워지는 것을 막기 위해 아래 우선순위의 상호 배타 진리표를 따른다.

| 우선순위 | 감지 신호 | 일반 레포 (`is_protected = False`) | 보호 레포 (`is_protected = True`) |
| :---: | :--- | :--- | :--- |
| 1 | 사용자 명시적 `KEEP` / 격리 해제 | 수동 승인 유지 (보안 `HIGH` 재발 시만 재격리) | 동일 |
| 2 | 보안 `HIGH` 위험 | `QUARANTINED` (검색·추출 즉시 차단) | `QUARANTINED` + `needs_review = 1` (최우선 경고) |
| 3 | GitHub `404` (삭제/비공개) | `SUNSET` (무인 자동 퇴출) | `STALE` + `needs_review = 1` + `health_reason='http_404'` (대체품 추천) |
| 4 | GitHub `archived: true` | `ARCHIVED` (기본 검색 제외) | `ARCHIVED` + `needs_review = 1` (대체품 추천) |
| 5 | `user_dropped` (`broken`/`security_risk`) | `SUNSET` (또는 `QUARANTINED`) | `SUNSET` (사용자 명시적 포기) |
| 6 | 생성 `< 30일` (신생 트렌드) | `PROBATION` (검색 포함 + 배지 + `-0.12` 감점) | `ACTIVE` (이미 채택/즐겨찾기함) |
| 7 | `metadata_refreshed_at > 90일` or `pushed_days > 365`(코드만) | `STALE` (검색 포함 + 배지 + `-0.10` 감점) | `STALE` (배지 표시, 감점 완화) |
| 8 | 그 외 정상 | `ACTIVE` | `ACTIVE` |

---

## 4. 전처리 모듈화 및 성능 평가(Benchmark) 규격

전처리 로직(`collector/preprocessor.py`)은 I/O가 없는 독립 순수 함수 단위로 모듈화하여 알고리즘 변경 시 회귀와 성능을 즉시 계측한다.

- **세부 모듈 함수 분리:**
  - `filter_awesome_bookmark`: 외부 링크 밀도 vs 내부 상대 경로 목차 판별
  - `compress_file_tree`: 노이즈 제거 및 ≤250개 핵심 경로 압축
  - `diet_readme`: 다국어 중복·배지·HTML 제거 및 토큰 압축
  - `extract_dependency_weight`: 매니페스트 파싱 및 의존성 등급 산출
  - `detect_static_flags`: `has_mcp_support`, `has_reusable_prompts` 및 `StaticMetrics` 추출
- **성능 평가 명령 및 기준 (`gmp eval --module preprocessor`):**
  - **평가 데이터셋:** 코드, MCP 서버, 기획/설계 템플릿, Awesome 북마크, 다국어(중/일/영) README가 혼합된 Golden Fixture 세트.
  - **핵심 평가 지표:**
    1. README 토큰 압축률 (목표: `>= 60%`)
    2. 핵심 기술 키워드/설치 명령 보존율 (Signal Retention, 목표: `>= 95%`)
    3. 내부 상대 경로 목차를 가진 기획·프롬프트 레포의 Awesome 오탐률 (목표: `0%`)
    4. 레포지토리당 전처리 CPU 지연시간 (`ms/repo`)
