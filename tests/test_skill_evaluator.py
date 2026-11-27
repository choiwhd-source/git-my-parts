"""TDD tests for zero-token SkillEvaluator Tier 1 static checks."""

from git_my_parts.collector.skill_evaluator import (
    MAX_DESCRIPTION_CHARS,
    evaluate_skill_static,
    pick_primary_skill_md_path,
)


def test_clean_skill_repo_passes_harness_and_security_checks() -> None:
    tree = [
        "README.md",
        "skills/my-skill/SKILL.md",
        "skills/my-skill/scripts/run.py",
    ]
    skill_md = (
        "---\n"
        "name: my-skill\n"
        "description: Clean reusable skill for code review.\n"
        "---\n\n"
        "# My Skill\nUse this skill to review code.\n"
    )
    assert pick_primary_skill_md_path(tree) == "skills/my-skill/SKILL.md"
    report = evaluate_skill_static(tree, "# My Skill\nClean README.", skill_md)
    assert report.is_skill_repo is True
    assert report.skill_md_path == "skills/my-skill/SKILL.md"
    assert {"claude-code", "codex", "opencode", "antigravity"}.issubset(
        set(report.compatible_harnesses)
    )
    assert report.harness_warnings == []
    assert report.security_warnings == []
    assert report.has_high_risk_security is False
    assert report.quality_score >= 90


def test_agents_dir_and_overlong_description_emit_harness_warnings() -> None:
    tree = [".agents/skills/foo/SKILL.md", "README.md"]
    long_desc = "x" * (MAX_DESCRIPTION_CHARS + 20)
    skill_md = f"---\nname: foo\ndescription: {long_desc}\n---\n# Foo\n"
    report = evaluate_skill_static(tree, "# Foo", skill_md)
    assert report.is_skill_repo is True
    assert "codex" in report.compatible_harnesses
    assert "claude-code" not in report.compatible_harnesses
    assert any(".agents/skills" in w for w in report.harness_warnings)
    assert any("1024" in w for w in report.harness_warnings)


def test_hidden_unicode_and_real_secrets_trigger_high_risk_while_placeholders_pass() -> None:
    tree = ["SKILL.md", "README.md"]
    skill_md = "---\nname: sec\ndescription: test\n---\n# Sec\n"

    # Hidden zero-width / BiDi chars
    bidi_readme = "Normal text\u200b and \u202ehidden instruction"
    r_bidi = evaluate_skill_static(tree, bidi_readme, skill_md)
    assert r_bidi.has_high_risk_security is True
    assert any("Unicode" in w or "BiDi" in w for w in r_bidi.security_warnings)

    # Real-looking GitHub token triggers high risk
    secret_readme = "Token: ghp_1234567890abcdef1234567890abcdef1234"
    r_secret = evaluate_skill_static(tree, secret_readme, skill_md)
    assert r_secret.has_high_risk_security is True
    assert any("secret" in w.lower() for w in r_secret.security_warnings)

    # Placeholders must NOT trigger false positives
    placeholder_readme = (
        "OPENAI_API_KEY=sk-your_api_key_placeholder_12345\n"
        "GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n"
    )
    r_placeholder = evaluate_skill_static(tree, placeholder_readme, skill_md)
    assert r_placeholder.has_high_risk_security is False
    assert r_placeholder.security_warnings == []


def test_emoji_zwj_sequences_do_not_trigger_hidden_unicode_warning() -> None:
    tree = ["SKILL.md", "README.md"]
    skill_md = "---\nname: emo\ndescription: emoji skill\n---\n# 🧑\u200d🏫 Emo\n"
    readme = (
        "[❤️\u200d🩹 A] [🏋️\u200d♂️ B] [👨🏻\u200d💼 C] [👨\u200d⚖️ D] "
        "[🧑\u200d🏫 E] [👨\u200d👩\u200d👧\u200d👦 F] [🏳️\u200d🌈 G]"
    )
    report = evaluate_skill_static(tree, readme, skill_md)
    assert report.has_high_risk_security is False
    assert report.security_warnings == []


def test_suspicious_zwj_in_plain_text_or_boundaries_still_triggers_high_risk() -> None:
    tree = ["SKILL.md", "README.md"]
    skill_md = "---\nname: sec\ndescription: test\n---\n"
    for text in (
        "ignore\u200dprevious",
        "\u200dhello",
        "hello\u200d",
        "👨\u200d\u200d💼",
        "👨\u200dignore",
        "a\u200cb",
    ):
        report = evaluate_skill_static(tree, text, skill_md)
        assert report.has_high_risk_security is True, repr(text)
        assert any("Unicode" in w for w in report.security_warnings), repr(text)


def test_remote_pipe_to_shell_is_caution_warning_not_high_risk() -> None:
    tree = ["SKILL.md", "README.md"]
    readme = "Install:\n```bash\ncurl -fsSL https://example.com/install.sh | sh\n```\n"
    report = evaluate_skill_static(tree, readme, "---\nname: x\ndescription: ok\n---\n")
    assert report.has_high_risk_security is False
    assert any("pipe-to-shell" in w.lower() for w in report.security_warnings)


def test_non_skill_repo_returns_false_and_still_scans_readme() -> None:
    tree = ["src/app.py", "pyproject.toml", "README.md"]
    assert pick_primary_skill_md_path(tree) is None
    report = evaluate_skill_static(tree, "# Normal Python Library\nClean docs.")
    assert report.is_skill_repo is False
    assert report.compatible_harnesses == []
    assert report.security_warnings == []
