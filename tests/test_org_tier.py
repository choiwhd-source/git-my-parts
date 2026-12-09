import pytest

from git_my_parts.models import (
    classify_org_tier,
    get_official_brand_owners,
    normalize_official_brand,
)

MISSING_OFFICIAL_OWNERS = {
    "google-antigravity": "Google",
    "google-research": "Google",
    "googleanalytics": "Google",
    "googlechrome": "Google",
    "googleworkspace": "Google",
    "android": "Google",
    "flutter": "Google",
    "strands-agents": "AWS",
    "ai-dynamo": "NVIDIA",
    "vercel-labs": "Vercel",
    "tencent": "Tencent",
    "volcengine": "ByteDance",
    "paddlepaddle": "Baidu",
    "modelscope": "Alibaba",
    "ibm": "IBM",
    "jetbrains": "JetBrains",
    "mozilla": "Mozilla",
}


@pytest.mark.parametrize(("owner", "brand"), sorted(MISSING_OFFICIAL_OWNERS.items()))
def test_official_owner_is_enterprise_official_case_insensitive(owner: str, brand: str) -> None:
    for repo_id in (f"{owner}/repo", f"{owner.upper()}/repo"):
        assert classify_org_tier(repo_id) == ("ENTERPRISE_OFFICIAL", brand)


def test_google_brand_covers_all_google_owners() -> None:
    owners = get_official_brand_owners(normalize_official_brand("google"))
    assert {"google-antigravity", "googlechrome", "android", "flutter"} <= set(owners)


def test_openhands_renamed_org_is_verified_team() -> None:
    assert classify_org_tier("OpenHands/OpenHands") == ("VERIFIED_TEAM", "OpenHands")
