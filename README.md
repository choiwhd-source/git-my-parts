# git-my-parts (GitMyParts)

<p align="center">
  <strong>English</strong> | <a href="README.ko.md">한국어</a>
</p>

A personal component catalog system that automatically collects and scores GitHub open-source code, prompts, skills, and planning/design templates, and lets you search, extract, and assemble them from any project via **MCP (Model Context Protocol)**.

---

## 1. Core Architecture Overview

1. **3-Track Collection (`Track 1~3`):** Collects trending, evergreen, and manually submitted repositories within the last 180 days using verified star thresholds (`default ≥ 2,000★`, `specialized ≥ 1,000★`)
2. **Zero-Token Preprocessing + Gemini Qualitative Scoring:** Python computes Git Trees compression, README diet, dependency weight, and 3.5 fact metrics at zero LLM tokens, while `gemini-decision-1` + a 4-tier fallback chain handles practical value, taxonomy, and 3.5 qualitative rubric metrics
3. **Single-SQLite Hybrid Search:** `WAL` mode + `FTS5` (BM25 keyword) + `gemini-embedding-001` Float32 vectors + 7-dimension rubric + real-usage ratings (`ADOPTED` boost / `DROPPED` penalty)
4. **Remote Streamable HTTP MCP & Web Admin Console:** Runs 24/7 on an Oracle Cloud 1GB VPS, connects to external project IDEs via `/mcp/`, and provides a `/trends` feed combining daily/weekly/monthly GitHub Trending with catalog matching and interest-topic filtering

---

## 2. Connecting Remote MCP from Other Projects / IDEs

When the server is running (`https://<hostname>.<tailnet>.ts.net`), you can search the catalog and extract code or skills **from any project** with the configuration below.

> [!IMPORTANT]
> Replace `https://<hostname>.<tailnet>.ts.net` with your `tailscale serve` HTTPS URL (or use `http://127.0.0.1:8765/mcp/` over a local/SSH tunnel), and replace `<GMP_MCP_BEARER_TOKEN>` with the token configured in your server `.env`.
> For remote VPS deployments, avoid plain HTTP on a public IP—bind the server to `127.0.0.1:8765` and expose HTTPS via `tailscale serve` (see [ORACLE_VPS_SETUP.md](deploy/ORACLE_VPS_SETUP.md)).

### A. Antigravity (Global `~/.gemini/config/mcp_config.json`)
Registering it in the global config enables it automatically across all projects.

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

### B. Cursor (`.cursor/mcp.json` or Global MCP Settings)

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

### D. Local Stdio Connection (Using a Local DB Without a Remote Server)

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

## 3. MCP Tools (4 Tools)

| Tool Name | Purpose | Key Inputs |
| :--- | :--- | :--- |
| `search_parts` | Hybrid search combining keyword + vector + rubric + personal ratings | `query`, `component_type`, `only_mcp`, `only_prompts`, `sort_by`, `limit` |
| `fetch_part_code` | Smart-sliced extraction of core code/skill/spec files (auto-increments `use_count`) | `repo_id`, `target_type` (`code`/`prompt`/`spec`/`all`), `mode` (`smart`/`full`) |
| `add_manual_repo` | Manual P0 registration of a GitHub URL + zero-token `Why Missed?` diagnostics | `url`, `analyze_now` |
| `record_part_review` | Record satisfaction (1–5★), adoption status, and notes after real-world use | `repo_id`, `satisfaction`, `adoption_status`, `project_name`, `review_note` |

### Practical Usage Examples (In Another Project's Chat)
- *"Use `search_parts` to find verified open-source components for Unity MCP."*
- *"Fetch the core skill/code files of `CoplayDev/unity-mcp` with `fetch_part_code` and adapt them to our project."*
- *"That repository worked great. Record a 5-star (`ADOPTED`) review with `record_part_review`."*

---

## 4. 3-Line Snippet for Project Rules (`GEMINI.md` / `AGENTS.md`)

Add the snippet below to another project's `GEMINI.md` or `AGENTS.md` so the agent checks the `git-my-parts` catalog before reinventing the wheel.

```markdown
## Check External Open-Source Parts / Skills First
- Before implementing new architectures, agent skills, MCPs, or utilities, search `git-my-parts` MCP (`search_parts`) for verified components and use `fetch_part_code` to inspect and adapt suitable ones.
- After applying a component in practice, record adoption status and satisfaction via `record_part_review`.
```

---

## 5. Local Execution & CLI Commands

```bash
# Install dependencies
uv sync

# Start integrated Web Console + remote /mcp server (default port 8765)
uv run gmp serve --host 127.0.0.1 --port 8765

# Run track collection and heal PENDING queue / provisional scores
uv run gmp crawl --track all --limit 20
uv run gmp heal --pending-limit 20

# Analyze a single GitHub URL immediately
uv run gmp analyze https://github.com/owner/repo

# Monthly self-audit (zero-token SQL diagnostics / omit --no-ai for Gemini Flash advice)
uv run gmp audit --no-ai

# Per-module evaluation benchmark & full test suite
uv run gmp eval --module all
uv run pytest -q
```

---

## 6. Design Docs & Deployment Guide

- [00_MASTER_PLAN.md](docs/00_MASTER_PLAN.md) — Overall architecture & master plan
- [01_COLLECTOR_AND_PREPROCESSOR_SPEC.md](docs/01_COLLECTOR_AND_PREPROCESSOR_SPEC.md) — 3-Track collection & zero-token preprocessing spec
- [02_AI_SCORING_AND_FALLBACK_DESIGN.md](docs/02_AI_SCORING_AND_FALLBACK_DESIGN.md) — `gemini-decision-1` qualitative scoring, 4-tier fallback & Self-Audit
- [03_STORAGE_AND_HYBRID_SEARCH_SPEC.md](docs/03_STORAGE_AND_HYBRID_SEARCH_SPEC.md) — SQLite DDL, 3-stage hybrid search & deduplication grouping
- [04_MCP_SERVER_AND_EXTRACTOR_ARCH.md](docs/04_MCP_SERVER_AND_EXTRACTOR_ARCH.md) — FastMCP tools, smart slicing & web console architecture
- [ORACLE_VPS_SETUP.md](deploy/ORACLE_VPS_SETUP.md) — Oracle Cloud Always Free (1GB RAM) `systemd` unattended operations guide
