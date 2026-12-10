"""CGI Spain career portal (Njoyn, session-based HTML) fetched with curl_cffi Chrome impersonation."""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .models import Job, strip_html

log = logging.getLogger(__name__)

# HTML tags to strip before extracting the posting text
PRUNE_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "iframe"}


# ---------------------------------------------------------------------------
# CGI Spain Fetcher (Njoyn platform - session-based HTML career portal)
# ---------------------------------------------------------------------------

CGI_INIT_URL = "https://cgi.njoyn.com/corp/xweb/XWeb.asp?NTKN=c&clid=21001&Page=joblisting"
CGI_POST_URL = "https://cgi.njoyn.com/corp/xweb/xweb.asp?NTKN=c&clid=21001&Page=joblisting"
CGI_BASE_URL = "https://cgi.njoyn.com/corp/xweb/"


def parse_cgi_table(html_text: str, base_url: str = CGI_BASE_URL) -> list[Job]:
    """Parses CGI's Njoyn HTML results table directly and returns Job objects."""
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table")
    if not table:
        return []

    jobs = []
    rows = table.find_all("tr")
    for row in rows[1:]:
        cols = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        # Columns: [0: Job ID, 1: Title, 2: Category, 3: City, 4: Country]
        if len(cols) < 5:
            continue
        job_id, title, category, city, country = cols[0], cols[1], cols[2], cols[3], cols[4]

        # Filter strictly for Spain positions
        if not re.search(r"spain|espa[ñn]a", country, re.I):
            continue

        a = row.find("a", href=True)
        rel_url = a["href"] if a else f"xweb.asp?NTKN=c&clid=21001&Page=JobDetails&Jobid={job_id}"
        full_url = urljoin(base_url, rel_url)
        loc = f"{city}, España" if city else "España"

        jobs.append(Job(
            source="cgi",
            external_id=f"cgi-{job_id}",
            title=title,
            company="CGI",
            url=full_url,
            location=loc,
            description=f"Categoría: {category}. Ubicación: {loc}",
        ))
    return jobs


def _fetch_cgi_sync() -> list[Job]:
    """Synchronous implementation using curl_cffi for anti-bot & session management."""
    from curl_cffi import requests

    session = requests.Session(impersonate="chrome124", timeout=25)
    # Step 1: Establish session cookies on Njoyn
    session.get(CGI_INIT_URL)

    # Step 2: Query for positions in Spain (Country code 'ES')
    post_data = {
        "s": "EnterDate Desc",
        "Inp_country": "ES",
        "inp_Country_CGI": "ES",
        "searchFilled": "1",
        "joblistingsearchbutton": "Search",
    }
    resp = session.post(CGI_POST_URL, data=post_data)
    if resp.status_code != 200:
        log.warning("CGI Njoyn respondió status %s", resp.status_code)
        return []

    jobs = parse_cgi_table(resp.text)

    # Step 3: Fetch detail descriptions for the Spanish positions
    for j in jobs:
        try:
            r_detail = session.get(j.url)
            if r_detail.status_code == 200:
                soup = BeautifulSoup(r_detail.text, "html.parser")
                for tag in soup(PRUNE_TAGS):
                    tag.decompose()
                desc_div = soup.find("div", {"id": "job-description"}) or soup.find("div", class_="description") or soup
                text = strip_html(str(desc_div))
                if text and len(text) > 50:
                    j.description = text[:4000]
        except Exception as e:
            log.debug("No se pudo obtener detalle para %s: %s", j.external_id, e)

    return jobs


async def fetch_cgi(client=None) -> list[Job]:
    """Async wrapper conforming to radar-empleo sources signature: (client) -> list[Job]."""
    try:
        return await asyncio.to_thread(_fetch_cgi_sync)
    except Exception as e:
        log.warning("Error rastreando CGI: %s", e)
        return []
