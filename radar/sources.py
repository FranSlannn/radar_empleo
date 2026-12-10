"""Job sources. Each fetcher takes an httpx.AsyncClient and returns list[Job].

Only official/public JSON endpoints are used: no HTML scraping, no logins.
"""
from __future__ import annotations

import asyncio
import logging
import re

import httpx

from .models import Job, strip_html

log = logging.getLogger(__name__)

USER_AGENT = "radar-empleo/0.1 (personal job alerts)"


# --- parsers (pure: JSON in, Jobs out; tested with recorded payloads) ---

def parse_greenhouse(slug: str, data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(Job(
            source="greenhouse",
            external_id=f"{slug}-{j['id']}",
            title=j.get("title", "").strip(),
            company=data.get("_company") or slug,
            url=j.get("absolute_url", ""),
            location=(j.get("location") or {}).get("name", ""),
            description=strip_html(j.get("content")),
        ))
    return jobs


def parse_lever(slug: str, data: list) -> list[Job]:
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or [cats.get("location") or ""]
        loc = ", ".join(l for l in locs if l)
        if j.get("workplaceType"):
            loc = f"{loc} ({j['workplaceType']})" if loc else j["workplaceType"]
        sal = j.get("salaryRange") or {}
        desc = " ".join(filter(None, [
            j.get("descriptionPlain", ""),
            " ".join(strip_html(l.get("content")) for l in j.get("lists", [])),
            j.get("additionalPlain", ""),
        ]))
        jobs.append(Job(
            source="lever",
            external_id=f"{slug}-{j['id']}",
            title=j.get("text", "").strip(),
            company=slug,
            url=j.get("hostedUrl", ""),
            location=loc,
            description=desc,
            salary_min=_annual(sal.get("min"), sal.get("interval")),
            salary_max=_annual(sal.get("max"), sal.get("interval")),
            salary_text=_salary_text(sal),
        ))
    return jobs


def parse_remoteok(data: list) -> list[Job]:
    jobs = []
    for j in data:
        if "id" not in j or "position" not in j:  # first element is a legal notice
            continue
        jobs.append(Job(
            source="remoteok",
            external_id=str(j["id"]),
            title=j.get("position", "").strip(),
            company=j.get("company", "").strip(),
            url=j.get("url") or j.get("apply_url", ""),
            location=j.get("location", "") or "",
            description=strip_html(j.get("description")) + " " + " ".join(j.get("tags") or []),
            salary_min=j.get("salary_min") or None,
            salary_max=j.get("salary_max") or None,
        ))
    return jobs


def parse_remotive(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(Job(
            source="remotive",
            external_id=str(j["id"]),
            title=j.get("title", "").strip(),
            company=j.get("company_name", "").strip(),
            url=j.get("url", ""),
            location=j.get("candidate_required_location", "") or "",
            description=strip_html(j.get("description")),
            salary_text=j.get("salary", "") or "",
        ))
    return jobs


def parse_ashby(slug: str, data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [
            (s.get("location") or "") for s in j.get("secondaryLocations") or []
        ]
        loc = "; ".join(l for l in locs if l)
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        jobs.append(Job(
            source="ashby",
            external_id=f"{slug}-{j['id']}",
            title=j.get("title", "").strip(),
            company=slug,
            url=j.get("jobUrl", ""),
            location=loc,
            description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
            salary_text=comp,
        ))
    return jobs


def parse_himalayas(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        restr = j.get("locationRestrictions") or []
        cur = j.get("currency") or ""
        lo, hi = j.get("minSalary"), j.get("maxSalary")
        jobs.append(Job(
            source="himalayas",
            external_id=str(j.get("guid") or j.get("applicationLink")),
            title=(j.get("title") or "").strip(),
            company=(j.get("companyName") or "").strip(),
            url=j.get("applicationLink") or j.get("guid") or "",
            # Himalayas lists no restriction when a job is open worldwide
            location="Remote, " + (", ".join(restr) if restr else "Worldwide"),
            description=strip_html(j.get("description")) + " " + " ".join(j.get("categories") or []),
            salary_min=int(lo) if lo else None,
            salary_max=int(hi) if hi else None,
            salary_text=f"{cur} {int(lo):,}–{int(hi):,}" if lo and hi else "",
        ))
    return jobs


def parse_wwr(xml_text: str) -> list[Job]:
    import xml.etree.ElementTree as ET

    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        raw_title = (item.findtext("title") or "").strip()
        company, _, title = raw_title.partition(":")
        if not title:
            company, title = "", raw_title
        region = (item.findtext("region") or "").strip()
        link = (item.findtext("link") or "").strip()
        jobs.append(Job(
            source="weworkremotely",
            external_id=(item.findtext("guid") or link).strip(),
            title=title.strip(),
            company=company.strip(),
            url=link,
            location=f"Remote, {region}" if region else "Remote",
            description=strip_html(item.findtext("description")),
        ))
    return jobs


_HN_TITLE_HINT = re.compile(r"\b(?:remote|engineer|developer|devops|sre|admin|support|ops)\b", re.I)


def parse_hn_comments(story: dict) -> list[Job]:
    """Top-level comments of an 'Ask HN: Who is hiring?' thread.
    Convention: first line is 'Company | Role | Location | Remote | ...'."""
    jobs = []
    for c in story.get("children") or []:
        text = c.get("text") or ""
        if not text or c.get("author") is None:
            continue
        first = strip_html(re.split(r"<p>|\n", text, maxsplit=1)[0])
        parts = [p.strip() for p in first.split("|") if p.strip()]
        if len(parts) < 2 or not _HN_TITLE_HINT.search(first):
            continue
        body = strip_html(text)
        jobs.append(Job(
            source="hn",
            external_id=str(c["id"]),
            title=" | ".join(parts[1:3]),
            company=parts[0][:80],
            url=f"https://news.ycombinator.com/item?id={c['id']}",
            location=" | ".join(parts[1:]),
            description=body[:4000],
        ))
    return jobs


def _annual(value, interval) -> int | None:
    if not value:
        return None
    mult = {"per-hour-wage": 2000, "per-month-salary": 12}.get(interval or "", 1)
    return int(value * mult)


def _salary_text(sal: dict) -> str:
    if not sal.get("min"):
        return ""
    return f"{sal.get('currency', '')} {sal['min']:,}–{sal.get('max', 0):,}".strip()


# --- fetchers ---

async def _get_json(client: httpx.AsyncClient, url: str, **params):
    r = await client.get(url, params=params or None)
    r.raise_for_status()
    return r.json()


ATS_ENDPOINTS = {
    # Greenhouse: the list comes without text (thousands of postings, ~50 MB per pass otherwise);
    # the description is fetched per job only for the new ones (see greenhouse_detail).
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", {}, parse_greenhouse),
    "lever": ("https://api.lever.co/v0/postings/{slug}", {"mode": "json"}, parse_lever),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", {"includeCompensation": "true"}, parse_ashby),
}


async def greenhouse_detail(client: httpx.AsyncClient, job: Job) -> str:
    """Full text of one Greenhouse posting (the list endpoint no longer returns it)."""
    slug, _, jid = job.external_id.rpartition("-")
    data = await _get_json(client, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}")
    return strip_html(data.get("content"))


class Fetched(list):
    """Jobs from a multi-board source plus what failed on the way: fetch_all turns `errors` into
    a failed run so a half-broken source still trips the health alert."""
    errors: list[str]

    def __init__(self, jobs=(), errors=()):
        super().__init__(jobs)
        self.errors = list(errors)


async def fetch_ats(client: httpx.AsyncClient, ats: str, slugs: list[str]) -> list[Job]:
    url_tpl, params, parser = ATS_ENDPOINTS[ats]
    sem = asyncio.Semaphore(8)
    errors: list[str] = []

    async def one(slug: str) -> list[Job]:
        async with sem:
            try:
                data = await _get_json(client, url_tpl.format(slug=slug), **params)
            except httpx.HTTPStatusError as e:
                log.warning("%s %s: HTTP %s (¿slug incorrecto?)", ats, slug, e.response.status_code)
                errors.append(f"{slug} HTTP {e.response.status_code}")
                return []
            except httpx.HTTPError as e:
                log.warning("%s %s: %s", ats, slug, type(e).__name__)
                errors.append(f"{slug} {type(e).__name__}")
                return []
            return parser(slug, data)

    return Fetched((j for batch in await asyncio.gather(*(one(s) for s in slugs)) for j in batch), errors)


async def fetch_greenhouse(client, slugs):
    return await fetch_ats(client, "greenhouse", slugs)


async def fetch_lever(client, slugs):
    return await fetch_ats(client, "lever", slugs)


async def fetch_ashby(client, slugs):
    return await fetch_ats(client, "ashby", slugs)


async def fetch_himalayas(client: httpx.AsyncClient) -> list[Job]:
    # newest first; 5 pages of 20 cover the last several hours
    jobs = []
    for offset in range(0, 100, 20):
        jobs += parse_himalayas(await _get_json(client, "https://himalayas.app/jobs/api", limit=20, offset=offset))
        await asyncio.sleep(0.5)
    return jobs


WWR_FEEDS = ["remote-devops-sysadmin-jobs", "remote-customer-support-jobs", "remote-back-end-programming-jobs"]


async def fetch_wwr(client: httpx.AsyncClient) -> list[Job]:
    jobs = []
    for feed in WWR_FEEDS:
        r = await client.get(f"https://weworkremotely.com/categories/{feed}.rss")
        r.raise_for_status()
        jobs += parse_wwr(r.text)
    return jobs


async def fetch_hn(client: httpx.AsyncClient) -> list[Job]:
    found = await _get_json(client, "https://hn.algolia.com/api/v1/search_by_date",
                            tags="story,author_whoishiring", query="who is hiring", hitsPerPage=5)
    hits = [h for h in found.get("hits", []) if "who is hiring" in (h.get("title") or "").lower()]
    if not hits:
        return []
    story = await _get_json(client, f"https://hn.algolia.com/api/v1/items/{hits[0]['objectID']}")
    return parse_hn_comments(story)


async def fetch_remoteok(client: httpx.AsyncClient) -> list[Job]:
    return parse_remoteok(await _get_json(client, "https://remoteok.com/api"))


REMOTIVE_CATEGORIES = ["devops", "customer-support"]


async def fetch_remotive(client: httpx.AsyncClient) -> list[Job]:
    jobs = []
    for cat in REMOTIVE_CATEGORIES:
        jobs += parse_remotive(await _get_json(client, "https://remotive.com/api/remote-jobs", category=cat))
    return jobs


# --- small remote boards with open JSON APIs: Working Nomads, Jobicy, Landing.jobs ---

def _remote_loc(place: str) -> str:
    place = (place or "").strip()
    return f"Remote, {place}" if place else "Remote"


def parse_workingnomads(data: list) -> list[Job]:
    jobs = []
    for j in data:
        url = j.get("url") or ""
        m = re.search(r"/job/go/(\d+)", url)
        jobs.append(Job(
            source="workingnomads",
            external_id=m.group(1) if m else url,
            title=(j.get("title") or "").strip(),
            company=(j.get("company_name") or "").strip(),
            url=url,
            location=_remote_loc(j.get("location")),
            description=strip_html(j.get("description")) + " " + (j.get("tags") or ""),
        ))
    return jobs


def parse_jobicy(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        geo = j.get("jobGeo")
        jobs.append(Job(
            source="jobicy",
            external_id=str(j["id"]),
            title=(j.get("jobTitle") or "").strip(),
            company=(j.get("companyName") or "").strip(),
            url=j.get("url") or "",
            location=_remote_loc(", ".join(geo) if isinstance(geo, list) else geo),
            description=strip_html(j.get("jobDescription") or j.get("jobExcerpt")),
        ))
    return jobs


def parse_landing(data: list) -> list[Job]:
    jobs = []
    for j in data:
        url = j.get("url") or ""
        m = re.search(r"/at/([^/]+)/", url)
        places = [", ".join(x for x in [l.get("city"), l.get("country_code")] if x) for l in j.get("locations") or []]
        text = " ".join(strip_html(j.get(k)) for k in ("role_description", "main_requirements", "nice_to_have"))
        jobs.append(Job(
            source="landing",
            external_id=str(j["id"]),
            title=(j.get("title") or "").strip(),
            company=(m.group(1).replace("-", " ").title() if m else ""),
            url=url,
            location=_remote_loc("; ".join(p for p in places if p)) if j.get("remote") else "; ".join(places),
            description=text + " " + " ".join(j.get("tags") or []),
        ))
    return jobs


def parse_arbeitnow(data: dict) -> list[Job]:
    """Arbeitnow lists mostly on-site jobs in Germany; only the remote ones are useful from Spain."""
    jobs = []
    for j in data.get("data", []):
        if not j.get("remote"):
            continue
        jobs.append(Job(
            source="arbeitnow",
            external_id=j.get("slug") or j.get("url", ""),
            title=(j.get("title") or "").strip(),
            company=(j.get("company_name") or "").strip(),
            url=j.get("url") or "",
            location=_remote_loc(j.get("location")),
            description=strip_html(j.get("description")) + " " + " ".join(j.get("tags") or []),
        ))
    return jobs


async def fetch_arbeitnow(client: httpx.AsyncClient) -> list[Job]:
    jobs: dict[str, Job] = {}
    for page in (1, 2):
        for j in parse_arbeitnow(await _get_json(client, "https://www.arbeitnow.com/api/job-board-api", page=page)):
            jobs[j.external_id] = j
        await asyncio.sleep(1)
    return list(jobs.values())


async def fetch_workingnomads(client: httpx.AsyncClient) -> list[Job]:
    return parse_workingnomads(await _get_json(client, "https://www.workingnomads.com/api/exposed_jobs/"))


JOBICY_QUERIES = [{"geo": "spain"}, {"geo": "europe"}, {"tag": "linux"}, {"industry": "supporting"}]


async def fetch_jobicy(client: httpx.AsyncClient) -> list[Job]:
    jobs: dict[str, Job] = {}
    for q in JOBICY_QUERIES:
        for j in parse_jobicy(await _get_json(client, "https://jobicy.com/api/v2/remote-jobs", count=50, **q)):
            jobs[j.external_id] = j
        await asyncio.sleep(1)
    return list(jobs.values())


async def fetch_landing(client: httpx.AsyncClient) -> list[Job]:
    return parse_landing(await _get_json(client, "https://landing.jobs/api/v1/jobs", limit=100, remote="true"))


def parse_rwfa(xml_text: str) -> list[Job]:
    """Real Work From Anywhere: only work-from-anywhere roles, so always eligible from Spain."""
    import xml.etree.ElementTree as ET

    # The feed leaves bare "&" in enclosure URLs, which breaks a strict XML parser.
    xml_text = re.sub(r"&(?!#?\w+;)", "&amp;", xml_text)
    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        link = (item.findtext("link") or "").strip()
        company = (item.findtext("author") or "").strip()
        title = (item.findtext("title") or "").strip()
        if company and title.endswith(f" at {company}"):
            title = title[: -len(company) - 4]
        jobs.append(Job(
            source="realworkfromanywhere",
            external_id=(item.findtext("guid") or link).strip(),
            title=title.strip(),
            company=company,
            url=link,
            location="Remote, Anywhere",
            description=strip_html(item.findtext("description")),
        ))
    return jobs


async def fetch_rwfa(client: httpx.AsyncClient) -> list[Job]:
    r = await client.get("https://www.realworkfromanywhere.com/rss.xml")
    r.raise_for_status()
    return parse_rwfa(r.text)


def parse_jobscollider(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        locs = j.get("locations") or []
        lo, hi = (int(float(j.get(k) or 0)) or None for k in ("salary_min", "salary_max"))
        jobs.append(Job(
            source="jobscollider",
            external_id=str(j.get("id") or j.get("url", "")),
            title=(j.get("title") or "").strip(),
            company=(j.get("company_name") or "").strip(),
            url=j.get("url") or "",
            location=_remote_loc(", ".join(locs) if isinstance(locs, list) else str(locs)),
            description=strip_html(j.get("description")),
            salary_min=lo,
            salary_max=hi,
        ))
    return jobs


# The free API is public but asks for credit (each job links back to them) and has a 24 h delay.
JOBSCOLLIDER_CATEGORIES = ["devops", "cybersecurity", "customer_service", "software_development"]


async def fetch_jobscollider(client: httpx.AsyncClient) -> list[Job]:
    jobs: dict[str, Job] = {}
    for cat in JOBSCOLLIDER_CATEGORIES:
        for j in parse_jobscollider(await _get_json(client, "https://jobscollider.com/api/search-jobs", category=cat)):
            jobs[j.external_id] = j
        await asyncio.sleep(1)
    return list(jobs.values())


# name -> (fetcher needing companies?, min minutes between runs)
# Remotive asks for at most ~4 requests/day, so it runs every 6h.
SOURCES = {
    "greenhouse": (fetch_greenhouse, 20),
    "lever": (fetch_lever, 20),
    "remoteok": (fetch_remoteok, 30),
    "remotive": (fetch_remotive, 360),
    "ashby": (fetch_ashby, 20),
    "himalayas": (fetch_himalayas, 90),  # F6 (2026-12-10): high volume, low yield (2.552 discards / 1 applied)
    "weworkremotely": (fetch_wwr, 30),
    "hn": (fetch_hn, 180),
    "workingnomads": (fetch_workingnomads, 60),
    "jobicy": (fetch_jobicy, 120),
    "landing": (fetch_landing, 180),
    "arbeitnow": (fetch_arbeitnow, 120),
    "realworkfromanywhere": (fetch_rwfa, 180),
    "jobscollider": (fetch_jobscollider, 180),
}
ATS_SOURCES = {"greenhouse", "lever", "ashby"}


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT}, follow_redirects=True)


_SLUG_RE = re.compile(r"^[a-z0-9_-]+$", re.I)


def valid_slugs(slugs) -> list[str]:
    return [s for s in (slugs or []) if isinstance(s, str) and _SLUG_RE.match(s)]


# --- remote-es/remotes seed: companies that hire fully remote with Spanish contracts ---
# Their README links each company's board; we extract the ATS slugs so Radar polls those
# boards too. Every company on the list hires from Spain, so eligibility is high-signal.

REMOTE_ES_README = "https://raw.githubusercontent.com/remote-es/remotes/master/README.md"

_REMOTE_ES_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards|boards\.eu)\.greenhouse\.io/([A-Za-z0-9_-]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([A-Za-z0-9_-]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_-]+)"),
    "workable": re.compile(r"apply\.workable\.com/([A-Za-z0-9_-]+)"),
    # SmartRecruiters company ids keep their case in the API path
    "smartrecruiters": re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"),
    "personio": re.compile(r"([A-Za-z0-9-]+)\.jobs\.personio\.(?:de|com)"),
}
_REMOTE_ES_TEAMTAILOR = re.compile(r"([A-Za-z0-9.-]+\.teamtailor\.com)")


def parse_remote_es_boards(text: str) -> dict:
    """ATS slugs linked from the remote-es README, per ATS. Pure: text in, boards out."""
    boards = {}
    for ats, rx in _REMOTE_ES_PATTERNS.items():
        found = rx.findall(text or "")
        boards[ats] = sorted(set(found)) if ats == "smartrecruiters" else sorted({s.lower() for s in found})
    boards["teamtailor"] = sorted({h.lower() for h in _REMOTE_ES_TEAMTAILOR.findall(text or "")})
    return boards


async def fetch_remote_es_boards(client: httpx.AsyncClient) -> dict:
    r = await client.get(REMOTE_ES_README)
    r.raise_for_status()
    return parse_remote_es_boards(r.text)


def merge_remote_es_boards(companies: dict, boards: dict) -> dict:
    """Copy of companies with the remote-es slugs merged in (deduped, case-insensitive)."""
    merged = {k: list(v) if isinstance(v, list) else v for k, v in (companies or {}).items()}
    for ats in ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "personio"):
        have = {str(s).lower() for s in merged.get(ats) or []}
        add = [s for s in boards.get(ats) or [] if s.lower() not in have]
        if add:
            merged[ats] = list(merged.get(ats) or []) + add
    tt = list(merged.get("teamtailor") or [])
    have_hosts = {str(e).split("|")[0].strip().lower() for e in tt}
    for host in boards.get("teamtailor") or []:
        if host.lower() not in have_hosts:
            tt.append(f"{host}|{host.split('.')[0].replace('-', ' ').title()}")
    if tt:
        merged["teamtailor"] = tt
    return merged
