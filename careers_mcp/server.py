"""careers-mcp: live job openings from company career pages, as MCP tools.

Reads the public job-board APIs that applicant tracking systems publish for companies' own career sites
(Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee and Workday). No API keys, no logins,
no scraping of HTML pages.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

import httpx
from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .ats import FETCHERS, UA, smartrecruiters, smartrecruiters_details, workday, workday_details
from .detect import discover, parse

log = logging.getLogger("careers-mcp")

INSTRUCTIONS = """Live job openings straight from company career pages.

- Give a company as its website (stripe.com), its careers page URL, or a board like greenhouse:stripe.
  Workday boards can only be found from a careers URL or link (…myworkdayjobs.com/…), not from a name.
- search_jobs: filtered openings for one company (newest first).
- hiring_summary: open roles, top departments and locations for up to 10 companies, for a quick hiring signal.
- find_job_board: which applicant tracking system and board a company uses.
Workday boards are read one request at a time (Workday rate-limits), so large Workday searches take longer."""

mcp = MCPServer(name="careers-mcp", title="Company Careers (live job openings)", instructions=INSTRUCTIONS,
                version="0.1.1", website_url="https://github.com/abhibm360-sys/careers-mcp")

# All three tools only read public job-board APIs: nothing is written, no account is needed.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

Company = Annotated[str, Field(description="The company to look up: its website (stripe.com), its careers page URL, "
                                           "or a board written as ats:slug (greenhouse:stripe). Workday companies "
                                           "need their careers URL (…myworkdayjobs.com/…), not a name.")]
Keywords = Annotated[list[str] | None, Field(description="Optional words to match in the job title, department or "
                                                         "team; a job matches if any word is found. Example: "
                                                         "[\"engineer\", \"data\"].")]
PostedWithin = Annotated[int | None, Field(description="Optional: only jobs posted in the last N days.", ge=1)]


# ------------------------------------------------------------------ filters (same rules as the Apify Actor)
def _norm(v: Any) -> list[str]:
    if not v:
        return []
    if isinstance(v, str):
        v = re.split(r"[\n,]", v)
    return [str(x).strip().lower() for x in v if str(x).strip()]


def _filters(keywords=None, exclude=None, departments=None, locations=None, remote_only=False, days=None) -> dict:
    return {
        "keywords": _norm(keywords), "exclude": _norm(exclude), "departments": _norm(departments),
        "locations": _norm(locations), "remoteOnly": bool(remote_only), "includeRemote": True,
        "searchDescription": False,
        "since": datetime.now(timezone.utc) - timedelta(days=int(days)) if days else None,
        "days": int(days) if days else None,
    }


def _matches(j: dict, f: dict) -> bool:
    title = (j.get("title") or "").lower()
    hay = title + " " + (j.get("department") or "").lower() + " " + (j.get("team") or "").lower()
    if f["keywords"] and not any(k in hay for k in f["keywords"]):
        return False
    if f["exclude"] and any(k in title for k in f["exclude"]):
        return False
    if f["departments"] and not any(d in ((j.get("department") or "") + " " + (j.get("team") or "")).lower()
                                    for d in f["departments"]):
        return False
    locs = " | ".join([j.get("location") or ""] + list(j.get("locations") or []) + [j.get("country") or ""]).lower()
    remote = j.get("remote") is True or "remote" in locs
    if f["remoteOnly"] and not remote:
        return False
    if f["locations"] and not any(l in locs for l in f["locations"]) and not (f["includeRemote"] and remote):
        return False
    if f["since"] and j.get("postedAt"):
        try:
            if datetime.fromisoformat(j["postedAt"]) < f["since"]:
                return False
        except ValueError:
            pass
    return True


def _wd_pre(j: dict, f: dict) -> bool:
    """Cheap pass on a Workday list entry before its detail page: age, title keywords, department."""
    if f["days"] and j.get("_age") is not None and j["_age"] > f["days"]:
        return False
    g = dict(f, since=None, locations=[], remoteOnly=False, departments=f["departments"] if j.get("department") else [])
    return _matches(j, g)


async def _wd_finish(http, jobs: list, f: dict, cap: int, want_desc: bool) -> list:
    sem = asyncio.Semaphore(4)

    async def one(j):
        async with sem:
            return await workday_details(http, j, want_desc)
    out = []
    for i in range(0, len(jobs), 30):
        chunk = list(await asyncio.gather(*(one(j) for j in jobs[i:i + 30])))
        out += [j for j in chunk if _matches(j, dict(f, departments=f["departments"] if j.get("department") else []))]
        if cap and len(out) >= cap:
            break
    return out[:cap] if cap else out


# ------------------------------------------------------------------ core
class _Log:
    def info(self, m):
        log.info(m)

    def warning(self, m):
        log.warning(m)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, timeout=40, limits=httpx.Limits(max_connections=10),
                             headers={"User-Agent": UA, "Accept": "application/json"})


async def _boards(http, company: str) -> list[tuple[str, str]]:
    item = parse(company)
    return item["boards"] or await discover(http, item, _Log())


def _board_url(ats: str, slug: str) -> str:
    return {
        "greenhouse": f"https://job-boards.greenhouse.io/{slug}", "lever": f"https://jobs.lever.co/{slug}",
        "ashby": f"https://jobs.ashbyhq.com/{slug}", "workable": f"https://apply.workable.com/{slug}",
        "smartrecruiters": f"https://careers.smartrecruiters.com/{slug}", "recruitee": f"https://{slug}.recruitee.com",
    }.get(ats) or ("https://" + slug.split("/")[0] + "/" + slug.split("/")[-1] if ats == "workday" else "")


async def _load(http, ats: str, slug: str, f: dict, cap: int, want_desc: bool) -> tuple[str, list, int] | None:
    """Open jobs on one board that pass the filters, newest first, at most `cap` (0 = all)."""
    filtered = any(f[k] for k in ("keywords", "exclude", "departments", "locations", "remoteOnly", "since"))
    if ats == "smartrecruiters":
        res = await smartrecruiters(http, slug, want_desc, cap, filtered)
    elif ats == "workday":
        res = await workday(http, slug, want_desc, cap, filtered, f["departments"])
    else:
        res = await FETCHERS[ats](http, slug, want_desc)
    if not res:
        return None
    name, jobs, *extra = res
    open_jobs = extra[0] if extra else len(jobs)
    if ats == "workday":
        jobs = await _wd_finish(http, [j for j in jobs if _wd_pre(j, f)], f, cap, want_desc)
    else:
        jobs = [j for j in jobs if _matches(j, f)]
    jobs.sort(key=lambda j: j.get("postedAt") or "", reverse=True)
    if cap:
        jobs = jobs[:cap]
    if ats == "smartrecruiters" and want_desc:
        jobs = list(await asyncio.gather(*(smartrecruiters_details(http, j) for j in jobs)))
    return name, jobs, open_jobs


def _compact(j: dict, desc_chars: int) -> dict:
    out = {k: j.get(k) for k in ("title", "department", "location", "locations", "remote", "workplaceType",
                                 "employmentType", "postedAt", "url") if j.get(k) not in (None, [], "")}
    if j.get("salaryText") or j.get("salaryMin"):
        out["salary"] = j.get("salaryText") or " ".join(
            str(x) for x in (j.get("salaryMin"), "-", j.get("salaryMax"), j.get("salaryCurrency"), j.get("salaryPeriod")) if x)
    if desc_chars and j.get("descriptionText"):
        d = j["descriptionText"]
        out["description"] = d if len(d) <= desc_chars else d[:desc_chars].rsplit(" ", 1)[0] + " …"
    return out


# ------------------------------------------------------------------ tools
@mcp.tool(title="Find a company's job board", annotations=READ_ONLY, description=(
    "Find which applicant tracking system (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee or "
    "Workday) a company uses for its career site, and the board's ID and URL. Use it to check that a company "
    "is supported, or to get the exact board to pass to search_jobs; it does not list jobs. Read-only: it "
    "makes a few public web requests and needs no API key. Returns found=false with a hint when no supported "
    "board is found."))
async def find_job_board(company: Company) -> dict:
    async with _client() as http:
        boards = await _boards(http, company)
    if not boards:
        return {"company": company, "found": False,
                "note": "No supported job board found. For Workday, pass the careers URL (…myworkdayjobs.com/…)."}
    return {"company": company, "found": True,
            "boards": [{"ats": a, "board": s, "boardUrl": _board_url(a, s)} for a, s in boards]}


@mcp.tool(title="Search one company's open jobs", annotations=READ_ONLY, description=(
    "List the live open jobs at ONE company, newest first, read from its own career site at call time. Use it "
    "to find specific roles at a company; to compare several companies use hiring_summary instead. All filters "
    "are optional and combine with AND. Returns, per job board: company name, total open jobs, and the jobs "
    "(title, department, location, remote flag, posted date, URL, salary when published). Read-only, no API "
    "key; usually a few seconds, longer for large Workday boards."))
async def search_jobs(
        company: Company,
        keywords: Keywords = None,
        exclude_keywords: Annotated[list[str] | None, Field(
            description="Optional words that remove a job when found in its title. Example: [\"intern\"].")] = None,
        locations: Annotated[list[str] | None, Field(
            description="Optional place names; a job matches if its location contains any of them. Remote jobs "
                        "are always kept.")] = None,
        departments: Annotated[list[str] | None, Field(
            description="Optional department or team names to keep (any of them).")] = None,
        remote_only: Annotated[bool, Field(description="Only return jobs marked remote.")] = False,
        posted_within_days: PostedWithin = None,
        max_results: Annotated[int, Field(description="Most jobs to return per board, 1 to 100.", ge=1, le=100)] = 20,
        include_description: Annotated[bool, Field(
            description="Also return each job's description text (up to 4,000 characters each). Makes the "
                        "answer much longer; leave off unless the text is needed.")] = False) -> dict:
    cap = max(1, min(int(max_results or 20), 100))
    f = _filters(keywords, exclude_keywords, departments, locations, remote_only, posted_within_days)
    async with _client() as http:
        boards = await _boards(http, company)
        if not boards:
            return {"company": company, "found": False,
                    "note": "No supported job board found. For Workday, pass the careers URL (…myworkdayjobs.com/…)."}
        results = []
        for ats, slug in boards:
            res = await _load(http, ats, slug, f, cap, include_description)
            if res is None:
                results.append({"ats": ats, "board": slug, "error": "The job board did not answer (try again later)."})
                continue
            name, jobs, open_jobs = res
            results.append({"companyName": name, "ats": ats, "board": slug, "boardUrl": _board_url(ats, slug),
                            "openJobs": open_jobs, "returned": len(jobs),
                            "jobs": [_compact(j, 4000 if include_description else 0) for j in jobs]})
    return {"company": company, "found": True, "results": results,
            "retrievedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}


@mcp.tool(title="Compare hiring across companies", annotations=READ_ONLY, description=(
    "Summarise hiring at up to 10 companies in one call: total open roles, roles matching optional keywords, "
    "top 5 departments and locations, share of remote roles, and the 3 newest postings with links. Use it to "
    "compare who is hiring and for what; use search_jobs to list one company's individual jobs. Companies "
    "that can't be found come back with found=false instead of failing the call. Read-only, no API key."))
async def hiring_summary(
        companies: Annotated[list[str], Field(
            description="1 to 10 companies, each given the same way as for search_jobs (website, careers URL "
                        "or ats:slug). Extra entries are ignored.")],
        keywords: Keywords = None,
        posted_within_days: PostedWithin = None) -> dict:
    companies = [c for c in (companies or []) if str(c).strip()][:10]
    f = _filters(keywords, days=posted_within_days)
    sem = asyncio.Semaphore(3)

    async def one(http, company: str) -> dict:
        async with sem:
            boards = await _boards(http, company)
            if not boards:
                return {"company": company, "found": False}
            ats, slug = boards[0]
            # Workday: list pages only (no per-job detail requests) to keep a summary quick
            if ats == "workday":
                res = await workday(http, slug, False, 0, bool(f["keywords"] or f["days"]), [])
                if not res:
                    return {"company": company, "found": True, "ats": ats, "board": slug, "error": "no answer"}
                name, jobs, *extra = res
                open_jobs = extra[0] if extra else len(jobs)
                jobs = [j for j in jobs if _wd_pre(j, f)]
            else:
                # Greenhouse only lists departments in its full response
                res = await _load(http, ats, slug, f, 0, ats == "greenhouse")
                if not res:
                    return {"company": company, "found": True, "ats": ats, "board": slug, "error": "no answer"}
                name, jobs, open_jobs = res
            jobs.sort(key=lambda j: j.get("postedAt") or "", reverse=True)
            depts = Counter((j.get("department") or j.get("team") or "Unspecified").split(",")[0].strip() for j in jobs)
            places = Counter(p for j in jobs for p in ((j.get("locations") or [j.get("location")])[:3]) if p)
            return {"company": company, "companyName": name, "found": True, "ats": ats, "board": slug,
                    "openJobs": open_jobs, "matching": len(jobs),
                    "topDepartments": dict(depts.most_common(5)), "topLocations": dict(places.most_common(5)),
                    "remoteShare": round(sum(1 for j in jobs if j.get("remote")) / len(jobs), 2) if jobs else 0,
                    "newest": [{"title": j.get("title"), "postedAt": j.get("postedAt"), "url": j.get("url")}
                               for j in jobs[:3]]}

    async with _client() as http:
        rows = await asyncio.gather(*(one(http, c) for c in companies))
    return {"filters": {"keywords": f["keywords"], "postedWithinDays": f["days"]}, "companies": list(rows),
            "retrievedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def main() -> None:
    p = argparse.ArgumentParser(prog="careers-mcp", description=__doc__.splitlines()[0])
    p.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    a = p.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if a.http:
        asyncio.run(mcp.run_streamable_http_async(host=a.host, port=a.port))
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
