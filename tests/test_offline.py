"""Offline test: the three tools against a fake Greenhouse board (no network)."""
import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp import Client  # noqa: E402

from careers_mcp import server  # noqa: E402

JOBS = {"jobs": [
    {"id": 1, "title": "Senior Data Engineer", "company_name": "Acme", "location": {"name": "Bengaluru, India"},
     "departments": [{"name": "Engineering"}], "first_published": "2026-12-18T10:00:00Z",
     "updated_at": "2026-12-18T10:00:00Z", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
     "content": "&lt;p&gt;Build pipelines.&lt;/p&gt;"},
    {"id": 2, "title": "Account Executive", "company_name": "Acme", "location": {"name": "Remote - US"},
     "departments": [{"name": "Sales"}], "first_published": "2026-10-01T10:00:00Z",
     "updated_at": "2026-10-01T10:00:00Z", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/2"},
    {"id": 3, "title": "Data Analyst", "company_name": "Acme", "location": {"name": "London, UK"},
     "departments": [{"name": "Engineering"}], "first_published": "2026-12-01T10:00:00Z",
     "updated_at": "2026-12-01T10:00:00Z", "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/3"},
]}


def handler(req: httpx.Request) -> httpx.Response:
    u = str(req.url)
    if u.startswith("https://boards-api.greenhouse.io/v1/boards/acme/jobs"):
        return httpx.Response(200, json=JOBS)
    if u.startswith("https://boards-api.greenhouse.io/v1/boards/acme"):
        return httpx.Response(200, json={"name": "Acme"})
    return httpx.Response(404, json={})


server._client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


async def call(c, name, args):
    r = await c.call_tool(name, args)
    assert not r.is_error, r
    return json.loads(r.content[0].text)


async def main():
    async with Client(server.mcp) as c:
        names = sorted(t.name for t in (await c.list_tools()).tools)
        assert names == ["find_job_board", "hiring_summary", "search_jobs"], names
        b = await call(c, "find_job_board", {"company": "greenhouse:acme"})
        assert b["found"] and b["boards"][0]["ats"] == "greenhouse", b
        s = await call(c, "search_jobs", {"company": "greenhouse:acme", "keywords": ["data"]})
        r = s["results"][0]
        assert r["openJobs"] == 3 and [j["title"] for j in r["jobs"]] == ["Senior Data Engineer", "Data Analyst"], r
        s = await call(c, "search_jobs", {"company": "greenhouse:acme", "locations": ["India"],
                                          "include_description": True})
        titles = [j["title"] for j in s["results"][0]["jobs"]]
        assert titles == ["Senior Data Engineer", "Account Executive"], titles  # remote jobs are kept
        assert s["results"][0]["jobs"][0]["description"] == "Build pipelines.", s
        s = await call(c, "search_jobs", {"company": "greenhouse:acme", "posted_within_days": 30, "remote_only": True})
        assert s["results"][0]["returned"] == 0, s
        h = await call(c, "hiring_summary", {"companies": ["greenhouse:acme", "nothing-here-xyz"]})
        a, z = h["companies"]
        assert a["openJobs"] == 3 and a["topDepartments"] == {"Engineering": 2, "Sales": 1}, a
        assert z["found"] is False, z
    print("offline tests passed")


asyncio.run(main())
