"""Free, local job fit (0-100) against your CV sheet. No AI calls.

Reads the posting the way a recruiter would: which part are hard requirements and
which are nice-to-have, how many years they ask for, which languages are mandatory,
the seniority in the title, and how many of the required tools you actually have.
A small local embedding model adds a "same meaning" nudge (±10) for postings that
share no words with your CV.
"""
from __future__ import annotations

import logging
import re
import threading

from .models import Job

log = logging.getLogger(__name__)

# ---------------- experience from the CV dates ----------------

_PRESENT = ("present", "actualidad", "current", "now", "hoy", "")


def _month_index(text: str, today=None) -> int | None:
    """'2023-04' -> months since year 0; 'present' -> this month; anything else -> None."""
    import datetime as dt

    t = (text or "").strip().lower()
    if t in _PRESENT:
        d = today or dt.date.today()
        return d.year * 12 + d.month - 1
    m = re.match(r"^(\d{4})-(\d{1,2})", t)
    if not m or not 1 <= int(m.group(2)) <= 12:
        return None
    return int(m.group(1)) * 12 + int(m.group(2)) - 1


def _union_months(spans: list[tuple[int, int]]) -> int:
    total, end = 0, None
    for a, b in sorted(spans):
        if end is None or a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


def experience_summary(entries: list[dict], today=None) -> tuple[float, dict[str, float]]:
    """(years in IT, {skill: years}) from the job list the AI read out of the CV.
    Overlapping jobs are counted once; each end month is included (Jan–Dec = 12 months)."""
    all_spans: list[tuple[int, int]] = []
    by_skill: dict[str, list[tuple[int, int]]] = {}
    for e in entries or []:
        a, b = _month_index(e.get("start", ""), today), _month_index(e.get("end", ""), today)
        if a is None or b is None or b < a:
            continue
        span = (a, b + 1)
        if e.get("it_related", True):
            all_spans.append(span)
        for sk in e.get("skills") or []:
            by_skill.setdefault(sk.lower().strip(), []).append(span)
    return (round(_union_months(all_spans) / 12, 1),
            {k: round(_union_months(v) / 12, 1) for k, v in by_skill.items() if k})


# ---------------- your CV sheet ----------------


def cv_sheet(profile: dict, cvs: dict) -> dict:
    """Merge profile.yaml with what the AI extracted from your CVs (reviewed or not)."""
    skills: dict[str, float] = {s.lower(): 0.0 for s in profile.get("skills") or []}
    titles = [t.lower() for t in profile.get("title_keywords") or []]
    years = profile.get("years_experience")
    seniority = profile.get("seniority")
    languages = [l.lower() for l in profile.get("languages") or []]
    certs: list[str] = []
    # the Spanish CV is the source of truth; the English one is only used when there is no Spanish one
    base = [cvs["es"]] if (cvs or {}).get("es", {}).get("extracted") else list((cvs or {}).values())
    cv_languages: list[str] = []
    learning: list[str] = []
    for cv in base:
        ex = cv.get("extracted") or {}
        learning += [x.lower().strip() for x in ex.get("skills_learning") or []]
        for s in ex.get("skills_detail") or []:
            name = (s.get("name") or "").lower().strip()
            if name:
                skills[name] = max(skills.get(name, 0.0), float(s.get("years") or 0))
        for s in ex.get("skills") or []:
            skills.setdefault(s.lower().strip(), 0.0)
        titles += [t.lower() for t in (ex.get("titles_en") or []) + (ex.get("titles_es") or [])]
        years = years or ex.get("years_experience")
        seniority = seniority or ex.get("seniority")
        cv_languages += [l.lower() for l in ex.get("languages") or []]
        certs += [c.lower() for c in ex.get("certifications") or []]
    # what you say in your profile about languages beats how the CV words it
    languages = languages or cv_languages
    # years you set by hand in profile.yaml (skill_years) beat what the AI worked out from the CV
    for name, yrs in (profile.get("skill_years") or {}).items():
        skills[str(name).lower().strip()] = float(yrs)
    learning = [x for x in dict.fromkeys(learning) if x and x not in skills]
    return {"skills": skills, "learning": learning, "titles": list(dict.fromkeys(titles)), "years": years,
            "seniority": (seniority or "").lower(), "languages": languages, "certs": certs,
            "exclude": [x.lower() for x in profile.get("exclude_title") or []],
            "min_salary": profile.get("min_salary_eur") or 0}


def sheet_text(sheet: dict) -> str:
    """Short text of the sheet for the embedding model and for compact AI prompts."""
    top = sorted(sheet["skills"].items(), key=lambda kv: -kv[1])[:30]
    return (f"Puestos: {', '.join(sheet['titles'][:12])}. "
            f"Experiencia: {sheet['years'] or '?'} años, nivel {sheet['seniority'] or '?'}. "
            f"Skills: {', '.join(f'{k} ({v:g}a)' if v else k for k, v in top)}. "
            + (f"En aprendizaje (sin experiencia laboral): {', '.join(sheet.get('learning', []))}. "
               if sheet.get("learning") else "") +
            f"Idiomas: {', '.join(sheet['languages']) or '?'}. Certificaciones: {', '.join(sheet['certs']) or 'ninguna'}.")


# ---------------- reading the posting ----------------

_REQ_HEAD = re.compile(
    r"(requirements|requisitos|what you.ll need|what we.re looking for|qualifications|must have|you have|"
    r"you bring|about you|your profile|tu perfil|qué buscamos|que buscamos|buscamos|imprescindible|"
    r"what you bring|who you are|minimum qualifications|basic qualifications)", re.I)
_NICE_HEAD = re.compile(
    r"(nice to have|bonus|preferred|a plus|desirable|se valorar[áa]|valorable|deseable|"
    r"preferred qualifications|it.s a plus|plus points)", re.I)
_OFFER_HEAD = re.compile(r"(what we offer|benefits|ofrecemos|beneficios|we offer|perks)", re.I)


def split_sections(desc: str) -> tuple[str, str]:
    """(requirements, nice_to_have). Falls back to the whole text as requirements."""
    d = desc or ""
    m = _REQ_HEAD.search(d)
    start = m.start() if m else 0
    rest = d[start:]
    skip = (m.end() - m.start()) if m else 0   # look for the next heading right after this one
    n = _NICE_HEAD.search(rest, skip)
    o = _OFFER_HEAD.search(rest, skip)
    end_req = min(x.start() for x in (n, o) if x) if (n or o) else len(rest)
    req = rest[:end_req][:3000]
    nice = ""
    if n:
        tail = rest[n.start():]
        o2 = _OFFER_HEAD.search(tail, n.end() - n.start())
        nice = tail[:o2.start() if o2 else 1500][:1500]
    return req, nice


_YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:years?|años|anos|yrs)", re.I)


def years_required(text: str) -> int | None:
    vals = [int(x) for x in _YEARS.findall(text or "") if 0 < int(x) < 25]
    return max(vals) if vals else None


LANGS = {
    "alemán": ["german", "alemán", "aleman", "deutsch"], "francés": ["french", "francés", "frances"],
    "italiano": ["italian", "italiano"], "neerlandés": ["dutch", "neerlandés"], "portugués": ["portuguese", "portugués"],
    "polaco": ["polish", "polaco"], "sueco": ["swedish", "sueco"], "danés": ["danish"], "noruego": ["norwegian"],
    "finés": ["finnish"], "checo": ["czech"], "japonés": ["japanese"], "chino": ["mandarin", "chinese"],
    "árabe": ["arabic"], "hebreo": ["hebrew"], "ruso": ["russian"], "turco": ["turkish"], "griego": ["greek"],
}
_LANG_NEED = re.compile(r"(fluent|fluency|native|proficien|business level|c1|c2|nivel alto|imprescindible|"
                        r"required|must|bilingüe|bilingual|nativo)", re.I)


def required_foreign_language(req: str, known: list[str]) -> str | None:
    low = req.lower()
    for name, words in LANGS.items():
        for w in words:
            for m in re.finditer(rf"\b{re.escape(w)}\b", low):
                ctx = low[max(0, m.start() - 80): m.end() + 80]
                if _LANG_NEED.search(ctx) and not any(w in k or name in k for k in known):
                    return name
    return None


SENIOR_HIGH = re.compile(r"\b(lead|principal|staff|head|director|architect|arquitecto|jefe|manager)\b", re.I)
SENIOR = re.compile(r"\b(senior|sr\.?|sénior)\b", re.I)
JUNIOR = re.compile(r"\b(junior|jr\.?|trainee|graduate|entry)\b", re.I)

# Tech vocabulary used to spot requirements you might lack (your own skills are added too)
TECH = """linux windows server active directory azure aws gcp kubernetes docker terraform ansible puppet chef
python bash powershell go java javascript typescript sql postgresql mysql mongodb redis kafka rabbitmq
jenkins gitlab bitbucket ci/cd argocd helm prometheus grafana elk elasticsearch splunk datadog
nginx apache haproxy vmware hyper-v proxmox citrix intune sccm office 365 microsoft 365 exchange sharepoint
networking tcp/ip dns dhcp vpn firewall fortinet cisco palo alto juniper itil servicenow jira zabbix nagios
backup veeam openstack openshift rhel ubuntu debian centos tomcat sql server ldap okta entra iam siem""".split()
# generic words that are not tools: never reported as "missing"
GENERIC = {"cloud", "devops", "sre", "automation", "monitoring", "scripting", "saas", "hardware", "security",
           "helpdesk", "github", "microsoft", "networking", "redes", "backup", "soporte", "support"}
# words that only make sense inside a multi-word term ("palo alto", "office 365")
_SPLIT_PARTS = {"active", "directory", "office", "365", "palo", "alto", "server", "actions", "microsoft", "github"}
_MULTI = ["active directory", "office 365", "microsoft 365", "github actions", "palo alto", "windows server",
          "hyper-v", "tcp/ip", "ci/cd"]


# a tool counts as covered if you have any of these
COVERED_BY = {
    "windows": ["windows server", "active directory"], "ubuntu": ["linux"], "debian": ["linux"],
    "rhel": ["linux"], "centos": ["linux"], "red hat": ["linux"], "mysql": ["sql"], "postgresql": ["sql"],
    "sql server": ["sql"], "apache": ["tomcat"], "tomcat": ["apache"], "gitlab": ["git"], "github": ["git"],
    "bitbucket": ["git"], "zabbix": ["nagios"], "prometheus": ["grafana"],
}


def covers(term: str, my: dict) -> bool:
    return term in my or any(alt in my for alt in COVERED_BY.get(term, []))


def _has(term: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


def tech_mentions(text: str, extra: list[str]) -> list[str]:
    low = (text or "").lower()
    vocab = set(_MULTI) | (set(TECH) - _SPLIT_PARTS) | set(extra)
    found = [t for t in vocab if len(t) > 1 and _has(t, low)]
    # drop single words already covered by a multi-word match ("active" in "active directory")
    return sorted(set(found))


# ---------------- local embeddings (optional, free) ----------------

_MODEL = None
_MODEL_LOCK = threading.Lock()
EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MAYBE_MAX = 65   # uncertain region: shows in the panel, stays below any sane alert threshold


def _model():
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            from fastembed import TextEmbedding
            from .main import ROOT
            _MODEL = TextEmbedding(EMBED_MODEL, cache_dir=str(ROOT / "models"))
        return _MODEL


def similarities(sheet: dict, jobs: list[Job]) -> list[float | None]:
    """Cosine similarity sheet↔(title + requirements). None for every job if the model is unavailable."""
    if not jobs:
        return []
    try:
        import numpy as np

        m = _model()
        texts = [f"{j.title}. {split_sections(j.description)[0][:600]}" for j in jobs]
        pv = np.array(list(m.embed([sheet_text(sheet)])))[0]
        vs = np.array(list(m.embed(texts, batch_size=64)))
        s = vs @ pv / (np.linalg.norm(vs, axis=1) * np.linalg.norm(pv) + 1e-9)
        return [float(x) for x in s]
    except Exception as ex:
        log.warning("similitud local no disponible: %s", type(ex).__name__)
        return [None] * len(jobs)


# ---------------- the fit score ----------------

def fit_score(job: Job, sheet: dict, sim: float | None = None) -> tuple[int, list[str]]:
    title = (job.title or "").lower()
    for bad in sheet["exclude"]:
        if _has(bad, title):
            return 0, [f"título excluido ({bad})"]

    reasons: list[str] = []
    score = 0.0
    req, nice = split_sections(job.description or "")
    req_low, nice_low = req.lower(), nice.lower()
    my = sheet["skills"]

    # 1) role (max 35)
    role = next((t for t in sheet["titles"] if t and t in title), None)
    if role:
        score += 35
        reasons.append(f"rol: {role}")
    elif sim is not None and sim >= 0.55:
        score += 15
        reasons.append("rol parecido")

    # 2) required tools you have (max 35) and missing ones
    needed = tech_mentions(req_low or title, list(my))
    if needed:
        have = [t for t in needed if covers(t, my)]
        learn = [t for t in needed if t not in have and t in sheet.get("learning", [])]
        miss = [t for t in needed if t not in have and t not in learn and t not in GENERIC]
        # at least 3 in the denominator: a posting naming one tool you have is not a perfect match;
        # something you are still learning earns 40% of the credit
        score += 35 * (len(have) + 0.4 * len(learn)) / max(len(needed), 3)
        # F3 (2026-12-10): a hard requirement you are still learning is a real gap,
        # not a partial match -- flat extra penalty on top of the reduced credit
        if learn:
            score -= 10
            reasons.append("requisito en formación: −10")
        if have:
            reasons.append("tienes: " + ", ".join(have[:6]))
        if learn:
            reasons.append("aprendiendo: " + ", ".join(learn[:4]))
        if miss:
            reasons.append("falta: " + ", ".join(miss[:4]))
    else:
        hits = [s for s in my if _has(s, (job.description or "").lower())]
        score += min(20, 4 * len(hits))
        if hits:
            reasons.append("skills: " + ", ".join(hits[:6]))

    # 3) nice-to-have bonus (max 5)
    bonus = [t for t in tech_mentions(nice_low, list(my)) if covers(t, my)]
    score += min(5, 2 * len(bonus))

    # 4) years and seniority
    want = years_required(req)
    yours = sheet["years"]
    if want and yours:
        if want > yours + 1:
            score -= min(20, 5 * (want - yours))
            reasons.append(f"piden {want} años (tienes {yours})")
        else:
            score += 8
    level = sheet["seniority"]
    if SENIOR_HIGH.search(title) and level in ("junior", "mid"):
        score -= 15
        reasons.append("nivel por encima")
    elif SENIOR.search(title) and level == "junior":
        score -= 10
        reasons.append("piden senior")
    elif JUNIOR.search(title) and level == "senior":
        score -= 5

    # 5) foreign language required that you don't speak
    lang = required_foreign_language(req, sheet["languages"] + ["english", "inglés", "spanish", "español"])
    if lang:
        score -= 40
        reasons.append(f"exige {lang}")

    # 6) where and how much
    if job.eligibility == "ok":
        score += 10
    elif job.eligibility == "maybe":
        reasons.append("región dudosa")
    top = job.salary_max or job.salary_min
    if top and sheet["min_salary"]:
        if top >= sheet["min_salary"]:
            score += 5
            reasons.append(f"salario hasta {top:,}")
        elif top < sheet["min_salary"] * 0.9:
            score -= 25
            reasons.append(f"salario bajo ({top:,})")

    # 7) meaning nudge from the local model (±10)
    if sim is not None:
        score += max(-8.0, min(10.0, (sim - 0.40) * 40))

    # 8) a doubtful region is worth a look in the panel, never a Telegram alert: cap the score
    if job.eligibility == "maybe" and score > MAYBE_MAX:
        score = MAYBE_MAX
        reasons.append("tope por región sin confirmar")

    # 9) F2 (2026-12-10): hard salary cap -- below the profile minimum, never a candidate
    if top and sheet["min_salary"] and top < sheet["min_salary"] and score > 40:
        score = 40
        reasons.append("tope salarial")

    return max(0, min(100, round(score))), reasons
