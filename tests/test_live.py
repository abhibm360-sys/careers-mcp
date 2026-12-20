"""Live smoke test against real public job boards (run in CI; needs internet)."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp import Client  # noqa: E402

from careers_mcp import server  # noqa: E402

CASES = [
    ("stripe.com", "greenhouse"),
    ("jobs.lever.co/palantir", "lever"),
    ("jobs.ashbyhq.com/openai", "ashby"),
    ("smartrecruiters:BoschGroup", "smartrecruiters"),
    ("https://salesforce.wd12.myworkdayjobs.com/External_Career_Site", "workday"),
]


async def main():
    ok = 0
    async with Client(server.mcp) as c:
        for company, ats in CASES:
            r = await c.call_tool("search_jobs", {"company": company, "keywords": ["engineer"], "max_results": 3})
            data = json.loads(r.content[0].text)
            res = (data.get("results") or [{}])[0]
            good = data.get("found") and res.get("ats") == ats and (res.get("openJobs") or 0) > 0
            ok += bool(good)
            print(f"{'PASS' if good else 'FAIL'} {company}: {res.get('companyName')} on {res.get('ats')}, "
                  f"{res.get('openJobs')} open, {res.get('returned')} returned "
                  f"{[j['title'] for j in res.get('jobs', [])]} {res.get('error', '')}")
        h = await c.call_tool("hiring_summary", {"companies": ["stripe.com", "jobs.lever.co/palantir"],
                                                 "keywords": ["data"]})
        hs = json.loads(h.content[0].text)
        for row in hs["companies"]:
            print("SUMMARY", row.get("companyName"), row.get("openJobs"), row.get("matching"), row.get("topDepartments"))
        ok += all(row.get("openJobs", 0) > 0 and list(row.get("topDepartments") or {}) != ["Unspecified"]
                  for row in hs["companies"])
    print(f"{ok}/{len(CASES) + 1} live checks passed")
    # Boards change and Workday rate-limits; one miss is tolerated.
    sys.exit(0 if ok >= len(CASES) else 1)


asyncio.run(main())
