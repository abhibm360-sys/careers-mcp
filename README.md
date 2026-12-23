# careers-mcp

[![careers-mcp MCP server](https://glama.ai/mcp/servers/abhibm360-sys/careers-mcp/badges/score.svg)](https://glama.ai/mcp/servers/abhibm360-sys/careers-mcp)

An MCP server that gives Claude, ChatGPT, Cursor or any MCP client **live job openings straight from company career pages**.

It reads the public job-board APIs that applicant tracking systems publish so companies can show their jobs on their own websites:
**Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee and Workday**.

- No API keys and no logins.
- No HTML scraping, and no third-party job aggregator in between.
- The data is the company's own listing at the moment you ask.

## Tools

| Tool | What it does |
|---|---|
| `search_jobs` | Open jobs at one company, newest first. Filters: keywords, excluded words, locations, departments, remote only, posted within N days. Can include the job description. |
| `hiring_summary` | A hiring snapshot for up to 10 companies: open roles, roles matching your keywords, top departments and locations, remote share, and the newest postings. |
| `find_job_board` | Shows which applicant tracking system and board a company uses. |

You can name a company in three ways:
- **Website:** `stripe.com`. The server looks for the board on the company's home and careers pages, then tries the common platforms.
- **Careers URL:** `jobs.lever.co/palantir`, or a Workday address such as `https://salesforce.wd12.myworkdayjobs.com/External_Career_Site`.
- **Platform and board name:** `greenhouse:stripe`.

Workday boards can't be guessed from a company name. Pass the careers URL instead.

## Example prompts

- "Which of these companies is hiring data engineers in India this month: stripe.com, jobs.lever.co/palantir, jobs.ashbyhq.com/openai?"
- "List remote product-design roles at Stripe posted in the last 14 days, with descriptions."
- "Compare engineering hiring at these five competitors and tell me who is growing fastest."

## Install

Requires Python 3.10+.

With [uv](https://docs.astral.sh/uv/), no install step is needed:

```bash
uvx --from git+https://github.com/abhibm360-sys/careers-mcp careers-mcp
```

Or install it with pip:

```bash
pip install "git+https://github.com/abhibm360-sys/careers-mcp.git"
```

### Claude Desktop

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "careers": { "command": "careers-mcp" }
  }
}
```

### Claude Code

```bash
claude mcp add careers -- careers-mcp
```

### Cursor and other clients

Use the stdio command `careers-mcp`.

### Docker

```bash
docker build -t careers-mcp .
docker run -i --rm careers-mcp
```

To serve over Streamable HTTP instead, run `careers-mcp --http --port 8000`. The endpoint is `http://127.0.0.1:8000/mcp`.

## Good to know

- **Workday** rate-limits automated requests across all its sites. So the server sends Workday one request at a time, and big Workday searches take longer. A site that refuses is reported, not retried endlessly.
- **Results are live.** Nothing is cached, and a job closed a minute ago is gone.
- **What "posted" means varies.** Some platforms give the first-published date and others the last update. Each job carries what its platform reports.
- **Respect the data.** The server only reads job postings that companies publish for public display. Use it within each platform's terms.

## Need it hosted, or a different data source?

- **Hosted:** this server's logic also runs as a pay-per-result tool on Apify ([Career Page Jobs Scraper](https://apify.com/abhi_b_m/career-page-jobs-scraper)), with scheduling, "only new jobs" monitoring and exports.
- **Plain HTTP API:** the job-board lookup is also on RapidAPI as [Company Job Board Lookup](https://rapidapi.com/abhibm/api/company-job-board-lookup) (free tier of 100 requests a month; job descriptions come one job at a time from its `/v1/job` endpoint).
- **Custom servers:** I build custom MCP servers for other APIs and internal data: [custom MCP server gig on Fiverr](https://www.fiverr.com/s/qbjpNQd).

## Development

```bash
pip install -e .
python tests/test_offline.py   # fake board, no network
python tests/test_live.py      # real public boards
```

MIT licence.

## Try it on Glama

The [Glama listing](https://glama.ai/mcp/servers/abhibm360-sys/careers-mcp) shows the tools, their quality score, and lets you try the server in the MCP Inspector.
