"""Fetch open jobs from public ATS job-board APIs and normalise them to one schema.

Supported: Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee and Workday. All of them publish these
endpoints so companies can show their jobs on their own websites; no login, no scraping of HTML pages.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import logging

import httpx
from bs4 import BeautifulSoup

log = logging.getLogger("apify")
LAST_ERROR: dict = {}

ATS = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "workday")
UA = "Mozilla/5.0 (compatible; careers-mcp/0.1; +https://github.com/abhibm360-sys/apify-actors/tree/main/careers-mcp)"


def iso(value: Any) -> str | None:
    """Best-effort ISO 8601 (UTC) from the many date formats the platforms use."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc).isoformat()
    s = str(value).strip().replace(" UTC", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d"):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00")) if fmt is None else datetime.strptime(s, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d.astimezone(timezone.utc).isoformat()
        except ValueError:
            continue
    return s


BLOCKS = ["p", "div", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "ul", "ol", "table", "blockquote"]


def to_text(markup: str | None) -> str:
    if not markup:
        return ""
    soup = BeautifulSoup(html.unescape(markup), "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("• ")
        li.append("\n")
    for tag in soup.find_all(BLOCKS):
        tag.insert_before("\n")
        tag.append("\n")
    text = soup.get_text("")
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def board_name(http, url: str, fallback: str) -> str:
    """Company display name from the public board page title (Lever and Ashby APIs don't return it)."""
    try:
        r = await http.get(url, headers={"Accept": "text/html"}, timeout=15)
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I) if r.status_code == 200 else None
    except httpx.HTTPError:
        m = None
    if not m:
        return fallback
    t = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    t = re.sub(r"^(jobs|careers|open positions|current openings)\s+(at|@)\s+", "", t, flags=re.I)
    t = re.sub(r"\s*[-|–:]?\s*(jobs|careers|job board|open positions|careers page)\s*$", "", t, flags=re.I).strip(" -|–")
    return t if 0 < len(t) <= 80 and "lever" not in t.lower() and "ashby" not in t.lower() else fallback


def guess_remote(*texts: Any) -> bool | None:
    joined = " ".join(str(t) for t in texts if t).lower()
    if not joined:
        return None
    return True if re.search(r"\bremote\b|\banywhere\b|work from home|\bwfh\b", joined) else None


def job(**kw: Any) -> dict:
    base = dict(company=None, ats=None, boardUrl=None, jobId=None, title=None, department=None, team=None,
                location=None, locations=[], country=None, remote=None, workplaceType=None, employmentType=None,
                postedAt=None, updatedAt=None, url=None, applyUrl=None, salaryMin=None, salaryMax=None,
                salaryCurrency=None, salaryPeriod=None, salaryText=None, descriptionText=None, descriptionHtml=None)
    base.update(kw)
    return base


def backoff(r: httpx.Response | None, attempt: int) -> float:
    """Seconds to wait before retrying: the server's Retry-After if given (capped), else a growing pause."""
    try:
        ra = float(r.headers.get("retry-after")) if r is not None and r.headers.get("retry-after") else None
    except ValueError:
        ra = None
    return min(60.0, ra if ra is not None else 5.0 * (attempt + 1) ** 2)


async def get_json(http: httpx.AsyncClient, url: str, **kw: Any) -> tuple[int, Any]:
    for attempt in range(4):
        try:
            r = await http.get(url, **kw)
        except httpx.HTTPError:
            if attempt == 3:
                return 0, None
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            await asyncio.sleep(backoff(r, attempt))
            continue
        try:
            return r.status_code, r.json() if r.status_code == 200 else None
        except ValueError:
            return r.status_code, None
    return 0, None


async def post_json(http: httpx.AsyncClient, url: str, payload: dict, headers: dict | None = None) -> tuple[int, Any]:
    for attempt in range(4):
        try:
            r = await http.post(url, json=payload, headers=headers)
        except httpx.HTTPError as e:
            LAST_ERROR.update(url=url, status=0, error=f"{type(e).__name__}: {e}"[:300])
            if attempt == 3:
                return 0, None
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            await asyncio.sleep(backoff(r, attempt))
            continue
        if r.status_code != 200:
            LAST_ERROR.update(url=url, status=r.status_code, error=r.text[:300], server=r.headers.get("server"))
        try:
            return r.status_code, r.json() if r.status_code == 200 else None
        except ValueError:
            LAST_ERROR.update(url=url, status=r.status_code, error="not JSON: " + r.text[:200])
            return r.status_code, None
    return 0, None


# ------------------------------------------------------------------ per platform
async def greenhouse(http, slug, want_desc):
    st, board = await get_json(http, f"https://boards-api.greenhouse.io/v1/boards/{slug}")
    if st != 200 or not isinstance(board, dict):
        return None
    st, data = await get_json(http, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                              params={"content": "true" if want_desc else "false", "pay_transparency": "true"})
    if st != 200 or not isinstance(data, dict):
        return None
    name = board.get("name") or slug
    out = []
    for j in data.get("jobs") or []:
        loc = (j.get("location") or {}).get("name")
        offices = [o.get("name") for o in j.get("offices") or [] if o.get("name")]
        pay = (j.get("pay_input_ranges") or [None])[0] or {}
        content = html.unescape(j.get("content") or "") if want_desc else None
        out.append(job(company=j.get("company_name") or name, ats="greenhouse",
                       boardUrl=f"https://job-boards.greenhouse.io/{slug}", jobId=str(j.get("id")),
                       title=j.get("title"), department=", ".join(d.get("name") for d in j.get("departments") or [] if d.get("name")) or None,
                       location=loc, locations=offices or ([loc] if loc else []), remote=guess_remote(loc, j.get("title")),
                       postedAt=iso(j.get("first_published")), updatedAt=iso(j.get("updated_at")),
                       url=j.get("absolute_url"), applyUrl=j.get("absolute_url"),
                       salaryMin=(pay.get("min_cents") or 0) / 100 or None if pay else None,
                       salaryMax=(pay.get("max_cents") or 0) / 100 or None if pay else None,
                       salaryCurrency=pay.get("currency_type") if pay else None,
                       salaryText=pay.get("title") if pay else None,
                       descriptionHtml=content, descriptionText=to_text(content) if want_desc else None))
    return name, out


async def lever(http, slug, want_desc):
    for host in ("api.lever.co", "api.eu.lever.co"):
        st, data = await get_json(http, f"https://{host}/v0/postings/{slug}", params={"mode": "json"})
        if st == 200 and isinstance(data, list):
            break
    else:
        return None
    out = []
    name = await board_name(http, f"https://jobs.lever.co/{slug}", slug)
    wp = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}
    for j in data:
        cat = j.get("categories") or {}
        sal = j.get("salaryRange") or {}
        parts = [j.get("description") or ""] + [f"<h3>{l.get('text')}</h3><ul>{l.get('content')}</ul>" for l in j.get("lists") or []] + [j.get("additional") or ""]
        body = "".join(parts) if want_desc else None
        w = (j.get("workplaceType") or "").lower()
        out.append(job(company=name, ats="lever", boardUrl=f"https://jobs.lever.co/{slug}", jobId=j.get("id"),
                       title=j.get("text"), department=cat.get("department"), team=cat.get("team"),
                       location=cat.get("location"), locations=cat.get("allLocations") or ([cat.get("location")] if cat.get("location") else []),
                       country=j.get("country"), workplaceType=wp.get(w), remote=True if w == "remote" else (False if w in ("onsite", "hybrid") else guess_remote(cat.get("location"))),
                       employmentType=cat.get("commitment"), postedAt=iso(j.get("createdAt")),
                       url=j.get("hostedUrl"), applyUrl=j.get("applyUrl"),
                       salaryMin=sal.get("min"), salaryMax=sal.get("max"), salaryCurrency=sal.get("currency"),
                       salaryPeriod=sal.get("interval"), descriptionHtml=body,
                       descriptionText=(j.get("descriptionPlain") or to_text(body)) if want_desc else None))
    return name, out


async def ashby(http, slug, want_desc):
    st, data = await get_json(http, f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
    if st != 200 or not isinstance(data, dict) or "jobs" not in data:
        return None
    out = []
    name = await board_name(http, f"https://jobs.ashbyhq.com/{slug}", slug)
    wp = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site"}
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        comp = j.get("compensation") or {}
        salary = next((c for c in comp.get("summaryComponents") or [] if c.get("compensationType") == "Salary"), {}) or {}
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        locs = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
        w = (j.get("workplaceType") or "").lower()
        out.append(job(company=name, ats="ashby", boardUrl=f"https://jobs.ashbyhq.com/{slug}", jobId=j.get("id"),
                       title=j.get("title"), department=j.get("department"), team=j.get("team"),
                       location=j.get("location"), locations=[l for l in locs if l], country=addr.get("addressCountry"),
                       remote=bool(j.get("isRemote")) if j.get("isRemote") is not None else None, workplaceType=wp.get(w),
                       employmentType=j.get("employmentType"), postedAt=iso(j.get("publishedAt")),
                       url=j.get("jobUrl"), applyUrl=j.get("applyUrl"),
                       salaryMin=salary.get("minValue"), salaryMax=salary.get("maxValue"), salaryCurrency=salary.get("currencyCode"),
                       salaryPeriod=salary.get("interval"), salaryText=comp.get("compensationTierSummary"),
                       descriptionHtml=j.get("descriptionHtml") if want_desc else None,
                       descriptionText=(j.get("descriptionPlain") or to_text(j.get("descriptionHtml"))) if want_desc else None))
    return name, out


async def workable(http, slug, want_desc):
    st, data = await get_json(http, f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
                              params={"details": "true" if want_desc else "false"})
    if st != 200 or not isinstance(data, dict) or "jobs" not in data:
        return None
    name = data.get("name") or slug
    out = []
    for j in data["jobs"]:
        locs = [", ".join(x for x in (l.get("city"), l.get("region"), l.get("country")) if x) for l in j.get("locations") or [] if not l.get("hidden")]
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x) or (locs[0] if locs else None)
        out.append(job(company=name, ats="workable", boardUrl=f"https://apply.workable.com/{slug}", jobId=j.get("shortcode"),
                       title=j.get("title"), department=j.get("department") or None, location=loc, locations=locs or ([loc] if loc else []),
                       country=j.get("country"), remote=bool(j.get("telecommuting")), workplaceType="Remote" if j.get("telecommuting") else None,
                       employmentType=j.get("employment_type") or None, postedAt=iso(j.get("published_on")), updatedAt=iso(j.get("created_at")),
                       url=j.get("url"), applyUrl=j.get("application_url"),
                       descriptionHtml=j.get("description") if want_desc else None,
                       descriptionText=to_text(j.get("description")) if want_desc else None))
    return name, out


async def smartrecruiters(http, slug, want_desc, limit=None, full=True):
    """Pages through all postings when filters are used; otherwise stops once enough jobs are collected."""
    out, name, offset, total = [], slug, 0, 0
    while True:
        st, data = await get_json(http, f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                                  params={"limit": 100, "offset": offset})
        if st != 200 or not isinstance(data, dict):
            return None if offset == 0 else (name, out)
        items = data.get("content") or []
        total = data.get("totalFound") or total
        if offset == 0 and not total:
            return None
        for j in items:
            name = (j.get("company") or {}).get("name") or name
            loc = j.get("location") or {}
            wp = "Remote" if loc.get("remote") else ("Hybrid" if loc.get("hybrid") else ("On-site" if "remote" in loc else None))
            out.append(job(company=name, ats="smartrecruiters", boardUrl=f"https://jobs.smartrecruiters.com/{slug}",
                           jobId=str(j.get("id")), title=j.get("name"), department=(j.get("department") or {}).get("label"),
                           location=loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x),
                           country=(loc.get("country") or "").upper() or None, remote=bool(loc.get("remote")), workplaceType=wp,
                           employmentType=(j.get("typeOfEmployment") or {}).get("label"), postedAt=iso(j.get("releasedDate")),
                           url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}", applyUrl=None, _ref=j.get("ref")))
            out[-1]["locations"] = [out[-1]["location"]] if out[-1]["location"] else []
        offset += len(items)
        if not items or offset >= total or (not full and limit and len(out) >= limit) or offset >= 10000:
            break
    out.sort(key=lambda j: j.get("postedAt") or "", reverse=True)
    return name, out, total


async def smartrecruiters_details(http, j):
    ref = j.pop("_ref", None)
    if not ref:
        return j
    st, d = await get_json(http, ref)
    if st == 200 and isinstance(d, dict):
        secs = (d.get("jobAd") or {}).get("sections") or {}
        body = "".join(f"<h3>{s.get('title') or ''}</h3>{s.get('text') or ''}" for s in secs.values() if isinstance(s, dict) and s.get("text"))
        j["descriptionHtml"] = body
        j["descriptionText"] = to_text(body)
        j["url"] = d.get("postingUrl") or j["url"]
        j["applyUrl"] = d.get("applyUrl")
    return j


async def recruitee(http, slug, want_desc):
    st, data = await get_json(http, f"https://{slug}.recruitee.com/api/offers/")
    if st != 200 or not isinstance(data, dict) or "offers" not in data:
        return None
    out, name = [], slug
    for j in data["offers"]:
        name = j.get("company_name") or name
        sal = j.get("salary") or {}
        wp = "Remote" if j.get("remote") else ("Hybrid" if j.get("hybrid") else ("On-site" if j.get("on_site") else None))
        body = ((j.get("description") or "") + (j.get("requirements") or "")) if want_desc else None
        locs = [", ".join(x for x in (l.get("city"), l.get("state"), l.get("country")) if x) for l in j.get("locations") or []]
        out.append(job(company=name, ats="recruitee", boardUrl=f"https://{slug}.recruitee.com", jobId=str(j.get("id")),
                       title=j.get("title"), department=j.get("department"), location=j.get("location"),
                       locations=locs or ([j.get("location")] if j.get("location") else []), country=j.get("country"),
                       remote=bool(j.get("remote")), workplaceType=wp, employmentType=j.get("employment_type_code"),
                       postedAt=iso(j.get("published_at")), updatedAt=iso(j.get("updated_at")),
                       url=j.get("careers_url"), applyUrl=j.get("careers_apply_url"),
                       salaryMin=float(sal["min"]) if sal.get("min") else None, salaryMax=float(sal["max"]) if sal.get("max") else None,
                       salaryCurrency=sal.get("currency"), salaryPeriod=sal.get("period"),
                       descriptionHtml=body, descriptionText=to_text(body) if want_desc else None))
    return name, out


# ------------------------------------------------------------------ Workday
# Workday rate-limits automated clients across all of its career sites, so Workday requests go out one at a
# time with a pause between them, and a 429 answer pauses every Workday request (backoff inside the helpers).
WD_GAP = 1.0
_WD = {"lock": None, "last": 0.0}


async def wd_call(fn, *args, **kw):
    if _WD["lock"] is None:
        _WD["lock"] = asyncio.Lock()
    async with _WD["lock"]:
        wait = _WD["last"] + WD_GAP - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            return await fn(*args, **kw)
        finally:
            _WD["last"] = time.monotonic()


WD_CAP = 2000   # Workday's search never pages past 2,000 results (offset 2000 wraps back to the first page)
WD_PAGE = 20    # and refuses pages bigger than 20


def wd_parts(slug: str) -> tuple[str, str, str, str]:
    """slug is 'host/tenant/site'. Returns (tenant, site, api base, public board URL)."""
    host, tenant, site = slug.split("/", 2)
    board = f"https://{host}/recruiting/{tenant}/{site}" if host.endswith("myworkdaysite.com") else f"https://{host}/{site}"
    return tenant, site, f"https://{host}/wday/cxs/{tenant}/{site}", board


def wd_age(posted: Any) -> int | None:
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 3 Days Ago' -> 3, 'Posted 30+ Days Ago' -> 31."""
    s = str(posted or "").lower()
    if "today" in s:
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)(\+?)\s*day", s)
    return int(m.group(1)) + (1 if m.group(2) else 0) if m else None


def wd_facets(facets: Any) -> list[tuple[str, list[tuple[str, int, str]]]]:
    """Flatten Workday's facet list (some are nested groups) into (parameter, [(value id, count, label)])."""
    out = []
    for f in facets or []:
        vals = f.get("values") or []
        if vals and all(isinstance(v, dict) and "facetParameter" in v for v in vals):
            out += wd_facets(vals)
        else:
            flat = [(v["id"], int(v.get("count") or 0), str(v.get("descriptor") or "")) for v in vals if isinstance(v, dict) and v.get("id")]
            if f.get("facetParameter") and flat:
                out.append((f["facetParameter"], flat))
    return out


async def wd_name(http, board: str, tenant: str) -> str:
    """Company name from the career site's og:title ('Careers at NVIDIA' -> 'NVIDIA')."""
    try:
        r = await wd_call(http.get, board, headers={"Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US"}, timeout=20)
        if r.status_code != 200:
            log.warning(f"Workday career page {board} answered {r.status_code} (server {r.headers.get('server')})")
        m = re.search(r'property="og:title"\s+content="([^"]+)"', r.text) or re.search(r'content="([^"]+)"\s+property="og:title"', r.text)
    except httpx.HTTPError:
        m = None
    if m:
        t = html.unescape(m.group(1)).strip()
        t = re.sub(r"^(careers|jobs|join us|work)\s+(at|with|@)\s+", "", t, flags=re.I)
        t = re.sub(r"\s*[-|–:]?\s*(careers|jobs|career site|job search)\s*$", "", t, flags=re.I).strip(" -|–")
        if 0 < len(t) <= 60 and t.lower() not in ("careers", "jobs", "search for jobs"):
            return t if not t.isupper() or len(t) <= 6 else t.title()
    return tenant.upper() if len(tenant) <= 4 else tenant.capitalize()


async def workday(http, slug, want_desc, limit=None, full=True, departments=None):
    """Collect postings from a Workday career site. Jobs are fetched per job family when the site offers that
    filter (this fills in the department), and big boards are split so every slice stays under Workday's
    2,000-result limit. Job details are fetched later, only for the jobs that will be saved."""
    tenant, site, api, board = wd_parts(slug)
    body = lambda facets, off: {"appliedFacets": facets, "limit": WD_PAGE, "offset": off, "searchText": ""}
    hdrs = {"Accept": "application/json", "Accept-Language": "en-US", "Origin": board.split("/", 3)[0] + "//" + board.split("/", 3)[2],
            "Referer": board}
    st, first = await wd_call(post_json, http, api + "/jobs", body({}, 0), hdrs)
    if st != 200 or not isinstance(first, dict) or "jobPostings" not in first:
        err, server = str(LAST_ERROR.get("error") or ""), str(LAST_ERROR.get("server") or "")
        if st in (403, 429) and ("cloudflare" in server.lower() or "<html" in err.lower()):
            log.warning(f"{board}: this company's Workday site is behind bot protection and refused the request "
                        f"(HTTP {st}). Skipped, nothing charged. Try it again later on its own.")
        else:
            log.warning(f"Workday {api}/jobs answered {st}: {err[:150]!r}")
        return None
    total = int(first.get("total") or 0)
    name = await wd_name(http, board, tenant)
    postings, seen = [], set()

    def add(items, dept=None):
        for p in items or []:
            k = p.get("externalPath")
            if k and k not in seen:
                seen.add(k)
                p["_dept"] = dept
                postings.append(p)

    async def run(facets, count, dept=None, start=0):
        off = start
        while off < min(count, WD_CAP):
            if not full and limit and len(postings) >= limit:
                return
            st, d = await wd_call(post_json, http, api + "/jobs", body(facets, off), hdrs)
            items = (d or {}).get("jobPostings") if st == 200 else None
            if not items:
                return
            add(items, dept)
            off += len(items)

    async def gather(tasks):
        sem = asyncio.Semaphore(3)  # some Workday sites sit behind Cloudflare rate limits

        async def one(t):
            async with sem:
                await run(*t)
        await asyncio.gather(*(one(t) for t in tasks))

    groups = wd_facets(first.get("facets"))
    fam = next((g for g in groups if g[0] in ("jobFamilyGroup", "jobFamily")), None)
    estimate = total
    if not full and limit:
        # No filters and a job cap: the newest jobs, page by page.
        add(first["jobPostings"])
        await run({}, total, None, len(first["jobPostings"]))
    elif fam and all(c < WD_CAP for _, c, _ in fam[1]):
        values = fam[1]
        if departments:
            values = [v for v in values if any(d in v[2].lower() for d in departments)]
        estimate = max(total, sum(c for _, c, _ in fam[1]))
        await gather([({fam[0]: [vid]}, cnt, label or None) for vid, cnt, label in values])
    elif total < WD_CAP or not groups:
        add(first["jobPostings"])
        await run({}, total, None, len(first["jobPostings"]))
    else:
        # Split by the facet that covers the most jobs, preferring one whose values are all under the limit.
        groups.sort(key=lambda g: (all(c < WD_CAP for _, c, _ in g[1]), sum(c for _, c, _ in g[1])), reverse=True)
        param, values = groups[0]
        estimate = max(total, sum(c for _, c, _ in values))
        other = next((g for g in groups[1:] if g[0] != param), None)
        tasks = []
        for vid, cnt, label in values:
            dept = label if param == (fam or ("",))[0] else None
            if cnt >= WD_CAP and other:
                tasks += [({param: [vid], other[0]: [v2]}, c2, dept) for v2, c2, _ in other[1]]
            else:
                tasks.append(({param: [vid]}, cnt, dept))
        await gather(tasks)
    out = []
    for p in postings:
        path = p["externalPath"]
        loc = p.get("locationsText")
        multi = bool(re.fullmatch(r"\d+\s+Locations?", loc or "", re.I))
        tail = path.rstrip("/").rsplit("/", 1)[-1]
        out.append(job(company=name, ats="workday", boardUrl=board, jobId=tail.rsplit("_", 1)[-1] if "_" in tail else (p.get("bulletFields") or [tail])[0],
                       title=p.get("title"), department=p.get("_dept"), location=None if multi else loc,
                       locations=[] if multi else ([loc] if loc else []), remote=None if multi else guess_remote(loc),
                       url=board + path, applyUrl=board + path, _path=api + path, _age=wd_age(p.get("postedOn")), _multi=multi))
    out.sort(key=lambda j: j["_age"] if j["_age"] is not None else 999)
    return name, out, estimate


def wd_place(remote_type: str) -> str | None:
    """Workday's free-text remoteType ('Remote', 'Hybrid', 'Office - Based', 'Office - Flexible', 'On-site'...)."""
    t = remote_type.lower()
    if not t:
        return None
    if "hybrid" in t or "flex" in t:
        return "Hybrid"
    if "remote" in t or "virtual" in t or "home" in t:
        return "Remote"
    if "office" in t or "site" in t or "onsite" in t:
        return "On-site"
    return remote_type


async def workday_details(http, j, want_desc):
    """Fill in locations, country, posting date, job type and description from the job's detail page."""
    path = j.pop("_path", None)
    age = j.pop("_age", None)
    j.pop("_multi", None)
    st, d = await wd_call(get_json, http, path, headers={"Accept": "application/json", "Accept-Language": "en-US"}) if path else (0, None)
    info = (d or {}).get("jobPostingInfo") if st == 200 and isinstance(d, dict) else None
    if not info:
        if age is not None and age < 30:  # the list's "Posted 3 Days Ago" is exact to the day
            j["postedAt"] = (datetime.now(timezone.utc) - timedelta(days=age)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        log.warning(f"Workday job page {path} answered {st}; saved with the list's details only")
        return j
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    locs = [l for l in locs if l]
    country = ((info.get("jobRequisitionLocation") or {}).get("country") or {}).get("alpha2Code") or (info.get("country") or {}).get("descriptor")
    rt = str(info.get("remoteType") or "").strip()
    place = wd_place(rt)
    j.update(location=info.get("location") or j.get("location"), locations=locs or j.get("locations"), country=country,
             workplaceType=place, remote=True if place == "Remote" else (False if place in ("Hybrid", "On-site") else guess_remote(*locs, j.get("title"))),
             employmentType=info.get("timeType"), postedAt=iso(info.get("startDate")) or j.get("postedAt"),
             url=info.get("externalUrl") or j.get("url"), applyUrl=(info.get("externalUrl") or j.get("url")))
    if want_desc:
        j["descriptionHtml"] = info.get("jobDescription")
        j["descriptionText"] = to_text(info.get("jobDescription"))
    return j


FETCHERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workable": workable,
            "smartrecruiters": smartrecruiters, "recruitee": recruitee, "workday": workday}
