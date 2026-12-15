"""Offline tests: requests.get is replaced by fakes, the cache lives in a temporary directory."""

import json
import os
import unicodedata

import pytest
import requests

from korea_scholar_mcp import server as S

KEY = "SECRETKEY123+/="
SNAP = "uddi:06580a14-45ce-4104-93fe-8ec85d9aeb9b"
SNAP_OLD = "uddi:9cdf9a0d-6563-4dfe-9957-ecbe798c53e6"


class Resp:
    def __init__(self, js=None, status=200, text=None):
        self._js, self.status_code = js, status
        self.text = text if text is not None else ("" if js is None else json.dumps(js, ensure_ascii=False))
        self.content = self.text.encode()

    def json(self):
        if self._js is None:
            raise ValueError("no json")
        return self._js


SPEC = {"paths": {
    f"/15083283/v1/{SNAP}": {"get": {"summary": "한국연구재단_KCI논문정보_20260915"}},
    f"/15083283/v1/{SNAP_OLD}": {"get": {"summary": "한국연구재단_KCI논문정보_20250825"}},
    "/15083283/v1/something-else": {"get": {"summary": "x"}},
}}


def paper(i, title="초파리 장 연구", year=2025, author="홍길동", coauthors="김철수;이영희", kw="초파리, 장"):
    return {"논문명(국문)": title, "논문명(영어)": f"Fly gut study {i}", "논문명(외국어)": f"Fly gut study {i}",
            "저자": author, "공동저자": coauthors, "학술지명(국문)": "한국곤충학회지", "발행기관명(국문)": "한국곤충학회",
            "발행년": year, "권": 1, "호": 2, "시작페이지": 3, "끝페이지": 9, "주제분야": "자연과학 > 생물학",
            "키워드(국문)": kw, "키워드(영문)": "Drosophila", "등재구분": "KCI등재", "국제표준연속간행물": "1234"}


def kci_page(rows, total):
    return Resp({"currentCount": len(rows), "data": rows, "matchCount": total, "page": 1,
                 "perPage": len(rows), "totalCount": total})


def study(i, name="유전자검사 가이드라인 연구", organ="보건복지부"):
    return {"research_id": f"1351000-2024{i:05d}", "research_name": name, "organ_name": organ,
            "researcher_name": "연구자", "biz_name": "보건", "research_organName": "(주)연구소",
            "research_date": "2024-07-09", "issued_year": "2024", "report_open_yn": "공개",
            "charge_person_department": ""}


def plist(rows, total, page=1):
    return Resp({"resultCode": "0", "resultMsg": "NORMAL_SERVICE", "totalCount": total, "pageNo": page,
                 "numOfRows": 1000, "research": rows})


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_GO_KR_KEY", KEY)
    monkeypatch.setenv("KOREA_SCHOLAR_CACHE_DIR", str(tmp_path / "cache"))
    S._spec_memo.clear()


def route(monkeypatch, handler):
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append((url, dict(params or {}), dict(headers or {})))
        out = handler(url, dict(params or {}))
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(S.requests, "get", get)
    return calls


def kci_handler(pages, total, spec=SPEC):
    def h(url, params):
        if url.startswith(S.KCI_SPEC.split("?")[0]):
            return Resp(spec)
        if url.startswith(S.KCI_BASE):
            return kci_page(pages[params["page"] - 1] if params["page"] <= len(pages) else [], total)
        raise AssertionError(url)
    return h


# ------------------------------------------------------------------ key and redaction

def test_redact_covers_encoded_forms():
    from urllib.parse import quote, quote_plus
    for form in (KEY, quote(KEY, safe=""), quote_plus(KEY), quote(KEY, safe="").lower(),
                 quote(quote(KEY, safe=""), safe="")):
        assert "SECRET" not in S._redact(f"https://x/?serviceKey={form}&a=1 {form}")
    assert S._redact("Authorization: Infuser abc") == "Authorization: Infuser ***"


def test_encoded_key_is_decoded(monkeypatch):
    from urllib.parse import quote
    monkeypatch.setenv("DATA_GO_KR_KEY", quote(KEY, safe=""))
    assert S._key() == KEY


@pytest.mark.parametrize("bad", ["", "a b", "키값"])
def test_bad_key_is_no_verdict_before_any_request(monkeypatch, bad):
    monkeypatch.setenv("DATA_GO_KR_KEY", bad)
    calls = route(monkeypatch, lambda u, p: pytest.fail("no request expected"))
    with pytest.raises(S.NoVerdict):
        S.search_policy_research("", "2024-01-01", "2024-01-31")
    assert calls == []


def test_network_error_is_redacted_and_detached(monkeypatch):
    err = requests.ConnectionError(f"failed for https://apis.data.go.kr/x?serviceKey={KEY}")
    route(monkeypatch, lambda u, p: err)
    with pytest.raises(S.NoVerdict) as ei:
        S.search_policy_research("", "2024-01-01", "2024-01-31")
    assert "SECRET" not in str(ei.value) and "not an absence" in str(ei.value)
    assert ei.value.__context__ is None and ei.value.__cause__ is None


# ------------------------------------------------------------------ KCI snapshots

def test_remote_snapshots_parse_and_order(monkeypatch):
    route(monkeypatch, kci_handler([], 0))
    rows = S.kci_remote_snapshots()
    assert [r["pub_year"] for r in rows] == [2025, 2024]
    assert rows[0]["id"] == SNAP and rows[0]["reference_date"] == "2026-09-15"


def test_spec_without_snapshots_is_no_verdict(monkeypatch):
    route(monkeypatch, kci_handler([], 0, spec={"paths": {}}))
    with pytest.raises(S.NoVerdict):
        S.kci_remote_snapshots()


def test_download_writes_cache_and_meta(monkeypatch):
    pages = [[paper(1), paper(2)], [paper(3)]]
    calls = route(monkeypatch, kci_handler(pages, 3))
    meta = S.download_snapshot(2025, per_page=2)
    assert meta["rows"] == 3 and meta["pub_year"] == 2025 and "note" not in meta
    assert os.path.exists(meta["path"]) and not os.path.exists(meta["path"] + ".part")
    data_calls = [c for c in calls if c[0].startswith(S.KCI_BASE)]
    assert data_calls[0][2]["Authorization"] == "Infuser " + KEY
    assert [m["pub_year"] for m in S.kci_local_snapshots()] == [2025]


def test_download_short_count_leaves_no_cache(monkeypatch):
    route(monkeypatch, kci_handler([[paper(1), paper(2)], [paper(3)]], 4))
    with pytest.raises(S.NoVerdict):
        S.download_snapshot(2025, per_page=2)
    assert S.kci_local_snapshots() == []
    assert not any(n.endswith(".part") for n in os.listdir(S.cache_dir()))


def test_download_empty_middle_page_is_no_verdict(monkeypatch):
    route(monkeypatch, kci_handler([[paper(1), paper(2)], [], [paper(5)]], 5))
    with pytest.raises(S.NoVerdict):
        S.download_snapshot(2025, per_page=2)
    assert S.kci_local_snapshots() == []


def test_download_trusts_rows_over_name(monkeypatch):
    route(monkeypatch, kci_handler([[paper(1, year=2024), paper(2, year=2024)]], 2))
    meta = S.download_snapshot(2025, per_page=2)
    assert meta["pub_year"] == 2024 and "expected publication year 2025" in meta["note"]


def test_download_unknown_year(monkeypatch):
    route(monkeypatch, kci_handler([], 0))
    with pytest.raises(ValueError):
        S.download_snapshot(1999)
    assert "No KCI snapshot covers" in S.kci_download(1999)


@pytest.mark.parametrize("resp", [
    Resp({"code": -4, "msg": "등록되지 않은 인증키"}, status=401),
    Resp({"code": 0, "msg": "정상"}),                       # no data key
    Resp({"code": -1, "data": [], "totalCount": 0}),
    Resp({"data": [{"x": 1}], "totalCount": 1}),            # records lack the expected fields
    Resp({"data": "nope", "totalCount": 1}),
    Resp({"data": [], "totalCount": None}),
    Resp(None, text="<html>gateway</html>"),
])
def test_kci_page_failures_are_no_verdict(monkeypatch, resp):
    route(monkeypatch, lambda u, p: Resp(SPEC) if u.startswith(S.KCI_SPEC.split("?")[0]) else resp)
    with pytest.raises(S.NoVerdict):
        S._kci_page(SNAP, 1, 10)


# ------------------------------------------------------------------ KCI search

@pytest.fixture
def cached(monkeypatch):
    rows = [paper(1), paper(2, title="꿀벌 행동", kw="꿀벌"),
            paper(3, title="Gut microbes in flies", author="Kim", coauthors="", kw="")]
    route(monkeypatch, kci_handler([rows], 3))
    S.download_snapshot(2025, per_page=10)
    return rows


def test_search_and_terms_fields(cached):
    out = S.search_kci("초파리 장")
    assert out.startswith("1 matching paper") and "홍길동, 김철수, 이영희" in out
    assert "한국곤충학회지 2025, 1(2):3-9" in out and S.KCI_SOURCE in out
    assert S.search_kci("GUT MICROBES", field="title").startswith("1 matching")
    assert S.search_kci("홍길동", field="title").startswith("0 matching")
    assert S.search_kci("홍길동", field="author").startswith("2 matching")


def test_search_nfd_query(cached):
    assert S.search_kci(unicodedata.normalize("NFD", "꿀벌")).startswith("1 matching")


def test_search_zero_is_qualified(cached):
    out = S.search_kci("없는말")
    assert out.startswith("0 matching") and "not absence in Korean literature" in out


def test_search_reports_total_beyond_limit(cached):
    out = S.search_kci("fly gut", field="title", limit=1)
    assert out.startswith("3 matching") and "Showing the first 1" in out
    assert out.count("\n1. ") == 1 and "\n2. " not in out


def test_search_year_handling(cached):
    assert "Not downloaded, so not searched: 2023" in S.search_kci("초파리", years="2023,2025")
    assert S.search_kci("초파리", years="2023").startswith("None of the requested years")
    assert "years must be" in S.search_kci("초파리", years="twenty")


def test_search_without_cache_explains():
    assert "No KCI year is downloaded" in S.search_kci("초파리")


def test_search_rejects_bad_arguments(cached):
    assert "field must be" in S.search_kci("x", field="abstract")
    assert "limit must be" in S.search_kci("x", limit=0)
    assert "at least one" in S.search_kci("   ")


def test_search_refuses_foreign_cache_layout(cached):
    path = S.kci_local_snapshots()[0]["path"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("a\tb\n1\t2\n")
    with pytest.raises(S.NoVerdict):
        S.search_kci("초파리")


def test_duplicate_spacing_title_not_repeated():
    r = paper(1, title="Study of the flyDrosophila")
    r["논문명(외국어)"] = "Study of the fly Drosophila"
    r["논문명(영어)"] = "Study of the fly Drosophila"
    assert " / " not in S._fmt_paper(1, r).splitlines()[0]


# ------------------------------------------------------------------ PRISM

def test_prism_search_filters_and_sends_key(monkeypatch):
    calls = route(monkeypatch, lambda u, p: plist([study(1), study(2, name="교통 연구", organ="국토교통부")], 2))
    out = S.search_policy_research("유전자 보건복지부", "2024-01-01", "2024/12/31")
    assert out.startswith("1 matching study among 2 fetched (2 in 20240101-20241231)")
    url, params, _h = calls[0]
    assert url.endswith(S.PRISM_LIST) and params["serviceKey"] == KEY
    assert params["start_date"] == "20240101" and params["numOfRows"] == S.PRISM_ROWS


def full_page(p, total, dup_ids=False):
    n = min(1000, total - (p - 1) * 1000)
    return [study(1 if dup_ids else (p - 1) * 1000 + i) for i in range(n)]


def test_prism_cut_short_is_announced(monkeypatch):
    calls = route(monkeypatch, lambda u, p: plist(full_page(p["pageNo"], 3000), 3000, p["pageNo"]))
    out = S.search_policy_research("", "2023-01-01", "2024-12-31", max_pages=2)
    assert "Cut short: fetched 2 of 3 pages" in out and len(calls) == 2


def test_prism_duplicates_dropped(monkeypatch):
    route(monkeypatch, lambda u, p: plist(full_page(p["pageNo"], 1001, dup_ids=True), 1001, p["pageNo"]))
    assert "1000 duplicate record" in S.search_policy_research("", "2024-01-01", "2024-12-31")


def test_prism_short_page_is_no_verdict(monkeypatch):
    # the service capped the page size at 100: the other 2,900 records must not read as "no match"
    route(monkeypatch, lambda u, p: plist([study(i) for i in range(100)], 3000, p["pageNo"]))
    with pytest.raises(S.NoVerdict):
        S.search_policy_research("x", "2024-01-01", "2024-12-31")


def test_prism_missing_ids_are_not_collapsed(monkeypatch):
    rows = [study(0)] + [dict(study(i), research_id="") for i in range(1, 4)]
    route(monkeypatch, lambda u, p: plist(rows, 4))
    out = S.search_policy_research("", "2024-01-01", "2024-12-31")
    assert out.startswith("4 matching") and "duplicate" not in out


def test_prism_renamed_fields_are_no_verdict(monkeypatch):
    route(monkeypatch, lambda u, p: plist([{"researchId": "x", "researchName": "y"}], 1))
    with pytest.raises(S.NoVerdict):
        S.search_policy_research("y", "2024-01-01", "2024-12-31")


@pytest.mark.parametrize("given,sent", [("2024-1-15", "20240115"), ("2024.01.05", "20240105"), ("20241231", "20241231")])
def test_prism_dates_are_read_as_written(monkeypatch, given, sent):
    calls = route(monkeypatch, lambda u, p: plist([], 0))
    S.search_policy_research("", given, "2024-12-31")
    assert calls[0][1]["start_date"] == sent


def test_prism_empty_middle_page(monkeypatch):
    route(monkeypatch, lambda u, p: plist([study(1)] if p["pageNo"] == 1 else [], 2500, p["pageNo"]))
    with pytest.raises(S.NoVerdict):
        S.search_policy_research("", "2024-01-01", "2024-12-31")


def test_prism_true_zero(monkeypatch):
    route(monkeypatch, lambda u, p: plist([], 0))
    out = S.search_policy_research("x", "2024-01-01", "2024-01-02")
    assert out.startswith("0 matching") and "holds no study in this range" in out


@pytest.mark.parametrize("resp,hint", [
    (Resp({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
                                                         "returnReasonCode": "30"}}}, status=403), "15080254"),
    (Resp({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": "NO_OPENAPI_SERVICE_ERROR",
                                                         "returnReasonCode": "12"}}}, status=400), "address changed"),
    (Resp({"resultCode": "99", "resultMsg": "ERROR"}), "resultCode=99"),
    (Resp({"resultCode": "0", "resultMsg": "NORMAL_SERVICE", "research": []}), "totalCount"),
    (Resp(None, text="oops"), "not JSON"),
])
def test_prism_failures_are_no_verdict(monkeypatch, resp, hint):
    route(monkeypatch, lambda u, p: resp)
    with pytest.raises(S.NoVerdict) as ei:
        S.search_policy_research("", "2024-01-01", "2024-01-31")
    assert hint in str(ei.value)


@pytest.mark.parametrize("args,msg", [
    (("", "2024-13-01", "2024-12-31"), "start_date must"),
    (("", "2024-02-01", "2024-01-01"), "must not be after"),
    (("", "2024-01-01", "2024-01-02", "13"), "agency_code"),
])
def test_prism_argument_checks(monkeypatch, args, msg):
    route(monkeypatch, lambda u, p: pytest.fail("no request expected"))
    assert msg in S.search_policy_research(*args)


DETAIL = {"resultCode": "0", "resultMsg": "NORMAL SERVICE", "research_id": "6300000-202500002",
          "research": {"research_name": "트램 공사기간 시민불편 최소화", "organ_name": "대전광역시",
                       "charge_person_phoneNo": "0422702521", "research_start_date": "2025-10-14",
                       "research_end_date": "2024-11-12", "brm_biz_name": "도시철도건설",
                       "research_outline": "여론조사\n및 분석"},
          "contract": {"research_organ_type_name": "(주)리서치", "researcher_name": "강세원",
                       "contract_date": "2024-03-25", "contract_cost": "0원"},
          "reportInfo": {"title": "최종보고서", "issuedYear": "2024", "tableContents": "제1장\r\n /1. 요약",
                         "url": [{"file_type": "연구보고서", "file_name": "a.pdf", "file_url": "https://f/a.pdf"}]},
          "kogl": {"kogl_content": "[제4유형:출처표시+상업적이용금지+변경금지]"}}


def test_prism_detail_formats_and_omits_phone(monkeypatch):
    route(monkeypatch, lambda u, p: Resp(DETAIL))
    out = S.policy_research_detail("6300000-202500002")
    assert "0422702521" not in out
    assert "outline: 여론조사 및 분석" in out and "contents: 제1장 / 1. 요약" in out
    assert "file: 연구보고서 | a.pdf | https://f/a.pdf" in out and "제4유형" in out


def test_prism_detail_not_found_and_broken(monkeypatch):
    route(monkeypatch, lambda u, p: Resp({"resultCode": "0", "resultMsg": "NORMAL SERVICE",
                                          "research_id": "0000000-000000000", "message": "과제정보 없음."}))
    assert S.policy_research_detail("0000000-000000000").startswith("No study with id")
    route(monkeypatch, lambda u, p: Resp({"resultCode": "0", "resultMsg": "NORMAL SERVICE"}))
    with pytest.raises(S.NoVerdict):
        S.policy_research_detail("0000000-000000000")
    assert "must look like" in S.policy_research_detail("abc")


# ------------------------------------------------------------------ status and CLI

def test_status_without_key(monkeypatch):
    monkeypatch.setenv("DATA_GO_KR_KEY", "")
    route(monkeypatch, kci_handler([], 0))
    out = S.source_status()
    assert "not set" in out and "publication years 2025, 2024" in out


def test_cli_download_error_exit_code(monkeypatch, capsys):
    route(monkeypatch, kci_handler([], 0))
    with pytest.raises(SystemExit) as ei:
        S.main(["download", "1999"])
    assert ei.value.code == 1 and "No KCI snapshot covers" in capsys.readouterr().err


def test_tools_registered():
    assert set(S.mcp._tool_manager._tools) == {
        "kci_snapshots", "kci_download", "search_kci", "search_policy_research",
        "policy_research_detail", "source_status"}


def test_download_zero_total_is_no_verdict(monkeypatch):
    route(monkeypatch, kci_handler([[]], 0))
    with pytest.raises(S.NoVerdict):
        S.download_snapshot(2025, per_page=2)
    assert S.kci_local_snapshots() == []


def test_download_rows_without_year_keep_name_year(monkeypatch):
    rows = [paper(1, year=None), paper(2, year=None)]
    route(monkeypatch, kci_handler([rows], 2))
    meta = S.download_snapshot(2025, per_page=2)
    assert meta["pub_year"] == 2025 and [m["pub_year"] for m in S.kci_local_snapshots()] == [2025]


def test_years_only_separators(cached):
    assert "years must be" in S.search_kci("x", years=",")


def test_nul_is_stripped_and_cache_errors_are_no_verdict(monkeypatch):
    route(monkeypatch, kci_handler([[paper(1, title="A\x00B 초파리")]], 1))
    S.download_snapshot(2025, per_page=10)
    assert S.search_kci("초파리").startswith("1 matching")
    path = S.kci_local_snapshots()[0]["path"]
    with open(path, "ab") as fh:
        fh.write(b"\xff\xfe broken\n")
    with pytest.raises(S.NoVerdict):
        S.search_kci("초파리")


def test_same_year_snapshots_counted_once(cached):
    m = S.kci_local_snapshots()[0]
    for ext in (".tsv", ".json"):
        src = m["path"][:-4] + ext
        dst = src.replace("06580a14", "06580a15")
        data = open(src, encoding="utf-8").read()
        if ext == ".json":
            j = json.loads(data); j["id"] = j["id"].replace("06580a14", "06580a15"); j["reference_date"] = "2026-01-01"
            data = json.dumps(j)
        open(dst, "w", encoding="utf-8").write(data)
    assert len(S.kci_local_snapshots()) == 1
    assert S.search_kci("초파리 장").startswith("1 matching")


def test_snapshots_listing_offline_and_mismatch(monkeypatch):
    route(monkeypatch, kci_handler([[paper(1, year=2024), paper(2, year=2024)]], 2))
    S.download_snapshot(2025, per_page=2)
    out = S.kci_snapshots()
    assert "  2024: snapshot of 2026-09-15 (downloaded" in out and "expected publication year 2025" in out
    S._spec_memo.clear()
    route(monkeypatch, lambda u, p: requests.ConnectionError("down"))
    out = S.kci_snapshots()
    assert "service not reachable" in out and "no longer listed" not in out and "oldest year" not in out


def test_detail_cut_and_single_file_dict(monkeypatch):
    d = json.loads(json.dumps(DETAIL))
    d["research"]["research_outline"] = "가" * 2000
    d["reportInfo"]["url"] = {"file_type": "연구보고서", "file_name": "one.pdf", "file_url": "https://f/one.pdf"}
    route(monkeypatch, lambda u, p: Resp(d))
    out = S.policy_research_detail("6300000-202500002")
    assert "[cut; 2,000 characters in full]" in out and "one.pdf" in out


def test_redact_json_escaped_slash_and_oserror(monkeypatch):
    assert "SECRET" not in S._redact('{"msg": "SECRETKEY123+\\/="}')
    route(monkeypatch, lambda u, p: OSError("bad CA bundle"))
    with pytest.raises(S.NoVerdict):
        S.search_policy_research("", "2024-01-01", "2024-01-31")


def test_cache_dir_expands_home(monkeypatch):
    monkeypatch.setenv("KOREA_SCHOLAR_CACHE_DIR", "~/kci-cache")
    assert S.cache_dir() == os.path.join(os.path.expanduser("~"), "kci-cache")
    monkeypatch.setenv("KOREA_SCHOLAR_CACHE_DIR", "  ")
    monkeypatch.setenv("XDG_CACHE_HOME", "")
    monkeypatch.setenv("LOCALAPPDATA", "")
    assert S.cache_dir() == os.path.join(os.path.expanduser("~"), ".cache", "korea-scholar-mcp")


def test_cli_status_runs(monkeypatch, capsys):
    route(monkeypatch, lambda u, p: Resp(SPEC) if u.startswith(S.KCI_SPEC.split("?")[0])
          else kci_page([paper(1)], 5) if u.startswith(S.KCI_BASE) else plist([study(1)], 2491))
    S.main(["status"])
    out = capsys.readouterr().out
    assert "KCI service: reachable, 5 papers in 2025" in out and "PRISM service: reachable, 2,491" in out
