"""Decide whether a job can be done from Spain, and score it against the profile."""
from __future__ import annotations

import re

from .models import Job


def _rx(*words: str) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I)


SPAIN = _rx("spain", "españa", "espana", "madrid", "barcelona", "valencia", "sevilla", "seville",
            "malaga", "málaga", "bilbao", "zaragoza", "alicante", "iberia")
OPEN_REGION = _rx("worldwide", "anywhere", "global", "globally", "europe", "european union", "eu",
                  "emea", "cet", "cest", "gmt\\+1", "utc\\+1", "international", "all countries")
WORLDWIDE = _rx("worldwide", "anywhere", "global", "globally", "home based", "home-based")
REMOTE = _rx("remote", "remotely", "remoto", "teletrabajo", "work from home", "wfh", "distributed")
ONSITE = _rx("on-?site", "in-?office", "hybrid", "híbrido")
# Regions that exclude Spain when they are the only thing listed
OTHER_REGION = _rx("amer", "us", "usa", "u\\.s\\.?", "united states", "america", "americas", "north america",
                   "canada", "latam", "latin america", "apac", "asia", "india", "australia",
                   "uk", "united kingdom", "brazil", "mexico", "philippines", "israel")
# "Austin, TX" / "Toronto, ON": case-sensitive, and without DE/SK/NL (Germany, Slovakia, Netherlands)
US_STATE = re.compile(
    r"[A-Za-z .]+, (?:AL|AK|AZ|AR|CA|CO|CT|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND"
    r"|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|ON|QC|BC|AB|MB|NS|NB)(?![A-Za-z])")
# EU / EEA / Switzerland (Spain is handled before): a remote offer that lists one of these is worth a look
EU_COUNTRY = _rx("austria", "belgium", "bulgaria", "croatia", "cyprus", "czech(?: republic|ia)", "denmark", "estonia",
                 "finland", "france", "germany", "deutschland", "greece", "hungary", "ireland", "italy", "latvia",
                 "lithuania", "luxembourg", "malta", "(?:the )?netherlands", "poland", "portugal", "romania",
                 "slovakia", "slovenia", "sweden", "switzerland", "norway", "iceland", "eea", "dach", "nordics",
                 "benelux", "baltics")
EU_CODE = re.compile(r"(?:^|[,;(/-]\s*)(?:AT|BE|BG|HR|CY|CZ|DK|EE|FI|FR|DE|GR|HU|IE|IT|LV|LT|LU|MT|NL|PL|PT|RO|SK|SI|SE|CH|NO)(?![A-Za-z])")
# US-based remote offers: only worth a look when the text says candidates from anywhere are welcome
US_LOC = _rx("united states", "usa", "u\\.s\\.", "estados unidos", "us")
OPEN_TO_ALL = _rx(
    # specific phrases only: a bare "worldwide" or "anywhere" shows up in every company blurb
    "(?:hir(?:e|es|ing)|candidates?|remote|work(?:ing)?) (?:from )?(?:anywhere|worldwide|globally)",
    "(?:anywhere|worldwide) remote", "anywhere in the world",
    "international candidates", "open to international", "outside (?:of )?the (?:us|u\\.s\\.|united states)",
    "any country", "candidates from (?:any|all|outside)", "regardless of (?:location|country)", "global remote",
)
# Phrases in the description that rule Spain out
DESC_BLOCK = _rx(
    "must (?:be )?(?:located|based|reside|residing) in the (?:us|u\\.s\\.|united states)",
    "(?:authori[sz]ed|eligible) to work in the (?:us|u\\.s\\.|united states)",
    "us citizens? only", "u\\.s\\. citizens?hip", "security clearance", "green card",
    "us[- ]based (?:only|candidates)", "within the (?:us|united states) only",
    "(?:pst|pacific|est|eastern) (?:time )?(?:hours|time zone) required",
)


# Optional place gazetteers: a profile area name expands to these places.
# Add your own regions here; unknown areas fall back to matching the name itself.
# "madrid" expands to the Comunidad de Madrid.
AREA_PLACES = {
    "madrid": ["madrid", "comunidad de madrid", "community of madrid", "alcobendas", "las rozas",
               "pozuelo", "pozuelo de alarcón", "tres cantos", "getafe", "leganés", "leganes",
               "alcalá de henares", "alcala de henares", "boadilla del monte", "majadahonda",
               "san sebastián de los reyes", "san sebastian de los reyes", "móstoles", "mostoles",
               "fuenlabrada", "alcorcón", "alcorcon", "torrejón de ardoz", "torrejon de ardoz",
               "coslada", "san fernando de henares", "rivas-vaciamadrid", "rivas", "villaviciosa de odón",
               "collado villalba", "aranjuez", "parla", "valdemoro", "arroyomolinos", "pinto",
               "humanes", "griñón", "navalcarnero", "colmenar viejo", "alcobendas", "san agustín del guadalix"],
}


def local_area_rx(areas) -> re.Pattern | None:
    places: list[str] = []
    for a in areas or []:
        places += AREA_PLACES.get(str(a).lower(), [str(a).lower()])
    return _rx(*map(re.escape, places)) if places else None


def classify_eligibility(job: Job, local_area: re.Pattern | None = None) -> tuple[str, str]:
    """Return ("ok"|"maybe"|"no", reason). local_area: places where on-site/hybrid is accepted."""
    loc = job.location or ""
    desc = job.description or ""
    title = job.title or ""

    if DESC_BLOCK.search(desc):
        return "no", "la descripción exige estar/trabajar en EE. UU."

    loc_remote = bool(REMOTE.search(loc) or REMOTE.search(title))
    if local_area is not None and local_area.search(loc):
        mode = {"remote": "remoto", "hybrid": "híbrido"}.get(job.work_mode, "presencial")
        return "ok", f"en tu zona ({mode})"
    if SPAIN.search(loc):
        if loc_remote or job.work_mode == "remote":
            return "ok", "remoto desde España"
        if re.fullmatch(r"\s*(spain|españa|espana)\s*", loc, re.I):
            return "maybe", "España, sin ciudad ni modalidad"
        if local_area is None:
            return "ok", "ubicación en España"
        return "no", f"presencial/híbrido fuera de tu zona: {loc}"
    if OPEN_REGION.search(loc):
        if ONSITE.search(loc) and not loc_remote:
            return "no", f"presencial/híbrido: {loc}"
        if not loc_remote and not WORLDWIDE.search(loc):
            # "Dublin, Ireland, EMEA": a region tag on an office job
            return "maybe", f"región abierta pero sin indicar remoto: {loc}"
        return "ok", f"remoto abierto: {loc}"

    if loc and loc_remote and (EU_COUNTRY.search(loc) or EU_CODE.search(loc)):
        # "Remote, Poland; Remote, United Kingdom": a multi-country list that includes the EU
        return "maybe", f"remoto en lista con país UE: {loc}"
    if loc and US_LOC.search(loc) and loc_remote and OPEN_TO_ALL.search(desc):
        return "maybe", f"EE. UU. pero abierta a candidatos de fuera: {loc}"
    if loc and (OTHER_REGION.search(loc) or US_STATE.search(loc)):
        return "no", f"región no compatible: {loc}"

    if ONSITE.search(loc) and not loc_remote:
        return "no", f"presencial/híbrido: {loc}"

    if loc_remote or (not loc and REMOTE.search(desc)):
        # "Remote" with no region: check the description for an open region
        if SPAIN.search(desc) or _rx("worldwide", "anywhere in the world", "emea", "europe").search(desc):
            return "ok", "remoto; la descripción menciona Europa/mundial"
        return "maybe", f"remoto sin región clara: {loc or 'sin ubicación'}"

    if not loc:
        # no location at all: keep it visible as "dudosa" so you can look at it
        return "maybe", "sin ubicación: revísala"
    return "no", f"no parece remoto: {loc}"


HYBRID = _rx("hybrid", "híbrido", "hibrido", "semi-?presencial", "flexible")


def classify_work_mode(job: Job) -> str:
    loc, title = job.location or "", job.title or ""
    if HYBRID.search(loc) or HYBRID.search(title):
        return "hybrid"
    if REMOTE.search(loc) or REMOTE.search(title) or WORLDWIDE.search(loc):
        return "remote"
    if _rx("on-?site", "in-?office", "presencial").search(loc):
        return "onsite"
    if not loc and REMOTE.search(job.description or ""):
        return "remote"
    return "onsite" if loc else ""


def cap_score(score: int, eligibility: str) -> int:
    """A (2026-12-10): an ineligible posting must not top rankings or alerts.

    'no' caps at 25 and 'maybe' at 60 (below every alert threshold); the AI score is
    left alone because the AI only reviews ok/maybe postings and may verify a 'maybe'.
    """
    if eligibility == "no":
        return min(score, 25)
    if eligibility == "maybe":
        return min(score, 60)
    return score


def score_job(job: Job, profile: dict) -> tuple[int, list[str]]:
    title = job.title.lower()
    text = f"{title} {job.description.lower()}"
    reasons: list[str] = []

    for bad in profile.get("exclude_title", []):
        if _word_in(bad, title):
            return 0, [f"título excluido ({bad})"]

    score = 0
    title_hits = [k for k in profile.get("title_keywords", []) if _word_in(k, title)]
    if title_hits:
        score += 45
        reasons.append(f"rol: {title_hits[0]}")

    skill_hits = [s for s in profile.get("skills", []) if _word_in(s, text)]
    if skill_hits:
        score += min(30, 5 * len(skill_hits))
        reasons.append("skills: " + ", ".join(skill_hits[:6]))

    if job.eligibility == "ok":
        score += 15
    elif job.eligibility == "maybe":
        reasons.append("región dudosa")

    min_sal = profile.get("min_salary_eur") or 0
    top = job.salary_max or job.salary_min
    if top and min_sal:
        if top >= min_sal:
            score += 10
            reasons.append(f"salario hasta {top:,}")
        elif top < min_sal * 0.9:
            score -= 30
            reasons.append(f"salario bajo ({top:,})")

    # F2 (2026-12-10): a posting whose best known salary is below the profile minimum
    # can never look like a candidate, whatever the keywords say
    if top and min_sal and top < min_sal and score > 40:
        score = 40
        reasons.append("tope salarial")

    return cap_score(max(0, min(100, score)), job.eligibility), reasons


def _word_in(word: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(word.lower()) + r"(?![a-z0-9])", text) is not None
