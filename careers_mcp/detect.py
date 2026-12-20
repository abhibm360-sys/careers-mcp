"""Work out which ATS (and which board name) each input points to."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import httpx

from .ats import ATS, UA, get_json

PATTERNS = [
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?(?:[^\"'\s]*&)?for=([A-Za-z0-9_-]+)"),
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?!embed|v1)([A-Za-z0-9_-]+)"),
    ("greenhouse", r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"),
    ("lever", r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)"),
    ("lever", r"api(?:\.eu)?\.lever\.co/v0/postings/([A-Za-z0-9_.-]+)"),
    ("ashby", r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"),
    ("ashby", r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9_.%-]+)"),
    ("workable", r"apply\.workable\.com/(?!api|j/)([A-Za-z0-9_-]+)"),
    ("workable", r"//([A-Za-z0-9_-]+)\.workable\.com"),
    ("smartrecruiters", r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"),
    ("smartrecruiters", r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)"),
    ("recruitee", r"//([A-Za-z0-9_-]+)\.recruitee\.com"),
]
WORKDAY = [
    # tenant.wd5.myworkdayjobs.com[/wday/cxs/tenant][/en-US]/Site
    (r"\b([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:wday/cxs/[a-z0-9_-]+/)?(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?([A-Za-z0-9_-]+)", "jobs"),
    # wd3.myworkdaysite.com[/en-US]/recruiting/tenant/Site  (and the /wday/cxs/tenant/Site API form)
    (r"\b(wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}(?:-[A-Za-z]{2})?/)?(?:recruiting|wday/cxs)/([a-z0-9_-]+)/([A-Za-z0-9_-]+)", "site"),
]
WD_SKIP = {"wday", "job", "login", "jobs", "apply", "recruiting", "cxs", "en-us"}
SKIP = {"www", "api", "app", "apply", "careers", "jobs", "embed", "static", "assets", "cdn", "j"}
CAREER_PATHS = ["", "/careers", "/jobs", "/careers/", "/company/careers", "/about/careers", "/join-us", "/work-with-us",
                "/join", "/en/careers", "/about-us/careers", "/company/jobs"]


def find_boards(text: str) -> list[tuple[str, str]]:
    found = []
    for pat, kind in WORKDAY:
        for m in re.finditer(pat, text, re.I):
            if kind == "jobs":
                tenant, wd, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
                host = f"{tenant}.{wd}.myworkdayjobs.com"
            else:
                wd, tenant, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
                host = f"{wd}.myworkdaysite.com"
            if site.lower() in WD_SKIP or tenant in SKIP or re.fullmatch(r"[a-z]{2}(-[a-z]{2})?", site, re.I):
                continue
            slug = f"{host}/{tenant}/{site}"
            if ("workday", slug) not in found:
                found.append(("workday", slug))
    for ats, pat in PATTERNS:
        for m in re.finditer(pat, text, re.I):
            slug = m.group(1).strip("/.")
            if slug and slug.lower() not in SKIP and (ats, slug) not in found:
                found.append((ats, slug))
    return found


def parse(entry: str) -> dict:
    """Classify one input line: explicit 'ats:slug', an ATS URL, a website, or a plain company name."""
    e = entry.strip()
    m = re.match(r"^(greenhouse|lever|ashby|workable|smartrecruiters|recruitee)\s*[:/]\s*([^\s/]+)$", e, re.I)
    if m:
        return {"input": entry, "kind": "explicit", "boards": [(m.group(1).lower(), m.group(2))]}
    url = e if re.match(r"^https?://", e, re.I) else ("https://" + e if "." in e and " " not in e else None)
    if url:
        boards = find_boards(url)
        if not boards and "greenhouse.io" in url:
            q = parse_qs(urlparse(url).query).get("for")
            boards = [("greenhouse", q[0])] if q else []
        if boards:
            return {"input": entry, "kind": "ats-url", "boards": boards[:1]}
        host = urlparse(url).hostname or ""
        return {"input": entry, "kind": "website", "url": url, "host": host, "boards": []}
    return {"input": entry, "kind": "name", "boards": []}


def slug_candidates(name: str) -> list[str]:
    n = name.strip().lower()
    n = re.sub(r"^(https?://)?(www\.)?", "", n).split("/")[0]
    if "." in n:
        parts = n.split(".")
        n = parts[-2] if len(parts) >= 2 else parts[0]
    base = re.sub(r"[^a-z0-9 _-]+", "", n)
    out = []
    for c in (base.replace(" ", ""), base.replace(" ", "-"), base.replace(" ", "_")):
        if c and c not in out:
            out.append(c)
    return out


async def probe(http: httpx.AsyncClient, slug: str) -> list[str]:
    """Return the ATS names that have a board called `slug`."""
    checks = {
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{slug}",
        "lever": f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=1",
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
        "workable": f"https://apply.workable.com/api/v1/widget/accounts/{slug}",
        "smartrecruiters": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1",
        "recruitee": f"https://{slug}.recruitee.com/api/offers/",
    }
    hits = []
    for ats, url in checks.items():
        st, data = await get_json(http, url)
        if st != 200 or data is None:
            continue
        if ats == "lever" and not data:
            continue
        if ats == "ashby" and not (isinstance(data, dict) and data.get("jobs")):
            continue
        if ats == "workable" and not (isinstance(data, dict) and data.get("jobs")):
            continue
        if ats == "smartrecruiters" and not (isinstance(data, dict) and data.get("totalFound")):
            continue
        if ats == "recruitee" and not (isinstance(data, dict) and data.get("offers")):
            continue
        hits.append(ats)
    return hits


async def discover(http: httpx.AsyncClient, item: dict, log) -> list[tuple[str, str]]:
    """For a website: look for ATS links (Workday included) on the home and careers pages, then fall back to
    probing by name. Workday boards can't be guessed from a name, so they are only found through links."""
    if item["kind"] == "website":
        root = f"https://{item['host']}"
        seen = set()
        for path in CAREER_PATHS:
            u = root + path
            if u in seen:
                continue
            seen.add(u)
            try:
                r = await http.get(u, headers={"User-Agent": UA, "Accept": "text/html"}, timeout=20)
            except httpx.HTTPError:
                continue
            if r.status_code != 200:
                continue
            boards = find_boards(str(r.url) + " " + r.text[:3_000_000])
            if boards:
                log.info(f"{item['input']}: found {boards[0][0]} board '{boards[0][1]}' on {u}")
                return boards[:1]
    for slug in slug_candidates(item.get("host") or item["input"]):
        hits = await probe(http, slug)
        if hits:
            log.info(f"{item['input']}: found board '{slug}' on {', '.join(hits)}")
            return [(h, slug) for h in hits]
    return []
