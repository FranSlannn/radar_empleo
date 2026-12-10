"""Spanish sources: Tecnoempleo, InfoJobs, JobSpy (Indeed, LinkedIn guest search, Glassdoor)
and the ATS many Spanish companies use (Personio, SmartRecruiters, Workable).

Importing this module registers them in sources.SOURCES.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
import xml.etree.ElementTree as ET

import httpx

from .crawler import fetch_cgi
from .models import Job, strip_html
from .sources import ATS_SOURCES, SOURCES, Fetched, log

DEFAULT_SEARCH_TERMS = ["administrador de sistemas", "sysadmin", "devops", "técnico de sistemas",
                        "soporte informático", "cloud engineer"]


def search_terms(profile: dict) -> list[str]:
    return [t for t in (profile.get("search_terms") or DEFAULT_SEARCH_TERMS) if isinstance(t, str)][:30]


DEFAULT_SEARCH_TERMS_EN = ["linux systems administrator", "devops engineer", "site reliability engineer",
                           "technical support engineer", "cloud engineer", "it systems administrator",
                           "application support engineer", "middleware engineer", "production support",
                           "infrastructure operations"]


def search_terms_en(profile: dict) -> list[str]:
    """English titles for international boards (LinkedIn remote, English career sites)."""
    return [t for t in (profile.get("search_terms_en") or DEFAULT_SEARCH_TERMS_EN) if isinstance(t, str)][:40]


def _with_spain(loc: str) -> str:
    if not loc:
        return "España"
    return loc if re.search(r"espa[ñn]a|spain", loc, re.I) else f"{loc}, España"


# --- Tecnoempleo: RSS of the latest offers per technology keyword ---

TECNOEMPLEO_KEYWORDS = ["sysadmin", "linux", "devops", "cloud"]
_TE_FIELD = re.compile(r"<b>(Empresa|Provincia|Población|Descripción):</b>(.*?)(?=<br\s*/?>\s*<b>|$)", re.S)


def parse_tecnoempleo(xml_text: str) -> list[Job]:
    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        link = (item.findtext("link") or "").strip()
        fields = {k: strip_html(v) for k, v in _TE_FIELD.findall(item.findtext("description") or "")}
        prov, town = fields.get("Provincia", ""), fields.get("Población", "")
        if prov.lower() in ("teletrabajo", "remoto"):
            loc = "Remoto, España" + (f" ({town})" if town else "")
        elif prov.lower() in ("hibrido", "híbrido"):
            loc = _with_spain(town) + " (Híbrido)"
        else:
            loc = _with_spain(", ".join(x for x in [town, prov] if x))
        jobs.append(Job(
            source="tecnoempleo",
            external_id=link.rstrip("/").rsplit("/", 1)[-1] or link,
            title=(item.findtext("title") or "").strip(),
            company=fields.get("Empresa", ""),
            url=link,
            location=loc,
            description=fields.get("Descripción", ""),
        ))
    return jobs


async def fetch_tecnoempleo(client: httpx.AsyncClient) -> list[Job]:
    jobs: dict[str, Job] = {}
    for kw in TECNOEMPLEO_KEYWORDS:
        r = await client.get("https://www.tecnoempleo.com/alertas-empleo-rss.php", params={"te": kw})
        r.raise_for_status()
        for j in parse_tecnoempleo(r.text):
            jobs[j.external_id] = j
    return list(jobs.values())


# --- InfoJobs: official API, needs INFOJOBS_CLIENT_ID / INFOJOBS_CLIENT_SECRET ---

def _eur(text) -> int | None:
    m = re.search(r"(\d[\d.]*)", str(text or ""))
    if not m:
        return None
    n = int(m.group(1).replace(".", ""))
    return n * 12 if n < 10000 else n  # monthly figures -> yearly


def parse_infojobs(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("items", []):
        tele = ((j.get("teleworking") or {}).get("value") or "").lower()
        place = ", ".join(x for x in [j.get("city") or "", (j.get("province") or {}).get("value") or ""] if x)
        if "solo teletrabajo" in tele or tele == "teletrabajo":
            loc = "Remoto, España" + (f" ({place})" if place else "")
        elif "híbrido" in tele or "hibrido" in tele:
            loc = _with_spain(place) + " (Híbrido)"
        else:
            loc = _with_spain(place) + (" (Presencial)" if "presencial" in tele else "")
        sal_min = (j.get("salaryMin") or {}).get("value") or ""
        sal_max = (j.get("salaryMax") or {}).get("value") or ""
        sal = j.get("salaryDescription") or (f"{sal_min} – {sal_max}" if sal_min else "")
        jobs.append(Job(
            source="infojobs",
            external_id=str(j.get("id")),
            title=(j.get("title") or "").strip(),
            company=((j.get("author") or {}).get("name") or "").strip(),
            url=j.get("link") or "",
            location=loc,
            description=" ".join(filter(None, [j.get("requirementMin"),
                                               (j.get("experienceMin") or {}).get("value"),
                                               (j.get("category") or {}).get("value")])),
            salary_text="" if "no disponible" in sal.lower() else sal,
            salary_min=_eur(sal_min),
            salary_max=_eur(sal_max),
        ))
    return jobs


def infojobs_enabled() -> bool:
    return bool(os.getenv("INFOJOBS_CLIENT_ID") and os.getenv("INFOJOBS_CLIENT_SECRET"))


async def fetch_infojobs(client: httpx.AsyncClient, profile: dict) -> list[Job]:
    auth = (os.getenv("INFOJOBS_CLIENT_ID", ""), os.getenv("INFOJOBS_CLIENT_SECRET", ""))
    jobs: dict[str, Job] = {}
    for term in search_terms(profile)[:8]:
        for extra in ({"province": "madrid"}, {"province": "toledo"}, {"province": "guadalajara"},
                      {"teleworking": "solo-teletrabajo"}):
            r = await client.get("https://api.infojobs.net/api/9/offer", auth=auth,
                                 params={"q": term, "maxResults": 50, "order": "updated-desc",
                                         "sinceDate": "_7_DAYS", **extra})
            r.raise_for_status()
            for j in parse_infojobs(r.json()):
                jobs[j.external_id] = j
    return list(jobs.values())


# --- JobSpy: Indeed, LinkedIn (public guest search, never logged in), Glassdoor ---

def parse_jobspy(records: list[dict]) -> list[Job]:
    def val(r, k):
        v = r.get(k)
        return None if v is None or (isinstance(v, float) and v != v) else v  # NaN -> None

    jobs = []
    for r in records:
        loc = str(val(r, "location") or "")
        if val(r, "is_remote") and "remot" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        interval = val(r, "interval") or "yearly"
        mult = {"yearly": 1, "monthly": 12, "hourly": 1800, "weekly": 48, "daily": 220}.get(interval, 1)
        lo, hi = val(r, "min_amount"), val(r, "max_amount")
        jobs.append(Job(
            source=str(val(r, "site") or "jobspy"),
            external_id=str(val(r, "id") or val(r, "job_url")),
            title=str(val(r, "title") or "").strip(),
            company=str(val(r, "company") or "").strip(),
            url=str(val(r, "job_url") or ""),
            location=loc,
            description=str(val(r, "description") or "")[:20000],
            salary_min=int(lo * mult) if lo else None,
            salary_max=int(hi * mult) if hi else None,
            salary_text=f"{val(r, 'currency') or ''} {int(lo):,}–{int(hi):,} ({interval})".strip() if lo and hi else "",
        ))
    return jobs


# site -> (how many search terms, results per query). Places come from the
# profile: each accept_onsite_in area is searched on-site, plus a remote
# country-wide search.
JOBSPY_PLAN = {
    "indeed": (12, 25),
    # LinkedIn (guest mode) blocks quickly: keep its query count low
    "linkedin": (3, 20),
    "glassdoor": (4, 20),
}


def _jobspy_locations(site: str, profile: dict) -> list[tuple[str, bool]]:
    areas = [str(a).strip() for a in (profile.get("accept_onsite_in") or []) if str(a).strip()]
    if site == "linkedin":
        return [(f"{a.title()}, Spain", False) for a in areas] + [("Spain", True)]
    if site == "glassdoor":
        return [(a.title(), False) for a in areas]
    return [(a.title(), False) for a in areas] + [("España", True)]
# English titles only where they make sense: international remote searches
JOBSPY_EN = {
    "linkedin": ([("European Union", True), ("Spain", True)], 6),
    "indeed": ([("España", True)], 10),
}


ROTATING_TERMS = {"linkedin": 3}   # extra terms per run, taken in turn from the rest of the list


def rotated_terms(terms: list[str], fixed: int, extra: int, turn: int) -> list[str]:
    """The first `fixed` terms always, plus `extra` of the others in turn, so a site that only
    tolerates a few queries per run still covers the whole list over a few runs."""
    rest = terms[fixed:]
    if not rest or extra <= 0:
        return terms[:fixed]
    start = (turn * extra) % len(rest)
    picked = (rest[start:] + rest[:start])[:extra]
    return terms[:fixed] + picked


def jobspy_queries(site: str, profile: dict, turn: int | None = None) -> list[tuple[str, str, bool]]:
    """(term, place, remote_only) for one site: Spanish terms on Spanish places, English ones on remote EU/Spain."""
    max_terms, _ = JOBSPY_PLAN[site]
    locations = _jobspy_locations(site, profile)
    turn = int(time.time() // 43200) if turn is None else turn     # changes every 12 h
    terms = rotated_terms(search_terms(profile), max_terms, ROTATING_TERMS.get(site, 0), turn)
    queries = [(t, place, remote) for t in terms for place, remote in locations]
    if site in JOBSPY_EN:
        en_places, en_terms = JOBSPY_EN[site]
        queries += [(t, place, remote) for t in search_terms_en(profile)[:en_terms] for place, remote in en_places]
    return queries


async def fetch_jobspy(site: str, profile: dict) -> list[Job]:
    from jobspy import scrape_jobs

    per_query = JOBSPY_PLAN[site][1]
    jobs: dict[str, Job] = {}
    errors = []
    for term, place, remote in jobspy_queries(site, profile):
        try:
            df = await asyncio.to_thread(
                scrape_jobs, site_name=[site], search_term=term, location=place,
                results_wanted=per_query, hours_old=72, country_indeed="spain",
                is_remote=remote, verbose=0)
        except Exception as ex:
            errors.append(f"{type(ex).__name__}: {str(ex)[:120]}")
            continue
        for j in parse_jobspy(df.to_dict("records")):
            jobs[j.external_id] = j
        await asyncio.sleep(3 if site == "linkedin" else 1)  # be gentle: avoid blocks
    if not jobs and errors:
        raise RuntimeError(errors[0])
    return list(jobs.values())


LINKEDIN_DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
_LI_MARKUP = re.compile(r'show-more-less-html__markup[^>]*>(.*?)</div>', re.S)
LINKEDIN_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"}


def parse_linkedin_detail(page: str) -> str:
    m = _LI_MARKUP.search(page)
    return strip_html(m.group(1)) if m else ""


async def linkedin_detail(client: httpx.AsyncClient, job: Job, tries: int = 3, wait: float = 8.0) -> str:
    """Text of one LinkedIn posting from the public guest page (no login). LinkedIn answers
    about half of these with 429 when they come in a row: retry slowly, give up quietly."""
    jid = job.external_id.removeprefix("li-")
    for attempt in range(tries):
        r = await client.get(LINKEDIN_DETAIL.format(jid), headers=LINKEDIN_HEADERS)
        if r.status_code == 200:
            return parse_linkedin_detail(r.text)
        if r.status_code != 429:
            return ""
        if attempt + 1 < tries:
            await asyncio.sleep(wait * (attempt + 1))
    return ""


async def fetch_indeed(client, profile):
    return await fetch_jobspy("indeed", profile)


async def fetch_linkedin(client, profile):
    return await fetch_jobspy("linkedin", profile)


async def fetch_glassdoor(client, profile):
    return await fetch_jobspy("glassdoor", profile)


# --- More ATS used by Spanish companies ---

def parse_personio(slug: str, xml_text: str) -> list[Job]:
    jobs = []
    for p in ET.fromstring(xml_text).iter("position"):
        offices = [p.findtext("office") or ""] + [o.text or "" for o in p.iter("additionalOffice")]
        pid = (p.findtext("id") or "").strip()
        jobs.append(Job(
            source="personio",
            external_id=f"{slug}-{pid}",
            title=(p.findtext("name") or "").strip(),
            company=slug,
            url=f"https://{slug}.jobs.personio.de/job/{pid}",
            location="; ".join(o for o in offices if o),
            description=" ".join(strip_html(d.findtext("value")) for d in p.iter("jobDescription")),
        ))
    return jobs


def parse_smartrecruiters(slug: str, data: dict) -> list[Job]:
    jobs = []
    for j in data.get("content", []):
        loc = j.get("location") or {}
        where = loc.get("fullLocation") or ", ".join(x for x in [loc.get("city"), loc.get("country")] if x)
        if loc.get("remote"):
            where = f"{where} (Remote)"
        elif loc.get("hybrid"):
            where = f"{where} (Hybrid)"
        jobs.append(Job(
            source="smartrecruiters",
            external_id=f"{slug}-{j['id']}",
            title=(j.get("name") or "").strip(),
            company=(j.get("company") or {}).get("name") or slug,
            url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
            location=where,
            description=" ".join(filter(None, [(j.get("function") or {}).get("label"),
                                               (j.get("experienceLevel") or {}).get("label")])),
        ))
    return jobs


def parse_workable(slug: str, data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        locs = [", ".join(x for x in [l.get("city"), l.get("country")] if x) for l in j.get("locations") or []]
        where = "; ".join(l for l in locs if l) or ", ".join(x for x in [j.get("city"), j.get("country")] if x)
        if j.get("telecommuting"):
            where = f"{where} (Remote)" if where else "Remote"
        jobs.append(Job(
            source="workable",
            external_id=f"{slug}-{j.get('shortcode')}",
            title=(j.get("title") or "").strip(),
            company=data.get("name") or slug,
            url=j.get("url") or j.get("shortlink") or "",
            location=where,
            description=strip_html(j.get("description")),
        ))
    return jobs


async def _fetch_per_slug(client, ats: str, slugs: list[str], url_tpl: str, parser, as_json: bool, params=None):
    sem = asyncio.Semaphore(6)

    async def one(slug):
        async with sem:
            try:
                r = await client.get(url_tpl.format(slug=slug), params=params)
                r.raise_for_status()
                return parser(slug, r.json() if as_json else r.text)
            except Exception as e:
                log.warning("%s %s: %s", ats, slug, type(e).__name__)
                return []

    return [j for b in await asyncio.gather(*(one(s) for s in slugs)) for j in b]


async def fetch_personio(client, slugs):
    # Personio boards live on .jobs.personio.de or .jobs.personio.com depending on the tenant
    sem = asyncio.Semaphore(6)

    async def one(slug):
        async with sem:
            for tld in ("de", "com"):
                try:
                    r = await client.get(f"https://{slug}.jobs.personio.{tld}/xml", params={"language": "es"})
                    r.raise_for_status()
                    return parse_personio(slug, r.text)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 404:
                        continue
                    log.warning("personio %s: HTTP %s", slug, e.response.status_code)
                    return []
                except Exception as e:
                    log.warning("personio %s: %s", slug, type(e).__name__)
                    return []
            log.warning("personio %s: sin board en .de ni .com", slug)
            return []

    return [j for b in await asyncio.gather(*(one(s) for s in slugs)) for j in b]


async def fetch_smartrecruiters(client, slugs):
    return await _fetch_per_slug(client, "smartrecruiters", slugs,
                                 "https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                                 parse_smartrecruiters, as_json=True, params={"limit": 100})


async def fetch_workable(client, slugs):
    return await _fetch_per_slug(client, "workable", slugs,
                                 "https://apply.workable.com/api/v1/widget/accounts/{slug}",
                                 parse_workable, as_json=True, params={"details": "true"})


# --- Workday (large employers publish their careers sites on Workday) ---
# companies.yaml entries are "tenant|wdN|site", e.g. "empresa|wd1|EmpresaCareers"

_WD_ENTRY = re.compile(r"^([a-z0-9-]+)\|(wd\d+)\|([A-Za-z0-9_-]+)$")
def _workday_searches(profile: dict) -> list[str]:
    areas = [str(a).strip().title() for a in (profile.get("accept_onsite_in") or []) if str(a).strip()]
    return areas + ["Spain", "España"]


def workday_entries(entries) -> list[tuple[str, str, str]]:
    return [m.groups() for e in (entries or []) if isinstance(e, str) and (m := _WD_ENTRY.match(e.strip()))]


def relevant_title(title: str, profile: dict) -> bool:
    t = title.lower()
    words = list(profile.get("title_keywords") or []) + list(profile.get("search_terms") or [])
    return any(w and w.lower() in t for w in words)


def parse_workday_detail(tenant: str, site: str, info: dict) -> Job:
    locs = [info.get("location") or ""] + list(info.get("additionalLocations") or [])
    loc = "; ".join(l for l in locs if l)
    remote = (info.get("remoteType") or "").lower()
    if "remote" in remote or "teletrabajo" in remote:
        loc += " (Remote)"
    elif "hybrid" in remote or "híbrido" in remote:
        loc += " (Hybrid)"
    return Job(
        source="workday",
        external_id=f"{tenant}-{info.get('jobReqId') or info.get('id')}",
        title=(info.get("title") or "").strip(),
        company=tenant,
        url=info.get("externalUrl") or "",
        location=loc,
        description=strip_html(info.get("jobDescription")),
    )


async def _post_retry(client: httpx.AsyncClient, url: str, retries: int = 3, **kw) -> httpx.Response:
    """POST that waits and retries on 429 (Workday rate-limits a tenant after a burst)."""
    for attempt in range(retries + 1):
        r = await client.post(url, **kw)
        if r.status_code != 429 or attempt == retries:
            return r
        try:
            wait = float(r.headers.get("Retry-After", 5 * (attempt + 1)))
        except ValueError:
            wait = 5.0
        await asyncio.sleep(min(wait, 20))
    return r


async def fetch_workday(client: httpx.AsyncClient, entries, profile: dict) -> list[Job]:
    jobs = Fetched()
    # Workday sits behind Cloudflare: a bare httpx client gets 429 from datacenter IPs,
    # a browser User-Agent passes (verified 2026-12-10).
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
               "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"}
    for tenant, wd, site in workday_entries(entries):
        base = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
        paths: dict[str, str] = {}
        try:
            for text in _workday_searches(profile):
                for offset in range(0, 100, 20):
                    r = await _post_retry(client, f"{base}/jobs", headers=headers,
                                          json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": text})
                    r.raise_for_status()
                    await asyncio.sleep(0.5)    # Workday/Cloudflare answers 429 to bursts
                    postings = r.json().get("jobPostings") or []
                    for p in postings:
                        if p.get("externalPath") and relevant_title(p.get("title") or "", profile):
                            paths[p["externalPath"]] = p.get("title") or ""
                    if len(postings) < 20:
                        break
            # the detail call is the expensive part: only for titles that match your profile
            for path in list(paths)[:60]:
                d = await client.get(base + path, headers=headers)
                if d.status_code == 200:
                    jobs.append(parse_workday_detail(tenant, site, d.json().get("jobPostingInfo") or {}))
                await asyncio.sleep(0.2)
        except Exception as e:
            log.warning("workday %s: %s", tenant, type(e).__name__)
            jobs.errors.append(f"{tenant} {type(e).__name__}")
    return jobs


# --- Amazon (public search API) ---

def parse_amazon(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        jobs.append(Job(
            source="amazon",
            external_id=str(j.get("id_icims") or j.get("id")),
            title=(j.get("title") or "").strip(),
            company=(j.get("company_name") or "Amazon").strip(),
            url="https://www.amazon.jobs" + (j.get("job_path") or ""),
            location=(j.get("normalized_location") or j.get("location") or "").replace(", ESP", ", Spain"),
            description=strip_html(" ".join(filter(None, [j.get("description"), j.get("basic_qualifications"),
                                                          j.get("preferred_qualifications")]))),
        ))
    return jobs


async def fetch_amazon(client: httpx.AsyncClient) -> list[Job]:
    jobs: list[Job] = []
    for offset in range(0, 600, 100):
        r = await client.get("https://www.amazon.jobs/en/search.json",
                             params={"normalized_country_code[]": "ESP", "result_limit": 100,
                                     "offset": offset, "sort": "recent"})
        r.raise_for_status()
        data = r.json()
        jobs += parse_amazon(data)
        if offset + 100 >= int(data.get("hits") or 0):
            break
    return jobs


# --- Capgemini (official LLM/AI JSON API; includes engineering, cloud, infrastructure in Spain) ---

CAPGEMINI_JOBS_URL = "https://www.capgemini.com/wp-json/llm/v1/jobs"


def parse_capgemini(data: dict) -> list[Job]:
    jobs = []
    for it in data.get("items", []):
        jid = str(it.get("id") or "").strip()
        title = (it.get("title") or "").strip()
        if not jid or not title:
            continue
        loc = (it.get("location") or "España").strip()
        loc_full = f"{loc}, España" if "espa" not in loc.lower() and "spain" not in loc.lower() else loc
        url = it.get("html_url") or f"https://www.capgemini.com/jobs/{jid}/"
        brand = it.get("brand") or "Capgemini"
        jobs.append(Job(
            source="capgemini",
            external_id=f"capgemini-{jid}",
            title=title,
            company=brand,
            url=url,
            location=loc_full,
            description=f"{title} en {loc_full}. Marca: {brand}.",
        ))
    return jobs


async def fetch_capgemini(client: httpx.AsyncClient) -> list[Job]:
    """Capgemini official LLM/AI JSON API: 250+ active positions across Spain."""
    all_items = []
    page = 1
    while page <= 10:
        r = await client.get(CAPGEMINI_JOBS_URL, params={"country_code": "es-es", "size": 50, "page": page})
        r.raise_for_status()
        data = r.json()
        items = data.get("items", [])
        if not items:
            break
        all_items.extend(items)
        if page >= data.get("total_pages", 1):
            break
        page += 1

    jobs = parse_capgemini({"items": all_items})
    llm_urls = {f"capgemini-{str(it.get('id') or '').strip()}": it.get("llm_url") for it in all_items}
    sem = asyncio.Semaphore(15)

    async def detail(job: Job) -> None:
        url = llm_urls.get(job.external_id)
        if not url:
            return
        async with sem:
            try:
                res = await client.get(url)
                if res.status_code == 200 and (content := res.json().get("content", "")):
                    job.description = content
            except Exception as ex:
                log.debug("capgemini detalle %s: %s", job.external_id, type(ex).__name__)

    await asyncio.gather(*(detail(j) for j in jobs))
    return jobs


# --- SAP SuccessFactors career sites (RSS) ---
# companies.yaml entries: "host|locale|Nombre", e.g. "careers.empresa.example|es_ES|Empresa"

_SF_ENTRY = re.compile(r"^([a-z0-9.-]+\.[a-z]{2,})\|([a-z]{2}_[A-Z]{2})(?:\|(.+))?$")
_SF_TITLE = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")


def sf_entries(entries) -> list[tuple[str, str, str]]:
    out = []
    for e in entries or []:
        m = _SF_ENTRY.match(str(e).strip())
        if m:
            host, locale, name = m.groups()
            out.append((host, locale, (name or host.split(".")[-2]).strip()))
    return out


def parse_successfactors_rss(xml_text: str, company: str) -> list[Job]:
    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        link = (item.findtext("link") or "").strip()
        m_id = re.search(r"/(\d{5,})/", link)
        if not m_id:   # the "no hay ofertas" placeholder item has no job id
            continue
        raw = (item.findtext("title") or "").strip()
        m = _SF_TITLE.match(raw)
        title, place = (m.group(1), m.group(2)) if m else (raw, "")
        place = re.sub(r",\s*ES$", ", España", place.strip())
        jobs.append(Job(
            source="successfactors",
            external_id=f"{company.lower().replace(' ', '')}-{m_id.group(1)}",
            title=title.strip(),
            company=company,
            url=link.split("?")[0],
            location=place,
            description=strip_html(item.findtext("description")),
        ))
    return jobs


async def fetch_successfactors(client: httpx.AsyncClient, entries, profile: dict) -> list[Job]:
    jobs: dict[str, Job] = {}
    for host, locale, name in sf_entries(entries):
        terms = search_terms_en(profile) if locale.startswith("en") else search_terms(profile)
        for term in terms[:10]:   # one request per term and host: keep the pass short
            try:
                r = await client.get(f"https://{host}/services/rss/job/", params={"locale": locale, "keywords": term})
                r.raise_for_status()
                for j in parse_successfactors_rss(r.text, name):
                    jobs[j.external_id] = j
            except Exception as e:
                log.warning("successfactors %s: %s", host, type(e).__name__)
                break   # this host is down: skip its other terms
            await asyncio.sleep(1)
    return list(jobs.values())


# --- Teamtailor career sites (RSS with every open job): Logicalis España ---
# companies.yaml entries: "host|Nombre", e.g. "careers.es.logicalis.com|Logicalis"

_TT_ENTRY = re.compile(r"^([a-z0-9.-]+\.[a-z]{2,})(?:\|(.+))?$")
_TT_MODE = {"fully": " (Remote)", "hybrid": " (Hybrid)"}


def tt_entries(entries) -> list[tuple[str, str]]:
    out = []
    for e in entries or []:
        m = _TT_ENTRY.match(str(e).strip())
        if m:
            out.append((m.group(1), (m.group(2) or m.group(1).split(".")[-2]).strip()))
    return out


def parse_teamtailor_rss(xml_text: str, company: str) -> list[Job]:
    jobs = []
    for item in ET.fromstring(xml_text).iter("item"):
        places = []
        for loc in item.findall(".//{*}location"):
            places.append(", ".join(x for x in [loc.findtext("{*}city"), loc.findtext("{*}country")] if x))
        place = "; ".join(p for p in places if p)
        mode = _TT_MODE.get((item.findtext("remoteStatus") or "").strip().lower(), "")
        jobs.append(Job(
            source="teamtailor",
            external_id=(item.findtext("guid") or item.findtext("link") or "").strip(),
            title=(item.findtext("title") or "").strip(),
            company=company,
            url=(item.findtext("link") or "").strip(),
            location=(place or "España") + mode,
            description=strip_html(item.findtext("description")),
        ))
    return jobs


async def fetch_teamtailor(client: httpx.AsyncClient, entries, profile: dict) -> list[Job]:
    jobs: list[Job] = []
    for host, name in tt_entries(entries):
        try:
            r = await client.get(f"https://{host}/jobs.rss")
            r.raise_for_status()
            jobs += parse_teamtailor_rss(r.text, name)
        except Exception as e:
            log.warning("teamtailor %s: %s", host, type(e).__name__)
    return jobs


# --- Jobgether: public JSON API meant for AI assistants (allowed in its robots.txt, no key) ---
# Docs: https://jobgether.com/astroapi/ai/jobs/docs . Max 25 per page; offer pages themselves are
# disallowed for crawlers, so we only use what the API returns (no description text).

JOBGETHER_URL = "https://jobgether.com/api/v1/jobs"
JOBGETHER_LOCATIONS = "spain,europe"


def parse_jobgether(data: dict) -> list[Job]:
    jobs = []
    for j in data.get("jobs", []):
        if not j.get("id") or not j.get("title"):
            continue
        place = (j.get("location") or "").strip()
        # "Anywhere" with no Spain/Europe in the list: the label alone does not say who is accepted,
        # so it is kept as a doubtful offer ("región sin especificar") instead of a sure one
        if re.fullmatch(r"Remote,? Anywhere", place, re.I):
            place = "región sin especificar"
        mode = (j.get("remote") or "").strip()
        location = f"{place} (Hybrid)" if "hybrid" in mode.lower() else f"Remote, {place}" if place else "Remote"
        sal_min = sal_max = None
        m = re.fullmatch(r"\s*(\d+)-(\d+)\s*EUR\s*", j.get("salaryRange") or "")
        if m:
            sal_min, sal_max = int(m.group(1)), int(m.group(2))
        jobs.append(Job(
            source="jobgether",
            external_id=str(j["id"]),
            title=j["title"].strip(),
            company=(j.get("company") or "").strip(),
            url=j.get("url") or "",
            location=location,
            description=" ".join(filter(None, [
                *(j.get("jobFunctions") or []), j.get("experience"), j.get("contractType"), j.get("salaryRange")])),
            salary_min=sal_min,
            salary_max=sal_max,
            salary_text=j.get("salaryRange") or "",
        ))
    return jobs


async def fetch_jobgether(client: httpx.AsyncClient, profile: dict) -> list[Job]:
    jobs: dict[str, Job] = {}
    for term in dict.fromkeys(search_terms(profile) + search_terms_en(profile)):
        try:
            r = await client.get(JOBGETHER_URL, params={"keyword": term, "locations": JOBGETHER_LOCATIONS, "limit": 25})
            r.raise_for_status()
            for j in parse_jobgether(r.json()):
                jobs[j.external_id] = j
        except Exception as e:
            log.warning("jobgether %r: %s", term, type(e).__name__)
        await asyncio.sleep(2)   # its robots.txt asks for a 2 s crawl delay
    return list(jobs.values())


# --- Manfred (G, 2026-12-10): public offers via sitemap + __NEXT_DATA__ (robots allows /) ---

def _manfred_text(offer: dict) -> str:
    """Collect the human text of an offer (sections are markdown-ish JSON trees)."""
    parts: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, str) and len(o) >= 40:
            parts.append(o.strip())

    for key in ("requirementsSectionData", "howSectionData", "whereSectionData",
                "whenSectionData", "skillsSectionData", "offerSectionData"):
        walk(offer.get(key) or {})
    seen, out = set(), []
    for t in parts:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return "\n".join(out)[:8000]


def parse_manfred_offer(offer: dict, url: str) -> Job | None:
    if not offer.get("active", True) or str(offer.get("status", "ACTIVE")).upper() != "ACTIVE":
        return None
    cities = ((offer.get("whereSectionData") or {}).get("jobLocationsSummary") or {}).get("trimmedCitiesStr") or ""
    remote = offer.get("remote") or 0
    try:
        remote = int(str(remote).rstrip("%"))
    except ValueError:
        remote = 0
    if remote >= 100:
        loc = "España (Remote)"
    elif remote > 0:
        loc = _with_spain(cities) + " (Híbrido)"
    else:
        loc = _with_spain(cities)
    smin, smax = offer.get("salaryMin") or 0, offer.get("salaryMax") or 0
    return Job(
        source="manfred", external_id=str(offer.get("id") or url.rstrip("/").rsplit("/", 1)[-1]),
        title=(offer.get("title") or "").strip(), company=(offer.get("company") or "").strip(),
        url=url, location=loc, description=_manfred_text(offer),
        salary_min=int(smin) * 1000 or None, salary_max=int(smax) * 1000 or None,
        salary_text=f"{smin}–{smax}K €" if smax else "",
    )


async def fetch_manfred(client: httpx.AsyncClient) -> list[Job]:
    import json as _json
    r = await client.get("https://www.getmanfred.com/sitemap-offers.xml")
    r.raise_for_status()
    urls = re.findall(r"<loc>(https://www\.getmanfred\.com/ofertas-empleo/[^<]+)</loc>", r.text)[:60]
    jobs = []
    for url in urls:
        try:
            page = await client.get(url)
            page.raise_for_status()
            m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', page.text, re.S)
            if not m:
                continue
            offer = _json.loads(m.group(1))["props"]["pageProps"]["offer"]
            job = parse_manfred_offer(offer, url)
            if job:
                jobs.append(job)
        except Exception as e:
            log.warning("manfred %s: %s", url, type(e).__name__)
        await asyncio.sleep(0.5)
    return jobs


# --- Ticjob (G, 2026-12-10): server-rendered search cards (robots allows /esp/busqueda) ---

_TICJOB_CARD = re.compile(r'data-url="(https://ticjob\.es/esp/busqueda/trabajo/[^"]+)"')
_TICJOB_TITLE = re.compile(r'<h2 class="job-title">(.*?)</h2>', re.S)
_TICJOB_COMPANY = re.compile(r'job-card-label-header.*?<h3>(.*?)</h3>', re.S)
_TICJOB_LOCATION = re.compile(r'location-field">\s*<p>(.*?)</p>', re.S)
_TICJOB_DESC = re.compile(r'class="job-description">(.*?)(?:</div>\s*</div>|$)', re.S)
_TICJOB_SALARY = re.compile(r"(\d[\d.]*)\s*[-–]\s*(\d[\d.]*)\s*EUR|Salario[^<]*?(\d[\d.]*)", re.I)


def parse_ticjob_cards(html_text: str) -> list[Job]:
    jobs = []
    starts = [m.start() for m in _TICJOB_CARD.finditer(html_text)]
    for i, start in enumerate(starts):
        card = html_text[start:starts[i + 1] if i + 1 < len(starts) else start + 6000]
        url = _TICJOB_CARD.search(card).group(1)
        title_m = _TICJOB_TITLE.search(card)
        title = strip_html(title_m.group(1)) if title_m else ""
        comp_m = _TICJOB_COMPANY.search(card)
        company = strip_html(comp_m.group(1)) if comp_m else ""
        loc_m = _TICJOB_LOCATION.search(card)
        loc_raw = strip_html(loc_m.group(1)) if loc_m else ""
        desc_m = _TICJOB_DESC.search(card)
        text = strip_html(desc_m.group(1)) if desc_m else strip_html(card)
        sal = _TICJOB_SALARY.search(text)
        smin = smax = None
        sal_text = ""
        if sal:
            sal_text = sal.group(0)
            nums = [int(g.replace(".", "")) for g in sal.groups() if g]
            nums = [n * 1000 if n < 1000 else n for n in nums]  # "36 - 42.000 EUR"
            if len(nums) >= 2:
                smin, smax = min(nums), max(nums)
            elif nums:
                smax = nums[0]
        loc = "España (Remote)" if re.search(r"remoto|teletrabajo", loc_raw, re.I) else _with_spain(loc_raw)
        jobs.append(Job(
            source="ticjob", external_id=url.rstrip("/").rsplit("/", 1)[-1],
            title=title, company=company, url=url, location=loc,
            description=text[:4000], salary_min=smin, salary_max=smax, salary_text=sal_text,
        ))
    return [j for j in jobs if j.title]


async def fetch_ticjob(client: httpx.AsyncClient, profile: dict) -> list[Job]:
    jobs: dict[str, Job] = {}
    for term in search_terms(profile)[:8]:
        try:
            r = await client.get("https://ticjob.es/esp/busqueda",
                                 params={"keywords": term, "keywords_options": "OR"})
            r.raise_for_status()
            for j in parse_ticjob_cards(r.text):
                jobs[j.external_id] = j
        except Exception as e:
            log.warning("ticjob %r: %s", term, type(e).__name__)
        await asyncio.sleep(1)
    return list(jobs.values())


SOURCES.update({
    "manfred": (fetch_manfred, 360),
    "ticjob": (fetch_ticjob, 360),
    "jobgether": (fetch_jobgether, 120),
    "tecnoempleo": (fetch_tecnoempleo, 30),
    "infojobs": (fetch_infojobs, 30),
    "indeed": (fetch_indeed, 720),
    "linkedin": (fetch_linkedin, 720),
    "glassdoor": (fetch_glassdoor, 360),
    "personio": (fetch_personio, 30),
    "smartrecruiters": (fetch_smartrecruiters, 30),
    "workable": (fetch_workable, 30),
    "workday": (fetch_workday, 120),
    "amazon": (fetch_amazon, 120),
    "successfactors": (fetch_successfactors, 120),
    "teamtailor": (fetch_teamtailor, 60),
    "cgi": (fetch_cgi, 360),
    "capgemini": (fetch_capgemini, 120),
})
ATS_SOURCES |= {"personio", "smartrecruiters", "workable"}
PROFILE_SOURCES = {"infojobs", "indeed", "linkedin", "glassdoor", "jobgether", "ticjob"}
# need both their companies.yaml entries and the profile
CONFIG_SOURCES = {"workday", "successfactors", "teamtailor"}
# only run when configured; skipped silently otherwise
SOURCE_ENABLED = {"infojobs": infojobs_enabled}
