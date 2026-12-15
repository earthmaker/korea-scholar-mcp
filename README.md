# korea-scholar-mcp

An [MCP](https://modelcontextprotocol.io) server for two Korean research sources that general literature
search tools rarely reach, both open data on data.go.kr:

- **KCI papers** (한국연구재단 KCI 논문정보): bibliographic records of papers in Korean journals indexed by
  the Korea Citation Index, about 110,000 to 120,000 a year, publication years 2021 to 2025.
- **PRISM policy research** (정책연구관리시스템): studies commissioned by Korean ministries and local
  governments, with outline, table of contents, contractor, report files and the report's reuse licence.
  Policy design, fee schedules and staffing often appear only here, not in journals.

Typical questions it answers:

- Which Korean journal papers since 2021 deal with this topic, and in which journals?
- What has this researcher published in KCI journals?
- Which ministry commissioned a study on this policy, who carried it out, and where is the report?

Titles, names and outlines come back in Korean (KCI titles also in English where the journal gives one).

## Install

You need one free data.go.kr API key with two datasets approved (approval is automatic):
[15083283](https://www.data.go.kr/data/15083283/fileData.do) (KCI papers) and
[15080254](https://www.data.go.kr/data/15080254/openapi.do) (PRISM). Sign up on data.go.kr, open each
dataset page, press 활용신청, and use the key from your account page. Either the Encoding or the Decoding
form of the key works.

Claude Code:

```bash
claude mcp add korea-scholar -e DATA_GO_KR_KEY=your-key -- uvx korea-scholar-mcp
```

Claude Desktop or another client (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "korea-scholar": {
      "command": "uvx",
      "args": ["korea-scholar-mcp"],
      "env": { "DATA_GO_KR_KEY": "your-key" }
    }
  }
}
```

Or `pip install korea-scholar-mcp` and run `korea-scholar-mcp`. Python 3.10 or later.

### First run: download the KCI years you need

The KCI service has no search parameter; it only pages through a whole year. So each publication year is
downloaded once into a local cache (about 120 requests, 1 to 2 minutes and 75 MB per year) and searched
there. Ask the assistant to run `kci_download` for a year, or do it in a terminal:

```bash
DATA_GO_KR_KEY=your-key uvx korea-scholar-mcp download 2025 2024   # or: download all
```

The terminal route avoids client time-outs. The cache goes to `~/.cache/korea-scholar-mcp`
(`$XDG_CACHE_HOME` or `%LOCALAPPDATA%` when set); set `KOREA_SCHOLAR_CACHE_DIR` to put it elsewhere.
PRISM needs no download.

## Tools

| Tool | What it does |
|---|---|
| `search_kci` | Search the downloaded KCI years. All words must appear; `field` = any, title, author, journal, keyword or subject; `years` to restrict. Reports the total number of matches. |
| `kci_snapshots` | Which publication years the service offers and which are downloaded. |
| `kci_download` | Download one publication year into the cache (writes only there). |
| `search_policy_research` | PRISM studies in a date range, filtered by words in the title, agency, department, contractor, researcher or programme. |
| `policy_research_detail` | One PRISM study: outline, contents, contractor, contract, report files, reuse licence. |
| `source_status` | Are both services reachable with your key, and what is cached. |

There is also `korea-scholar-mcp status` on the command line.

## Read the results with these in mind

- **No abstracts.** KCI records carry titles, authors, journal, volume and pages, subject and keywords,
  not abstracts. PRISM details carry an outline and table of contents.
- **Coverage is narrow on purpose.** KCI here means KCI-indexed journal papers published 2021 to 2025.
  Theses, conference papers, older papers and non-indexed journals are not in it, so "no match" is not
  "nothing in Korean", and the tools say so.
- **KCI snapshots are named by reference date, not publication year.** The snapshot dated 2026-09-15
  holds papers published in 2025. The server works in publication years and checks the downloaded rows
  rather than trusting the name.
- **PRISM is filtered here, not by the service.** Its list operation takes only a date range and an
  optional agency code. One year is about 2,500 to 3,200 studies (counted December 2026), three or four requests
  at 1,000 per request. If `max_pages` cuts a wide range short, the result says so; widen it before
  reading a missing study as absent. Outlines are not searched by `search_policy_research`; open a
  study with `policy_research_detail` to read it.
- **Each PRISM report has its own licence.** The detail shows it (for example Korea Open Government
  License Type 4: attribution, non-commercial, no derivatives). Respect it when reusing a report.
- Records name researchers as the sources publish them. Officials' phone numbers in PRISM are left out.
- Korean text is compared in Unicode NFC and case-folded, so a query pasted from a macOS file (NFD)
  still matches.

## When something goes wrong

A failed lookup is never reported as "no results". A missing or wrong key, a network error, a gateway
error envelope, a page that came back empty in the middle of a range, or a download whose row count does
not match the service's count all raise an error that starts with `No verdict:`. A partial KCI download is
never kept. The key is masked in every message.

## Data sources and licences

- KCI papers: National Research Foundation of Korea, "KCI논문정보", data.go.kr dataset 15083283.
- PRISM: Ministry of the Interior and Safety, "정책연구 과제정보", data.go.kr dataset 15080254.

Both are published on data.go.kr with no restriction on use (이용허락범위 제한 없음); individual PRISM
reports carry their own licence as noted above. Every result carries a source line. This project is not
affiliated with either institution or with data.go.kr.

Code: MIT.

## Development

```bash
pip install -e ".[test]"
pytest              # offline tests, no network
pytest -m live      # against the real services; needs DATA_GO_KR_KEY
```
