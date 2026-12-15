"""Live tests against the real services. Run with: pytest -m live (needs DATA_GO_KR_KEY).

They do not download a whole KCI snapshot; search_kci is tested only when a year is already cached."""

import os

import pytest

from korea_scholar_mcp import server as S

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DATA_GO_KR_KEY"), reason="DATA_GO_KR_KEY not set")]


def test_status_reaches_both_services():
    out = S.source_status()
    assert "KCI service: reachable" in out and "PRISM service: reachable" in out


def test_kci_snapshots_and_first_page():
    snaps = S.kci_remote_snapshots(refresh=True)
    assert snaps and snaps[0]["pub_year"] >= 2025
    rows, total = S._kci_page(snaps[0]["id"], 1, 5)
    assert total > 50_000 and len(rows) == 5
    assert all(int(r["발행년"]) == snaps[0]["pub_year"] for r in rows)


def test_prism_year_has_no_duplicates_and_detail_works():
    out = S.search_policy_research("", "2024-01-01", "2024-12-31", limit=1)
    assert "duplicate" not in out and "Cut short" not in out
    rid = out.split("\n1. ", 1)[1].split(" |", 1)[0]
    d = S.policy_research_detail(rid)
    assert d.startswith(rid) and "commissioned by" in d


def test_prism_unknown_id():
    assert S.policy_research_detail("0000000-000000000").startswith("No study with id")


@pytest.mark.skipif(not S.kci_local_snapshots(), reason="no KCI year cached")
def test_kci_search_on_cache():
    out = S.search_kci("drosophila", field="title", limit=1)
    assert "matching paper" in out
