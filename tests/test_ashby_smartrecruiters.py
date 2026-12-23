"""Offline fixture tests for the Ashby and SmartRecruiters fetchers and their URL detection (no network).
Fixture shapes follow the public docs: developers.ashbyhq.com/docs/public-job-posting-api and
developers.smartrecruiters.com/docs/endpoints."""
import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from careers_mcp import ats, detect  # noqa: E402

ASHBY = {"apiVersion": "1", "jobs": [
    {"id": "a1", "title": "Staff Engineer", "location": "Bengaluru", "department": "Engineering", "team": "Platform",
     "secondaryLocations": [{"location": "Remote - India", "address": {"addressCountry": "India"}}],
     "isListed": True, "isRemote": True, "workplaceType": "Hybrid", "employmentType": "FullTime",
     "descriptionHtml": "<p>Build <b>things</b>.</p>", "descriptionPlain": "Build things.",
     "publishedAt": "2026-12-01T09:30:00.000+00:00",
     "address": {"postalAddress": {"addressLocality": "Bengaluru", "addressRegion": "KA", "addressCountry": "India"}},
     "jobUrl": "https://jobs.ashbyhq.com/acme/a1", "applyUrl": "https://jobs.ashbyhq.com/acme/a1/application",
     "compensation": {"compensationTierSummary": "$100K – $150K",
                      "summaryComponents": [{"compensationType": "EquityPercentage", "minValue": 0.1, "maxValue": 0.2},
                                            {"compensationType": "Salary", "interval": "1 YEAR", "currencyCode": "USD",
                                             "minValue": 100000, "maxValue": 150000}]}},
    {"id": "a2", "title": "Hidden role", "isListed": False},
    {"id": "a3", "title": "Designer", "location": "London", "isRemote": None, "publishedAt": "2026-11-01T00:00:00Z",
     "jobUrl": "https://jobs.ashbyhq.com/acme/a3"},
]}


def sr_item(i, **loc):
    return {"id": str(i), "name": f"Role {i}", "uuid": f"u{i}", "releasedDate": f"2026-12-{i % 28 + 1:02d}T08:00:00.000Z",
            "company": {"identifier": "Acme", "name": "Acme Corp"},
            "location": {"city": "Pune", "region": "MH", "country": "in", **loc},
            "department": {"id": "d", "label": "Sales"}, "typeOfEmployment": {"id": "permanent", "label": "Full-time"},
            "ref": f"https://api.smartrecruiters.com/v1/companies/Acme/postings/{i}"}


SR_ALL = [sr_item(1, remote=True), sr_item(2, remote=False, hybrid=True, fullLocation="Pune, MH, India")] + \
         [sr_item(i, remote=False) for i in range(3, 151)]
SR_DETAIL = {"id": "1", "name": "Role 1", "applyUrl": "https://jobs.smartrecruiters.com/Acme/1-role?oga=true",
             "postingUrl": "https://jobs.smartrecruiters.com/Acme/1-role",
             "jobAd": {"sections": {"jobDescription": {"title": "Job Description", "text": "<p>Sell.</p>"},
                                    "qualifications": {"title": "Qualifications", "text": "<ul><li>Talk</li></ul>"},
                                    "videos": {"title": "Videos", "urls": []}}}}
CALLS = []


def handler(req: httpx.Request) -> httpx.Response:
    u, q = str(req.url), req.url.params
    CALLS.append(u)
    if u.startswith("https://api.ashbyhq.com/posting-api/job-board/acme"):
        assert q.get("includeCompensation") == "true", u
        return httpx.Response(200, json=ASHBY)
    if u.startswith("https://jobs.ashbyhq.com/acme"):
        return httpx.Response(200, text="<html><head><title>Jobs at Acme Inc</title></head></html>")
    if u.startswith("https://api.smartrecruiters.com/v1/companies/Acme/postings/1"):
        return httpx.Response(200, json=SR_DETAIL)
    if u.startswith("https://api.smartrecruiters.com/v1/companies/Acme/postings"):
        off, lim = int(q.get("offset", 0)), int(q.get("limit", 10))
        return httpx.Response(200, json={"offset": off, "limit": lim, "totalFound": len(SR_ALL), "content": SR_ALL[off:off + lim]})
    if u.startswith("https://api.smartrecruiters.com/v1/companies/Empty/postings"):
        return httpx.Response(200, json={"offset": 0, "limit": 100, "totalFound": 0, "content": []})
    return httpx.Response(404, json={})


def test_detection():
    cases = {"https://jobs.ashbyhq.com/acme": ("ashby", "acme"),
             "jobs.ashbyhq.com/acme/a1/application": ("ashby", "acme"),
             "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true": ("ashby", "acme"),
             "ashby:acme": ("ashby", "acme"),
             "https://careers.smartrecruiters.com/Acme": ("smartrecruiters", "Acme"),
             "https://jobs.smartrecruiters.com/Acme/1-role": ("smartrecruiters", "Acme"),
             "https://api.smartrecruiters.com/v1/companies/Acme/postings": ("smartrecruiters", "Acme"),
             "smartrecruiters:Acme": ("smartrecruiters", "Acme")}
    for entry, want in cases.items():
        assert detect.parse(entry)["boards"] == [want], (entry, detect.parse(entry))


async def run():
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
        name, jobs = await ats.ashby(http, "acme", True)
        assert name == "Acme Inc" and [j["jobId"] for j in jobs] == ["a1", "a3"], (name, jobs)  # unlisted job dropped
        j = jobs[0]
        assert (j["title"], j["department"], j["team"], j["location"]) == ("Staff Engineer", "Engineering", "Platform", "Bengaluru")
        assert j["locations"] == ["Bengaluru", "Remote - India"] and j["country"] == "India"
        assert j["remote"] is True and j["workplaceType"] == "Hybrid" and j["employmentType"] == "FullTime"
        assert j["postedAt"].startswith("2026-12-01T09:30:00"), j["postedAt"]
        assert (j["salaryMin"], j["salaryMax"], j["salaryCurrency"]) == (100000, 150000, "USD") and j["salaryText"] == "$100K – $150K"
        assert j["url"].endswith("/acme/a1") and j["applyUrl"].endswith("/application") and j["descriptionText"] == "Build things."
        assert jobs[1]["remote"] is None and jobs[1]["salaryMin"] is None and jobs[1]["descriptionText"] == ""
        assert set(j) == set(ats.job()), set(j) ^ set(ats.job())
        _, nodesc = await ats.ashby(http, "acme", False)
        assert nodesc[0]["descriptionText"] is None and nodesc[0]["descriptionHtml"] is None
        assert await ats.ashby(http, "missing", False) is None

        CALLS.clear()
        name, jobs, total = await ats.smartrecruiters(http, "Acme", False)
        assert name == "Acme Corp" and total == 150 and len(jobs) == 150 and len(CALLS) == 2, (name, total, len(jobs), CALLS)
        assert jobs == sorted(jobs, key=lambda x: x["postedAt"], reverse=True)
        by = {x["jobId"]: x for x in jobs}
        a, b, c = by["1"], by["2"], by["3"]
        assert a["remote"] is True and a["workplaceType"] == "Remote" and a["location"] == "Pune, MH, in" and a["country"] == "IN"
        assert b["workplaceType"] == "Hybrid" and b["location"] == "Pune, MH, India" and b["locations"] == ["Pune, MH, India"]
        assert c["workplaceType"] == "On-site" and c["remote"] is False
        assert (a["title"], a["department"], a["employmentType"]) == ("Role 1", "Sales", "Full-time")
        assert a["url"] == "https://jobs.smartrecruiters.com/Acme/1" and a["postedAt"].startswith("2026-12-02T08:00:00")
        CALLS.clear()
        _, few, total = await ats.smartrecruiters(http, "Acme", False, limit=5, full=False)
        assert len(CALLS) == 1 and total == 150 and len(few) == 100, (len(CALLS), len(few))  # stops after one page
        d = await ats.smartrecruiters_details(http, dict(a))
        assert d["descriptionText"].split() == ["Job", "Description", "Sell.", "Qualifications", "•", "Talk"], d["descriptionText"]
        assert d["url"].endswith("/Acme/1-role") and d["applyUrl"].endswith("oga=true") and "_ref" not in d
        assert await ats.smartrecruiters(http, "Empty", False) is None
        assert await ats.smartrecruiters(http, "Nope", False) is None


test_detection()
asyncio.run(run())
print("ashby + smartrecruiters fixture tests passed")
