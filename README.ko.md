# git-my-parts (GitMyParts)

<p align="center">
  <a href="README.md">English</a> | <strong>한국어</strong>
</p>

GitHub 오픈소스 코드·프롬프트·스킬·기획/설계 템플릿을 자동 수집·정밀 채점하고, 어떤 프로젝트에서든 **MCP(Model Context Protocol)**로 즉시 검색·추출해 조립할 수 있는 개인 부품 카탈로그 시스템입니다.

---

## 1. 핵심 아키텍처 요약

1. **3-Track 수집 (`Track 1~3`):** 최근 180일 이내 검증된 스타 기준(`기본 ≥ 2,000★`, `특화 ≥ 1,000★`) 트렌드·명작(에버그린)·수동 URL 저장소 수집
2. **0토큰 전처리 + Gemini 정성 채점:** Git Trees 압축, README 다이어트, 의존성 무게·팩트 지표(3.5개)는 Python이 0토큰으로 계산하고, 실무 가치·분류·정성 루브릭(3.5개)은 `gemini-decision-1` + 4단계 폴백 체인이 처리
3. **단일 SQLite 하이브리드 검색:** `WAL` 모드 + `FTS5`(BM25 키워드) + `gemini-embedding-001` Float32 벡터 + 7대 루브릭 + 실사용 평점(`ADOPTED` 가산 / `DROPPED` 감산)
4. **원격 Streamable HTTP MCP & 웹 관리 콘솔:** Oracle Cloud 1GB VPS에서 상시 운영하며, 외부 프로젝트 IDE에서 `/mcp/`로 즉시 연결하고 `/trends` 페이지에서 GitHub 일간·주간·월간 Trending과 내 카탈로그 매칭·관심 주제 필터 피드를 제공

---

## 2. 다른 프로젝트 / IDE에 원격 MCP 연결하기

서버가 실행 중(`https://<hostname>.<tailnet>.ts.net`)이라면, 아래 설정만으로 **어느 프로젝트에서든** 카탈로그 검색과 코드·스킬 추출을 바로 사용할 수 있습니다.

> [!IMPORTANT]
> `https://<hostname>.<tailnet>.ts.net`에는 `tailscale serve` HTTPS 주소를(로컬 또는 SSH 터널링 시 `http://127.0.0.1:8765/mcp/`), `<GMP_MCP_BEARER_TOKEN>`에는 서버 `.env`에 설정된 토큰을 입력하세요.
> 원격 VPS에서는 공인 IP 평문 HTTP 접속 대신 `127.0.0.1:8765` 바인딩 + `tailscale serve` 자동 HTTPS 사용을 권장합니다([ORACLE_VPS_SETUP.md](deploy/ORACLE_VPS_SETUP.md) 참고).

### A. Antigravity (`[글로벌 최상위 / Global]` `~/.gemini/config/mcp_config.json`)
전역 설정에 등록해 두면 모든 프로젝트에서 자동으로 활성화됩니다.

```json
{
  "mcpServers": {
    "git-my-parts": {
      "url": "https://<hostname>.<tailnet>.ts.net/mcp/",
      "headers": {
        "Authorization": "Bearer <GMP_MCP_BEARER_TOKEN>"
      }
    }
  }
}
```

### B. Cursor (`.cursor/mcp.json` 또는 전역 MCP 설정)

```json
{
  "mcpServers": {
    "git-my-parts": {
      "url": "https://<hostname>.<tailnet>.ts.net/mcp/",
      "headers": {
        "Authorization": "Bearer <GMP_MCP_BEARER_TOKEN>"
      }
    }
  }
}
```

### C. Claude Code CLI

```bash
claude mcp add --transport http git-my-parts https://<hostname>.<tailnet>.ts.net/mcp/ \
  --header "Authorization: Bearer <GMP_MCP_BEARER_TOKEN>"
```

### D. 로컬 Stdio 연결 (원격 서버 없이 로컬 DB만 쓸 때)

```json
{
  "mcpServers": {
    "git-my-parts": {
      "command": "uv",
      "args": ["--directory", "/path/to/git-my-parts", "run", "gmp-mcp"]
    }
  }
}
```

---

## 3. 제공 MCP 툴 4종

| 툴 이름 | 용도 | 주요 입력 |
| :--- | :--- | :--- |
| `search_parts` | 키워드+벡터+루브릭+내 평점 하이브리드 검색 | `query`, `component_type`, `only_mcp`, `only_prompts`, `sort_by`, `limit` |
| `fetch_part_code` | 핵심 코드·스킬·스펙 파일 스마트 슬라이싱 추출 (자동 `use_count` 기록) | `repo_id`, `target_type` (`code`/`prompt`/`spec`/`all`), `mode` (`smart`/`full`) |
| `add_manual_repo` | 새 GitHub URL P0 수동 등록 + 0토큰 `Why Missed?` 누락 원인 진단 | `url`, `analyze_now` |
| `record_part_review` | 실제 프로젝트 적용 후 만족도(1~5★)·채택 상태·메모 기록 | `repo_id`, `satisfaction`, `adoption_status`, `project_name`, `review_note` |

### 실전 활용 예시 (다른 프로젝트 대화창에서)
- *"Unity MCP 관련 검증된 오픈소스 부품 `search_parts`로 찾아줘."*
- *"방금 찾은 `CoplayDev/unity-mcp`의 핵심 스킬/코드 파일을 `fetch_part_code`로 가져와서 우리 프로젝트에 맞게 적용해줘."*
- *"이 저장소 써보니 아주 좋았어. `record_part_review`로 별점 5점(`ADOPTED`) 기록해줘."*

---

## 4. 다른 프로젝트 규칙(`GEMINI.md` / `AGENTS.md`)용 3줄 스니펫

다른 프로젝트의 `[프로젝트 전용 / Project-Local] GEMINI.md` 등에 아래 문구를 넣어두면 에이전트가 바퀴를 새로 발명하기 전에 먼저 `git-my-parts` 카탈로그를 조회합니다.

```markdown
## 외부 오픈소스 부품/스킬 우선 조회
- 새로운 아키텍처·에이전트 스킬·MCP·유틸리티를 구현하기 전 `git-my-parts` MCP(`search_parts`)로 검증된 기존 부품을 먼저 검색하고, 적합한 부품이 있으면 `fetch_part_code`로 참고·조립한다.
- 실무에 적용한 부품은 작업 완료 후 `record_part_review`로 채택 여부와 만족도를 기록한다.
```

---

## 5. 로컬 실행 및 CLI 명령어

```bash
# 의존성 설치
uv sync

# 웹 콘솔 + 원격 /mcp 통합 서버 실행 (기본 8765 포트)
uv run gmp serve --host 127.0.0.1 --port 8765

# 트랙별 수집 및 PENDING 큐 / 임시 점수 보정
uv run gmp crawl --track all --limit 20
uv run gmp heal --pending-limit 20

# 단일 GitHub URL 즉시 분석
uv run gmp analyze https://github.com/owner/repo

# 월간 자가 감사 (0토큰 SQL 진단 / --no-ai 생략 시 Gemini Flash 자문 포함)
uv run gmp audit --no-ai

# 모듈별 성능 벤치마크 & 전체 테스트
uv run gmp eval --module all
uv run pytest -q
```

---

## 6. 상세 설계 문서 및 배포 가이드

- [00_MASTER_PLAN.md](docs/00_MASTER_PLAN.md) — 전체 아키텍처 및 마스터 플랜
- [01_COLLECTOR_AND_PREPROCESSOR_SPEC.md](docs/01_COLLECTOR_AND_PREPROCESSOR_SPEC.md) — 3-Track 수집 & 0토큰 전처리 사양
- [02_AI_SCORING_AND_FALLBACK_DESIGN.md](docs/02_AI_SCORING_AND_FALLBACK_DESIGN.md) — `gemini-decision-1` 정성 채점, 4단계 폴백 & Self-Audit
- [03_STORAGE_AND_HYBRID_SEARCH_SPEC.md](docs/03_STORAGE_AND_HYBRID_SEARCH_SPEC.md) — SQLite DDL, 3단 하이브리드 검색 & 중복 그룹핑
- [04_MCP_SERVER_AND_EXTRACTOR_ARCH.md](docs/04_MCP_SERVER_AND_EXTRACTOR_ARCH.md) — FastMCP 툴, 스마트 슬라이싱 & 웹 콘솔 아키텍처
- [ORACLE_VPS_SETUP.md](deploy/ORACLE_VPS_SETUP.md) — Oracle Cloud Always Free (1GB RAM) `systemd` 무인 운영 가이드
