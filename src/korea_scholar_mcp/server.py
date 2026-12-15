"""MCP server for Korean scholarly papers (KCI) and government policy research (PRISM).

Sources (both free on data.go.kr, licence "이용허락범위 제한 없음", one DATA_GO_KR_KEY for both):

  KCI papers  dataset 15083283 "한국연구재단_KCI논문정보" (National Research Foundation of Korea),
              served by the odcloud gateway. Bibliographic records of papers in KCI-indexed journals,
              one snapshot per publication year (about 110,000-120,000 papers each). The API has no
              search parameter, only paging, so a snapshot is downloaded once into a local cache and
              searched there. No abstracts.
  PRISM       dataset 15080254 "행정안전부_정책연구 과제정보" (Ministry of the Interior and Safety):
              policy research commissioned by central and local government. The list operation has
              no keyword parameter either, only a date range and an optional agency code, so a
              date range is fetched and filtered here. The detail operation gives the outline,
              table of contents, contractor, report files and the report's own reuse licence.

All tools are read-only towards the services. kci_download writes only to the local cache.
Results that could not be obtained are reported as "No verdict", never as an empty result.
"""

from __future__ import annotations

import csv
import datetime as _dt
import json
import os
import re
import time
import unicodedata
from typing import Iterable, Optional

import requests
from mcp.server.fastmcp import FastMCP

from . import __version__

mcp = FastMCP("korea-scholar")

USER_AGENT = f"korea-scholar-mcp/{__version__} (+https://github.com/earthmaker/korea-scholar-mcp)"
_READONLY = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}

KCI_NAMESPACE = "15083283/v1"
KCI_BASE = "https://api.odcloud.kr/api/" + KCI_NAMESPACE
KCI_SPEC = "https://infuser.odcloud.kr/oas/docs?namespace=" + KCI_NAMESPACE
KCI_PER_PAGE = 1000  # largest page size that answered (5,000 came back empty)
KCI_SOURCE = ("Source: KCI paper records, National Research Foundation of Korea "
              "(data.go.kr 15083283).")

PRISM_BASE = "https://apis.data.go.kr/1741000/prism_v3"
PRISM_LIST = "getResearchList_v3"
PRISM_DETAIL = "getResearchDetail_v3"
PRISM_ROWS = 1000
PRISM_SOURCE = ("Source: PRISM policy research records, Ministry of the Interior and Safety "
                "(data.go.kr 15080254). Each report carries its own reuse licence (see detail).")

# Columns kept in the local KCI cache. Korean names are the service's own field names.
KCI_COLS = [
    "논문명(국문)", "논문명(영어)", "논문명(외국어)", "저자", "공동저자", "학술지명(국문)",
    "발행기관명(국문)", "발행년", "권", "호", "시작페이지", "끝페이지",
    "주제분야", "키워드(국문)", "키워드(영문)", "등재구분", "국제표준연속간행물",
]
# A page whose rows have none of these is a format change, not data.
KCI_CORE = ("논문명(국문)", "저자", "학술지명(국문)", "발행년")
KCI_FIELDS = {
    # "논문명(국문)" holds the title in the paper's own language; for a paper written in English
    # the Korean title is only in "논문명(외국어)", so all three title columns are searched.
    "title": ("논문명(국문)", "논문명(영어)", "논문명(외국어)"),
    "author": ("저자", "공동저자"),
    "journal": ("학술지명(국문)", "발행기관명(국문)"),
    "keyword": ("키워드(국문)", "키워드(영문)"),
    "subject": ("주제분야",),
}
KCI_FIELDS["any"] = tuple(c for f in ("title", "author", "journal", "keyword", "subject")
                          for c in KCI_FIELDS[f])

PRISM_FILTER_FIELDS = ("research_name", "organ_name", "research_organName", "researcher_name",
                       "biz_name", "charge_person_department")


class UnknownYear(ValueError):
    """No KCI snapshot covers the requested publication year."""


class NoVerdict(RuntimeError):
    """A service could not be asked, or its answer could not be trusted. This is not an empty result."""


# ---------------------------------------------------------------- key handling

def _key() -> str:
    """data.go.kr shows each key in two forms (plain and URL-encoded). Either may be pasted; the
    encoded one is decoded so that the HTTP library encodes it exactly once."""
    from urllib.parse import unquote
    k = (os.environ.get("DATA_GO_KR_KEY") or "").strip()
    return (unquote(k) if "%" in k else k).strip()


def _key_problem(key: str) -> str:
    if not key:
        return ("DATA_GO_KR_KEY is not set. Get a free key on data.go.kr and request datasets "
                "15083283 (KCI) and 15080254 (PRISM); both are approved automatically.")
    if not key.isascii() or any(c.isspace() or ord(c) < 32 for c in key):
        return ("DATA_GO_KR_KEY contains spaces, control characters or non-ASCII characters; "
                "paste the key exactly as data.go.kr shows it.")
    return ""


def _lower_escapes(s: str) -> str:
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), s)


def _redact(text) -> str:
    """Remove the key in every form it may take in an echoed URL or error message.
    Applied to dynamic text only (server answers, exception messages)."""
    from urllib.parse import quote, quote_plus
    raw = (os.environ.get("DATA_GO_KR_KEY") or "").strip()
    forms: set[str] = set()
    for v in {raw, _key()}:
        if not v:
            continue
        forms |= {v, v.replace("/", "\\/")}  # JSON may escape the slash
        for q in (quote(v, safe=""), quote(v, safe="/"), quote_plus(v), quote(quote(v, safe=""), safe="")):
            forms |= {q, _lower_escapes(q)}
    text = str(text)
    for f in sorted(forms, key=len, reverse=True):  # longest first: a short form never splits a long one
        text = text.replace(f, "***")
    text = re.sub(r"(Infuser\s+)\S+", r"\1***", text, flags=re.IGNORECASE)
    return re.sub(r"(serviceKey=)[^&\s'\"]+", r"\1***", text, flags=re.IGNORECASE)


def _clip(text, n: int) -> str:
    """Redact first, then cut: cutting first can leave half a key that no longer matches."""
    return _redact(text)[:n]


def _no_verdict(service: str, err: str) -> NoVerdict:
    return NoVerdict(f"No verdict: could not query {service} (this is not an absence): {_redact(err)}")


def _get(url: str, *, params: Optional[dict] = None, headers: Optional[dict] = None,
         service: str, timeout: int = 90) -> requests.Response:
    h = {"User-Agent": USER_AGENT, **(headers or {})}
    failure = ""
    try:
        r = requests.get(url, params=params, headers=h, timeout=timeout)
        r.content  # noqa: B018 - force decoding here (a gzip header over a plain body fails now)
    except (requests.RequestException, OSError) as e:
        failure = f"{type(e).__name__}: {e}"
    if failure:  # raised outside the except block so the original exception (with the URL and
        raise _no_verdict(service, failure)  # its key) is not attached as __context__
    return r


def _json(r: requests.Response, service: str):
    try:
        return r.json()
    except ValueError:
        pass
    raise _no_verdict(service, f"HTTP {r.status_code}, not JSON: {_clip(r.text, 200)}")


def _int(v) -> Optional[int]:
    if isinstance(v, bool):
        return None
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _one_line(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def _norm(s: str) -> str:
    """Compare in NFC and case-folded: Korean text copied from macOS files is often NFD, whose bytes
    differ from NFC, and a plain substring test then fails without an error."""
    return unicodedata.normalize("NFC", s or "").casefold()


def _terms(query: str) -> list[str]:
    return [_norm(t) for t in (query or "").split() if t.strip()]


# ---------------------------------------------------------------- KCI snapshots

def cache_dir() -> str:
    env = lambda k: (os.environ.get(k) or "").strip()  # noqa: E731
    d = env("KOREA_SCHOLAR_CACHE_DIR")
    if not d:
        base = env("XDG_CACHE_HOME") or env("LOCALAPPDATA") or os.path.join("~", ".cache")
        d = os.path.join(base, "korea-scholar-mcp")
    return os.path.abspath(os.path.expanduser(d))  # clients pass env values unexpanded


_SNAPSHOT_RE = re.compile(r"^/15083283/v1/(uddi:[0-9a-f-]{36})$")
_SNAPSHOT_DATE_RE = re.compile(r"(\d{8})\s*$")
_spec_memo: dict = {}


def kci_remote_snapshots(refresh: bool = False) -> list[dict]:
    """Snapshots the service offers, newest first, read from its published OpenAPI description
    (no key needed). Each has id, reference_date and pub_year (the publication year it covers).

    The portal names a snapshot by its reference date (e.g. _20260915); the papers inside were
    published the year before. That held for all five snapshots checked (2022-2026 reference
    dates). download_snapshot verifies it against the downloaded rows instead of trusting it."""
    if _spec_memo.get("rows") and not refresh and time.time() - _spec_memo["at"] < 3600:
        return _spec_memo["rows"]
    r = _get(KCI_SPEC, service="the KCI dataset description", timeout=30)
    if r.status_code != 200:
        raise _no_verdict("the KCI dataset description", f"HTTP {r.status_code}")
    spec = _json(r, "the KCI dataset description")
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict):
        raise _no_verdict("the KCI dataset description", "it has no 'paths'; the format may have changed")
    rows = []
    for path, ops in paths.items():
        m = _SNAPSHOT_RE.match(path)
        get = ops.get("get") if isinstance(ops, dict) else None
        summary = get.get("summary") if isinstance(get, dict) else None
        d = _SNAPSHOT_DATE_RE.search(summary) if isinstance(summary, str) else None
        if not m or not d:
            continue
        try:
            ref = _dt.datetime.strptime(d.group(1), "%Y%m%d").date()
        except ValueError:
            continue
        rows.append({"id": m.group(1), "reference_date": ref.isoformat(), "pub_year": ref.year - 1,
                     "name": summary})
    if not rows:
        raise _no_verdict("the KCI dataset description", "no snapshot was listed; the format may have changed")
    rows.sort(key=lambda x: x["reference_date"], reverse=True)
    _spec_memo.update(rows=rows, at=time.time())
    return rows


def _paths(snapshot_id: str) -> tuple[str, str]:
    safe = snapshot_id.replace(":", "_")
    base = os.path.join(cache_dir(), f"kci_{safe}")
    return base + ".tsv", base + ".json"


def kci_local_snapshots() -> list[dict]:
    """Downloaded snapshots with their metadata, newest publication year first."""
    d = cache_dir()
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not (name.startswith("kci_") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or not isinstance(meta.get("id"), str):
            continue
        if not all(isinstance(meta.get(k), int) and not isinstance(meta.get(k), bool) for k in ("pub_year", "rows")):
            continue
        tsv, _ = _paths(meta["id"])
        if os.path.exists(tsv):
            out.append({**meta, "path": tsv})
    out.sort(key=lambda m: (m["pub_year"], str(m.get("reference_date", ""))), reverse=True)
    newest: dict = {}
    for m in out:  # a newer snapshot of the same year replaces the older one (no double counting)
        newest.setdefault(m["pub_year"], m)
    return list(newest.values())


def _kci_page(snapshot_id: str, page: int, per_page: int) -> tuple[list[dict], int]:
    key = _key()
    problem = _key_problem(key)
    if problem:
        raise _no_verdict("KCI", problem)
    r = _get(f"{KCI_BASE}/{snapshot_id}", params={"page": page, "perPage": per_page, "returnType": "JSON"},
             headers={"Authorization": "Infuser " + key}, service="KCI")
    j = _json(r, "KCI")
    if r.status_code != 200 or not isinstance(j, dict):
        code = j.get("code") if isinstance(j, dict) else None
        hint = (" The key is wrong, or dataset 15083283 is not approved for it."
                if r.status_code in (401, 403) else "")
        raise _no_verdict("KCI", f"HTTP {r.status_code} code={code} {_clip(j.get('msg', '') if isinstance(j, dict) else '', 120)}.{hint}")
    if j.get("code") not in (None, 0, "0"):
        raise _no_verdict("KCI", f"the service reported code={j.get('code')} {_clip(j.get('msg', ''), 120)}")
    rows, total = j.get("data"), _int(j.get("totalCount"))
    if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
        raise _no_verdict("KCI", "'data' is missing or not a list of records; the format may have changed")
    if total is None or total < 0:
        raise _no_verdict("KCI", f"totalCount is missing or invalid ({j.get('totalCount')!r})")
    if rows and not any(any(x.get(c) not in (None, "") for c in KCI_CORE) for x in rows):
        raise _no_verdict("KCI", f"the records lack the expected fields {KCI_CORE}; the format may have changed")
    return rows, total


def _cell(v) -> str:
    return "" if v is None else re.sub(r"[\t\r\n\x00]+", " ", str(v))


def download_snapshot(year: int, *, per_page: int = KCI_PER_PAGE, progress=None) -> dict:
    """Download the snapshot covering publication year `year` into the cache. About 120 requests
    and 1-2 minutes. Written to a temporary file and moved into place only when complete."""
    snaps = [s for s in kci_remote_snapshots() if s["pub_year"] == year]
    if not snaps:
        have = sorted({s["pub_year"] for s in kci_remote_snapshots()})
        raise UnknownYear(f"No KCI snapshot covers publication year {year}. Available: {have}.")
    snap = snaps[0]
    tsv, meta_path = _paths(snap["id"])
    os.makedirs(os.path.dirname(tsv), exist_ok=True)
    first, total = _kci_page(snap["id"], 1, per_page)
    if total == 0:
        raise _no_verdict("KCI", f"the snapshot for {year} reports 0 papers; nothing was cached")
    pages = -(-total // per_page)
    tmp = f"{tsv}.{os.getpid()}.part"  # per process, so two downloads of one year cannot interleave
    n, years = 0, {}
    t0 = time.monotonic()
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, delimiter="\t", lineterminator="\n")
            w.writerow(KCI_COLS)
            for p in range(1, pages + 1):
                rows = first if p == 1 else _kci_page(snap["id"], p, per_page)[0]
                if not rows and p < pages:
                    raise _no_verdict("KCI", f"page {p} of {pages} came back empty")
                for row in rows:
                    w.writerow([_cell(row.get(c)) for c in KCI_COLS])
                    y = _int(row.get("발행년"))
                    years[y] = years.get(y, 0) + 1
                    n += 1
                if progress and (p % 20 == 0 or p == pages):
                    progress(f"{p}/{pages} pages, {n:,} rows, {time.monotonic() - t0:.0f}s")
        if n != total:
            raise _no_verdict("KCI", f"received {n:,} rows but the service counted {total:,}; "
                              "the cache was not written (a partial cache would turn misses into false absences)")
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    known = {y: c for y, c in years.items() if y is not None}
    top_year, top_n = max(known.items(), key=lambda kv: kv[1]) if known else (None, 0)
    meta = {"id": snap["id"], "reference_date": snap["reference_date"], "pub_year": snap["pub_year"],
            "rows": n, "year_counts": {str(k): v for k, v in sorted(years.items(), key=lambda kv: str(kv[0]))},
            "downloaded_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "columns": KCI_COLS}
    if top_year is not None and top_year != snap["pub_year"]:
        meta["pub_year"] = top_year  # trust the rows over the naming rule
        meta["note"] = (f"expected publication year {snap['pub_year']} from the snapshot name; "
                        f"the rows are mostly {top_year} ({top_n:,} of {n:,})")
    meta_tmp = f"{meta_path}.{os.getpid()}.part"
    failure = ""
    try:
        with open(meta_tmp, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)
        if os.path.exists(meta_path):
            os.remove(meta_path)  # without metadata the old cache is ignored, never mixed with new rows
        os.replace(tmp, tsv)
        os.replace(meta_tmp, meta_path)
    except OSError as e:
        failure = f"could not move the finished download into place ({type(e).__name__}: {e}); "
        failure += "the cache for this year is not usable until it is downloaded again"
    finally:
        for f in (tmp, meta_tmp):
            if os.path.exists(f):
                os.remove(f)
    if failure:
        raise _no_verdict("the local KCI cache", failure)
    return {**meta, "path": tsv}


def _iter_cache(path: str) -> Iterable[dict]:
    failure = ""
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            reader = csv.reader(fh, delimiter="\t")
            header = next(reader, None)
            if header != KCI_COLS:
                failure = f"{path} has a different column layout; download that year again"
            else:
                for vals in reader:
                    yield dict(zip(KCI_COLS, vals))
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        failure = f"{path} could not be read ({type(e).__name__}: {e}); download that year again"
    if failure:
        raise _no_verdict("the local KCI cache", failure)


def _fmt_paper(i: int, r: dict) -> str:
    title = _one_line(r.get("논문명(국문)"))
    squash = lambda x: re.sub(r"\s+", "", _norm(x))  # noqa: E731 - same title, different spacing
    alt = [t for t in (_one_line(r.get("논문명(외국어)")), _one_line(r.get("논문명(영어)")))
           if t and squash(t) != squash(title)]
    if alt:
        title += " / " + alt[0]
    authors = ", ".join(a for a in [_one_line(r.get("저자"))] +
                        [_one_line(x) for x in (r.get("공동저자") or "").split(";")] if a)
    where = _one_line(r.get("학술지명(국문)"))
    vol, iss = _one_line(r.get("권")), _one_line(r.get("호"))
    pages = "-".join(x for x in (_one_line(r.get("시작페이지")), _one_line(r.get("끝페이지"))) if x)
    cite = f"{where} {_one_line(r.get('발행년'))}"
    if vol:
        cite += f", {vol}" + (f"({iss})" if iss else "")
    if pages:
        cite += f":{pages}"
    line = f"{i}. {title}\n   {authors} | {cite} | {_one_line(r.get('등재구분'))}"
    kw = _one_line(r.get("키워드(국문)")) or _one_line(r.get("키워드(영문)"))
    subj = _one_line(r.get("주제분야"))
    extra = " | ".join(x for x in (f"subject: {subj}" if subj else "", f"keywords: {kw}" if kw else "") if x)
    return line + (f"\n   {extra}" if extra else "")


@mcp.tool(annotations=_READONLY)
def kci_snapshots() -> str:
    """[read-only] Which KCI publication years exist, and which are already downloaded locally.

    KCI records come as one snapshot per publication year; search_kci only sees downloaded ones.
    Download with kci_download(year) or, outside the chat, `korea-scholar-mcp download <year>`."""
    lines = [f"Local cache: {cache_dir()}"]
    local = {m["id"]: m for m in kci_local_snapshots()}
    remote_ok = True
    try:
        remote = kci_remote_snapshots()
    except NoVerdict as e:
        remote, remote_ok = [], False
        lines.append(f"Could not list the service's snapshots, so only the local cache is shown: {e}")

    def state(m: dict) -> str:
        return f"downloaded {str(m.get('downloaded_at') or '?')[:10]}, {m['rows']:,} papers"
    for s in remote:
        m = local.get(s["id"])
        year = m["pub_year"] if m else s["pub_year"]
        extra = f"; {m['note']}" if m and m.get("note") else ""
        lines.append(f"  {year}: snapshot of {s['reference_date']} ({state(m) if m else 'not downloaded'}{extra})")
    for m in local.values():
        if not any(s["id"] == m["id"] for s in remote):
            where = "no longer listed by the service" if remote_ok else "service not reachable"
            lines.append(f"  {m['pub_year']}: snapshot of {m.get('reference_date', '?')} ({state(m)}; {where})")
    if remote_ok:
        lines.append("Papers published before the oldest year listed are not in this dataset.")
    lines.append(KCI_SOURCE)
    return "\n".join(lines)


@mcp.tool(annotations={"readOnlyHint": False, "idempotentHint": True, "openWorldHint": True})
def kci_download(year: int) -> str:
    """Download the KCI snapshot for one publication year into the local cache (about 120 requests,
    1-2 minutes, about 75 MB). Run once per year; run again to refresh. Writes only to the cache.

    If the client times out, run `korea-scholar-mcp download <year>` in a terminal instead."""
    try:
        meta = download_snapshot(int(year))
    except UnknownYear as e:
        return str(e)
    note = f"\nNote: {meta['note']}" if meta.get("note") else ""
    return (f"Downloaded publication year {meta['pub_year']} (snapshot of {meta['reference_date']}): "
            f"{meta['rows']:,} papers to {meta['path']}.{note}\n{KCI_SOURCE}")



@mcp.tool(annotations=_READONLY)
def search_kci(query: str, field: str = "any", years: str = "", limit: int = 20) -> str:
    """[read-only] Search downloaded KCI paper records (Korean journals indexed by KCI).

    query: words, all of which must appear (in any order) in the chosen field(s). Korean or English;
      case and Unicode normalisation are ignored. Example: "유전상담 인식".
    field: any (default) | title | author | journal | keyword | subject.
      title covers the Korean, English and original-language titles.
    years: comma-separated publication years to search, e.g. "2024,2025". Empty: all downloaded.
    limit: papers to show, 1-200. The total number of matches is always reported.

    Covers bibliographic data only (no abstracts) and only the years downloaded with kci_download.
    No match here is not evidence that no Korean paper exists: older years, non-KCI journals,
    theses and reports are outside this dataset."""
    if not 1 <= int(limit) <= 200:
        return "limit must be between 1 and 200."
    if field not in KCI_FIELDS:
        return f"field must be one of {', '.join(KCI_FIELDS)}."
    terms = _terms(query)
    if not terms:
        return "Give at least one search word."
    local = kci_local_snapshots()
    if not local:
        return ("No KCI year is downloaded yet. Run kci_download(year) once (e.g. 2025), "
                "or `korea-scholar-mcp download 2025` in a terminal.")
    wanted: Optional[set] = None
    if (years or "").strip():
        try:
            wanted = {int(y) for y in re.split(r"[,\s]+", years.strip()) if y}
        except ValueError:
            wanted = set()
        if not wanted:
            return "years must be publication years separated by commas, e.g. 2024,2025."
    chosen = [m for m in local if wanted is None or m["pub_year"] in wanted]
    missing = sorted((wanted or set()) - {m["pub_year"] for m in chosen})
    if not chosen:
        return (f"None of the requested years ({', '.join(map(str, missing))}) is downloaded. "
                f"Downloaded: {', '.join(str(m['pub_year']) for m in local)}. Use kci_download(year) first.")
    cols = KCI_FIELDS[field]
    hits, scanned = [], 0
    count = 0
    for m in chosen:
        for row in _iter_cache(m["path"]):
            scanned += 1
            hay = _norm(" ␟ ".join(row.get(c, "") for c in cols))
            if all(t in hay for t in terms):
                count += 1
                if len(hits) < int(limit):
                    hits.append(row)
    searched = ", ".join(str(m["pub_year"]) for m in chosen) or "none"
    head = f"{count:,} matching paper(s) in KCI publication years {searched} ({scanned:,} records searched)."
    notes = []
    if missing:
        notes.append(f"Not downloaded, so not searched: {', '.join(map(str, missing))}.")
    if count > len(hits):
        notes.append(f"Showing the first {len(hits)}; narrow the query or raise limit.")
    if count == 0:
        notes.append("No match in these years. This dataset holds KCI-indexed journal papers only "
                     "(no theses, reports or abstracts), so absence here is not absence in Korean literature.")
    body = [_fmt_paper(i, r) for i, r in enumerate(hits, 1)]
    return "\n".join([head, *notes, *body, KCI_SOURCE])


# ---------------------------------------------------------------- PRISM

def _prism(op: str, params: dict) -> dict:
    key = _key()
    problem = _key_problem(key)
    if problem:
        raise _no_verdict("PRISM", problem)
    r = _get(f"{PRISM_BASE}/{op}", params={"serviceKey": key, "type": "json", **params}, service="PRISM")
    j = _json(r, "PRISM")
    if not isinstance(j, dict):
        raise _no_verdict("PRISM", f"HTTP {r.status_code}, the answer is not a JSON object")
    env = j.get("OpenAPI_ServiceResponse")
    hdr = env.get("cmmMsgHeader") if isinstance(env, dict) else None
    if isinstance(hdr, dict):  # the data.go.kr gateway's error envelope
        err = _one_line(hdr.get("errMsg"))
        said = f"{err} {_one_line(hdr.get('returnAuthMsg'))}"
        hint = next((h for tok, h in (
            ("SERVICE_KEY_IS_NOT_REGISTERED", " Request dataset 15080254 on data.go.kr (approved automatically)."),
            ("NO_OPENAPI_SERVICE", " The service address changed; this package needs an update."),
        ) if tok in said), "")
        raise _no_verdict("PRISM", f"HTTP {r.status_code} {err} (reason {_one_line(hdr.get('returnReasonCode'))}, "
                          f"{_clip(_one_line(hdr.get('returnAuthMsg')), 120)}).{hint}")
    # The two operations spell success differently: NORMAL_SERVICE (list), NORMAL SERVICE (detail).
    msg = _one_line(j.get("resultMsg")).replace(" ", "_").upper()
    if r.status_code != 200 or str(j.get("resultCode")) not in ("0", "00") or msg != "NORMAL_SERVICE":
        raise _no_verdict("PRISM", f"HTTP {r.status_code} resultCode={_clip(j.get('resultCode'), 20)} "
                          f"resultMsg={_clip(j.get('resultMsg'), 120)}")
    return j


def _yyyymmdd(name: str, v: str) -> tuple[Optional[str], str]:
    """Separators are matched, not stripped: stripping turns 2024-1-15 into 2024115, which a
    date parser happily reads as 2024-11-05."""
    s = (v or "").strip()
    m = (re.fullmatch(r"([0-9]{4})([0-9]{2})([0-9]{2})", s)
         or re.fullmatch(r"([0-9]{4})[-./ ]([0-9]{1,2})[-./ ]([0-9]{1,2})", s))
    try:
        if m:
            d = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return f"{d.year:04d}{d.month:02d}{d.day:02d}", ""
    except ValueError:
        pass
    return None, f"{name} must be a date like 2024-01-01 or 20240101."


def _fmt_study(i: int, r: dict) -> str:
    org = _one_line(r.get("research_organName"))
    parts = [f"{i}. {_one_line(r.get('research_id'))} | {_one_line(r.get('research_name'))}",
             f"   commissioned by {_one_line(r.get('organ_name'))}"
             + (f" | performed by {org}" if org else "")
             + (f" | {_one_line(r.get('researcher_name'))}" if r.get("researcher_name") else "")
             + f" | date {_one_line(r.get('research_date'))} | issued {_one_line(r.get('issued_year'))}"
             + f" | report: {_one_line(r.get('report_open_yn')) or '?'}"]
    return "\n".join(parts)


@mcp.tool(annotations=_READONLY)
def search_policy_research(keyword: str = "", start_date: str = "", end_date: str = "",
                           agency_code: str = "", max_pages: int = 10, limit: int = 30) -> str:
    """[read-only] Search Korean government policy research (PRISM): studies commissioned by
    ministries and local governments, often the only written record of how a policy was designed.

    start_date, end_date: required date range (e.g. 2024-01-01 and 2024-12-31), as the service
      filters it. The service cannot search by keyword, so the whole range is fetched (1,000 records
      per request; one year is about 2,500-3,200 records) and filtered here. Narrow ranges are cheaper.
    keyword: words that must all appear in the title, commissioning agency, contractor, researcher,
      programme or department. Empty: list everything in the range.
    agency_code: optional agency code (e.g. 1320000); leave empty when unsure, the keyword can name
      the agency instead.
    max_pages: request cap (1-50). If the range holds more, the result says it was cut short.
    limit: studies to show (1-200). Use policy_research_detail(research_id) for the outline,
      table of contents, contractor, report files and the report's reuse licence."""
    s, err = _yyyymmdd("start_date", start_date)
    if err:
        return err
    e, err = _yyyymmdd("end_date", end_date)
    if err:
        return err
    if s > e:
        return "start_date must not be after end_date."
    if not 1 <= int(max_pages) <= 50:
        return "max_pages must be between 1 and 50."
    if not 1 <= int(limit) <= 200:
        return "limit must be between 1 and 200."
    code = (agency_code or "").strip()
    if code and not re.fullmatch(r"[0-9A-Z]{7}", code):
        return "agency_code must be a 7-character code such as 1320000."
    base = {"start_date": s, "end_date": e, "numOfRows": PRISM_ROWS}
    if code:
        base["organ_id"] = code
    first = _prism(PRISM_LIST, {**base, "pageNo": 1})
    total = _int(first.get("totalCount"))
    if total is None or total < 0:
        raise _no_verdict("PRISM", f"totalCount is missing or invalid ({_clip(first.get('totalCount'), 40)!r})")
    pages = -(-total // PRISM_ROWS)
    capped = min(pages, int(max_pages))
    rows, seen, dup = [], set(), 0
    for p in range(1, capped + 1):
        part = (first if p == 1 else _prism(PRISM_LIST, {**base, "pageNo": p})).get("research")
        if part is None:
            part = []
        if not isinstance(part, list) or any(not isinstance(x, dict) for x in part):
            raise _no_verdict("PRISM", f"page {p}: 'research' is not a list of records")
        # Every page but the last must be full: a shorter page means the service capped the page
        # size or dropped records, and the missing ones would read as "no match".
        expected = min(PRISM_ROWS, total - (p - 1) * PRISM_ROWS)
        if len(part) != expected:
            raise _no_verdict("PRISM", f"page {p} of {pages} held {len(part)} records, expected {expected} "
                              f"({total:,} counted)")
        if part and not any(x.get("research_id") and x.get("research_name") for x in part):
            raise _no_verdict("PRISM", f"page {p}: records lack research_id/research_name; the format may have changed")
        for x in part:
            rid = x.get("research_id")
            if isinstance(rid, (str, int)) and rid != "":
                if rid in seen:
                    dup += 1
                    continue
                seen.add(rid)
            rows.append(x)
    terms = _terms(keyword)
    if terms:
        hits = [x for x in rows
                if all(t in _norm(" ␟ ".join(_one_line(x.get(f)) for f in PRISM_FILTER_FIELDS)) for t in terms)]
    else:
        hits = rows
    head = (f"{len(hits):,} matching stud{'y' if len(hits) == 1 else 'ies'} among {len(rows):,} fetched "
            f"({total:,} in {s}-{e}{', agency ' + code if code else ''}).")
    notes = []
    if capped < pages:
        notes.append(f"Cut short: fetched {capped} of {pages} pages. Narrow the dates or raise max_pages "
                     "before reading a missing study as absent.")
    if dup:
        notes.append(f"{dup} duplicate record(s) across pages were dropped.")
    if len(hits) > int(limit):
        notes.append(f"Showing the first {int(limit)}.")
    if not hits and total == 0:
        notes.append("The service holds no study in this range.")
    elif not hits and capped == pages:
        notes.append("No study in this range matches the keyword (titles and names only; outlines are "
                     "not searched).")
    body = [_fmt_study(i, x) for i, x in enumerate(hits[: int(limit)], 1)]
    return "\n".join([head, *notes, *body, PRISM_SOURCE])


_RID_RE = re.compile(r"[0-9A-Z]{7}-[0-9]{9}")


def _cut(text: str, n: int = 1500) -> str:
    return text if len(text) <= n else f"{text[:n]} ... [cut; {len(text):,} characters in full]"


@mcp.tool(annotations=_READONLY)
def policy_research_detail(research_id: str) -> str:
    """[read-only] One PRISM study by id (e.g. 6300000-202500002): commissioning agency, dates,
    outline, contractor and researcher, contract, report title, table of contents, summary, keywords,
    report files and the report's own reuse licence (Korea Open Government License type).

    Contact phone numbers of officials are left out."""
    rid = (research_id or "").strip()
    if not _RID_RE.fullmatch(rid):
        return "research_id must look like 6300000-202500002 (7 digits, hyphen, 9 digits)."
    j = _prism(PRISM_DETAIL, {"research_id": rid})
    res, con, rep, kogl = (j.get(k) for k in ("research", "contract", "reportInfo", "kogl"))
    if not isinstance(res, dict) or not res:
        if j.get("message"):
            return f"No study with id {rid} ({_clip(j.get('message'), 80)}).\n{PRISM_SOURCE}"
        raise _no_verdict("PRISM", "the detail answer has neither a study nor a 'not found' message")
    if isinstance(con, list):  # joint contractors may arrive as a list
        con = next((c for c in con if isinstance(c, dict)), {})
    con = con if isinstance(con, dict) else {}
    rep = rep if isinstance(rep, dict) else {}
    kogl = kogl if isinstance(kogl, dict) else {}
    L = [f"{rid} | {_one_line(res.get('research_name'))}",
         f"commissioned by: {_one_line(res.get('organ_name'))}"
         + (f" ({_one_line(res.get('charge_person_department'))})" if res.get("charge_person_department") else ""),
         f"programme: {_one_line(res.get('brm_biz_name'))}",
         f"dates (as recorded): start {_one_line(res.get('research_start_date'))}, "
         f"end {_one_line(res.get('research_end_date'))}"]
    if con:
        L.append(f"contractor: {_one_line(con.get('research_organ_type_name') or con.get('research_organ_id'))}"
                 f" | researcher: {_one_line(con.get('researcher_name'))}"
                 f" | contract date {_one_line(con.get('contract_date'))}"
                 f" | cost {_one_line(con.get('contract_cost'))}")
    if res.get("research_outline"):
        L.append("outline: " + _cut(_one_line(res.get("research_outline"))))
    if rep:
        L.append(f"report: {_one_line(rep.get('title'))} (issued {_one_line(rep.get('issuedYear'))})")
        if rep.get("summary"):
            L.append("summary: " + _cut(_one_line(rep.get("summary"))))
        if rep.get("keyword"):
            L.append("keywords: " + _one_line(rep.get("keyword")))
        if rep.get("tableContents"):
            toc = re.sub(r"\s*\r?\n\s*/?", " / ", str(rep.get("tableContents"))).strip(" /")
            L.append("contents: " + _cut(_one_line(toc)))
        files = rep.get("url")
        files = [files] if isinstance(files, dict) else files if isinstance(files, list) else []
        files = [f for f in files if isinstance(f, dict)]
        for f in files[:10]:
            L.append(f"file: {_one_line(f.get('file_type'))} | {_one_line(f.get('file_name'))} | "
                     f"{_one_line(f.get('file_url'))}")
        if len(files) > 10:
            L.append(f"... {len(files) - 10} more file(s) not shown")
    if kogl.get("kogl_content") or kogl.get("kogl_open_yn"):
        L.append("reuse licence: " + _one_line(kogl.get("kogl_content") or kogl.get("kogl_open_yn")))
    L.append(PRISM_SOURCE)
    return "\n".join(L)


# ---------------------------------------------------------------- status

@mcp.tool(annotations=_READONLY)
def source_status() -> str:
    """[read-only] Are KCI and PRISM reachable with the configured key, and what is cached locally?"""
    L = [f"korea-scholar-mcp {__version__}", f"  cache: {cache_dir()}"]
    problem = _key_problem(_key())
    if problem:
        L.append("  DATA_GO_KR_KEY: " + problem)
    try:
        remote = kci_remote_snapshots(refresh=True)
        L.append(f"  KCI snapshots listed: publication years {', '.join(str(s['pub_year']) for s in remote)}")
    except NoVerdict as e:
        remote = []
        L.append(f"  KCI dataset description: ERROR {e}")
    local = kci_local_snapshots()
    L.append("  KCI downloaded: " + (", ".join(f"{m['pub_year']} ({m['rows']:,})" for m in local) or "none"))
    if not problem:
        if remote:
            try:
                _rows, total = _kci_page(remote[0]["id"], 1, 1)
                L.append(f"  KCI service: reachable, {total:,} papers in {remote[0]['pub_year']}")
            except NoVerdict as e:
                L.append(f"  KCI service: ERROR {e}")
        try:
            today = _dt.date.today()
            j = _prism(PRISM_LIST, {"start_date": f"{today.year - 1}0101", "end_date": f"{today.year - 1}1231",
                                    "numOfRows": 1, "pageNo": 1})
            n = _int(j.get("totalCount"))
            L.append(f"  PRISM service: reachable, {n:,} studies dated {today.year - 1}" if n is not None
                     else "  PRISM service: ERROR the answer has no valid totalCount")
        except NoVerdict as e:
            L.append(f"  PRISM service: ERROR {e}")
    return "\n".join(L)


# ---------------------------------------------------------------- entry point

def main(argv: Optional[list] = None) -> None:
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="korea-scholar-mcp",
                                 description="MCP server for KCI papers and PRISM policy research. "
                                             "With no command, runs the server on stdio.")
    sub = ap.add_subparsers(dest="cmd")
    d = sub.add_parser("download", help="download KCI snapshots into the local cache")
    d.add_argument("years", nargs="+", help="publication years, or 'all'")
    sub.add_parser("status", help="check the services and the cache")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Korean text on a non-UTF-8 Windows console
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if a.cmd is None:
        mcp.run()
        return
    try:
        if a.cmd == "status":
            print(source_status())
            return
        if a.years == ["all"]:
            years = sorted({s["pub_year"] for s in kci_remote_snapshots()})
        else:
            years = [int(y) for y in a.years]
        for y in years:
            print(f"KCI {y}:", flush=True)
            meta = download_snapshot(y, progress=lambda m: print("  " + m, flush=True))
            print(f"  done: {meta['rows']:,} papers -> {meta['path']}"
                  + (f"\n  note: {meta['note']}" if meta.get("note") else ""), flush=True)
    except (NoVerdict, ValueError) as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
