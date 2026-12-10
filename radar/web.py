"""Panel web + radar + bot en un solo proceso.

    python -m radar.web     ->  http://localhost:8765
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import yaml
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import bot, cv as cv_mod, main as radar
from .db import DB, STATUS_LABELS, STATUSES
from .sources import SOURCES

HERE = Path(__file__).resolve().parent
log = logging.getLogger("radar.web")

# Hosts legítimos del panel: el proceso escucha solo en 127.0.0.1:8765 y los dos
# nombres usados por el lanzador y el bot son estos. Cualquier otro Host se rechaza
# (incluye DNS rebinding: un dominio ajeno que resuelva a loopback).
PANEL_HOSTS = ("127.0.0.1:8765", "localhost:8765")
PANEL_ORIGINS = frozenset(f"http://{h}" for h in PANEL_HOSTS)


async def _supervise(name: str, factory, delay: float = 30.0) -> None:
    """Runs a background task and restarts it if it dies. A normal return means it is done.

    Without this, a crash in `bot.poll` left the panel running but the Telegram bot dead,
    with no trace beyond the log.
    """
    while True:
        try:
            await factory()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s se cayó; se reinicia en %s s", name, delay)
            await asyncio.sleep(delay)

PIPELINE = ["saved", "applied", "interview", "offer", "rejected"]
MODE_LABEL = {"remote": "🏠 Remoto", "hybrid": "🏢 Híbrido", "onsite": "📍 Presencial", "": ""}
PROFILE_LIST_FIELDS = ["title_keywords", "skills", "exclude_title", "accept_onsite_in", "search_terms",
                       "disabled_sources", "languages"]
PROFILE_CHOICE_FIELDS = {"seniority": ("", "junior", "mid", "senior")}
PROFILE_INT_FIELDS = ["min_salary_eur", "notify_threshold", "ai_monthly_budget_usd",
                      "ai_daily_top", "years_experience"]

templates = Jinja2Templates(directory=str(HERE / "templates"))
def _hue(name: str) -> int:
    return sum(ord(c) * (i + 1) for i, c in enumerate((name or "?").lower())) % 360


def _initials(name: str) -> str:
    parts = [p for p in re.split(r"[\s\-_.]+", name or "") if p]
    return ((parts[0][0] + (parts[1][0] if len(parts) > 1 else "")) if parts else "?").upper()


templates.env.filters["hue"] = _hue
templates.env.filters["initials"] = _initials
templates.env.filters["safe_url"] = lambda u: u if (u or "").startswith(("https://", "http://")) else "#"
templates.env.globals.update(STATUS_LABELS=STATUS_LABELS, MODE_LABEL=MODE_LABEL, PIPELINE=PIPELINE)


def create_app(db: DB | None = None, background: bool = True) -> FastAPI:
    state: dict = {"db": db, "tasks": []}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if state["db"] is None:
            radar.load_env(radar.ROOT / ".env")
            state["db"] = DB(str(radar.ROOT / "radar.db"))
        if background:
            ai_hook = _make_ai_hook(state["db"])
            state["tasks"] = [
                asyncio.create_task(_supervise("radar", lambda: radar.loop(state["db"], ai_hook=ai_hook))),
                asyncio.create_task(_supervise("bot", lambda: bot.poll(state["db"]))),
            ]
        yield
        for t in state["tasks"]:
            t.cancel()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        """El panel es local: solo acepta sus Host y POST venidos de su propio origen."""
        if request.headers.get("host", "").lower() not in PANEL_HOSTS:
            return HTMLResponse("host no permitido", status_code=403)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if origin:
                parts = urlsplit(origin)
                if f"{parts.scheme}://{parts.netloc}".lower() not in PANEL_ORIGINS:
                    return HTMLResponse("origen no permitido", status_code=403)
        if request.method == "POST" and request.url.path == "/cv":
            try:
                length = int(request.headers.get("content-length", "0"))
            except ValueError:
                length = 0
            if length > cv_mod.MAX_BYTES + 64 * 1024:   # margen para el multipart
                return HTMLResponse("archivo demasiado grande", status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    def D() -> DB:
        return state["db"]

    def _bg(coro) -> None:
        state["tasks"].append(asyncio.create_task(coro))

    def render(request: Request, name: str, **ctx):
        return templates.TemplateResponse(request, name, ctx)

    # --- feed ---

    def _filters(request: Request) -> dict:
        p = request.query_params
        return {
            "status": p.get("status", "new"),
            "min_score": int(p.get("min_score") or 0),
            "eligibility": p.get("eligibility", "compatible"),
            "work_mode": p.get("work_mode", ""),
            "source": p.get("source", ""),
            "q": p.get("q", "").strip(),
            "offset": int(p.get("offset") or 0),
        }

    @app.get("/", response_class=HTMLResponse)
    def feed(request: Request):
        f = _filters(request)
        profile = radar.load_yaml("profile.yaml")
        # El panel puede tener su propio umbral (panel_threshold); por defecto usa el de Telegram,
        # para que el contador de la cabecera y la lista no puedan contar cosas distintas.
        threshold = int(profile.get("panel_threshold") or profile.get("notify_threshold") or 55)
        if "min_score" not in request.query_params:
            f["min_score"] = threshold
        jobs = D().list_jobs(**f)
        return render(request, "feed.html", jobs=jobs, f=f, stats=D().stats(threshold),
                      threshold=threshold, sources=D().source_names(), page="feed")

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_partial(request: Request):
        f = _filters(request)
        return render(request, "_job_list.html", jobs=D().list_jobs(**f), f=f)

    @app.post("/status", response_class=HTMLResponse)
    def set_status(request: Request, uid: str = Form(...), status: str = Form(...), view: str = Form("card")):
        if status not in STATUSES:
            return HTMLResponse("estado inválido", status_code=400)
        D().set_status(uid, status)
        if view == "detail":
            return RedirectResponse(f"/job?uid={uid}", status_code=303)
        if view == "board":
            return RedirectResponse("/candidaturas", status_code=303)
        # in the feed the card leaves the list once it is no longer "new"
        return HTMLResponse(render(request, "_card.html", job=D().get(uid), done=True).body)

    @app.post("/mute", response_class=HTMLResponse)
    def mute(company: str = Form(...)):
        D().mute(company)
        return HTMLResponse(f'<article class="card done">🔇 {html.escape(company)} silenciada</article>')

    @app.post("/unmute")
    def unmute(company: str = Form(...)):
        D().unmute(company)
        return RedirectResponse("/perfil", status_code=303)

    # --- detail ---

    @app.get("/job", response_class=HTMLResponse)
    def job_detail(request: Request, uid: str):
        job = D().get(uid)
        if job is None:
            return HTMLResponse("No encontrada", status_code=404)
        return render(request, "job.html", job=job, history=D().history(uid), statuses=STATUSES, page="feed")

    @app.post("/notes")
    def notes(uid: str = Form(...), notes: str = Form("")):
        D().set_notes(uid, notes)
        return RedirectResponse(f"/job?uid={uid}", status_code=303)

    # --- pipeline ---

    @app.get("/candidaturas", response_class=HTMLResponse)
    def board(request: Request):
        return render(request, "board.html", cols=D().by_status(PIPELINE), page="board")

    # --- sources ---

    @app.get("/fuentes", response_class=HTMLResponse)
    def sources(request: Request):
        runs = {r["source"]: r for r in D().sources()}
        rows = [(name, every, runs.get(name)) for name, (_, every) in SOURCES.items()]
        from . import ai
        p = radar.load_yaml("profile.yaml")
        return render(request, "sources.html", rows=rows, page="sources", ai=D().ai_month(),
                      ai_avail=ai.available(), bf=ai.BACKFILL,
                      ai_provider=(ai.get_provider(p, D()).label if ai.available() else ""),
                      budget=p.get("ai_monthly_budget_usd", ai.DEFAULT_BUDGET_USD), has_cvs=bool(D().cvs()),
                      ai_today=D().ai_scores_today(), ai_top=p.get("ai_daily_top", ai.DEFAULT_DAILY_TOP),
                      ai_min=p.get("ai_min_fit", 60), rs=radar.RESCORE,
                      ai_pending=D().count_pending_ai(int(p.get("ai_min_fit", 60))))

    @app.post("/fuentes/buscar")
    async def search_now():
        D().reset_source_runs()
        task = asyncio.create_task(radar.run_once(D(), ai_hook=_make_ai_hook(D())))
        state["tasks"].append(task)
        return RedirectResponse("/fuentes?buscando=1", status_code=303)

    # --- profile ---

    @app.get("/perfil", response_class=HTMLResponse)
    def profile(request: Request):
        return render(request, "profile.html", p=radar.load_yaml("profile.yaml"),
                      muted=sorted(D().muted()), cvs=D().cvs(), page="profile",
                      saved=request.query_params.get("ok"), err=request.query_params.get("err"),
                      ai_on=ai_configured())

    @app.post("/perfil")
    async def save_profile(request: Request):
        form = await request.form()
        p = radar.load_yaml("profile.yaml")
        for k in PROFILE_LIST_FIELDS:
            if k in form:
                p[k] = [x.strip().lower() for x in str(form[k]).replace("\n", ",").split(",") if x.strip()]
        for k in PROFILE_INT_FIELDS:
            if form.get(k):
                p[k] = max(0, int(form[k]))
        for k, options in PROFILE_CHOICE_FIELDS.items():
            if k in form and form[k] in options:
                p[k] = form[k] or None
        _write_profile(p)
        _bg(radar.rescore_stored(D()))
        return RedirectResponse("/perfil?ok=1", status_code=303)

    # --- CVs ---

    @app.post("/cv")
    async def upload_cv(lang: str = Form(...), file: UploadFile = File(...)):
        if lang not in ("es", "en"):
            return HTMLResponse("idioma inválido", status_code=400)
        data = await file.read(cv_mod.MAX_BYTES + 1)
        if len(data) > cv_mod.MAX_BYTES:
            return RedirectResponse(f"/perfil?err={quote('El archivo supera 5 MB')}#cv", status_code=303)
        try:
            text = cv_mod.extract_text(file.filename or "", data)
        except Exception as ex:
            return RedirectResponse(f"/perfil?err={quote(str(ex)[:200])}#cv", status_code=303)
        extracted = None
        if ai_configured():
            from . import ai
            try:
                extracted = await ai.extract_cv(D(), text, radar.load_yaml("profile.yaml"))
            except Exception as ex:
                log.warning("extracción de CV falló: %s", ex)
        D().save_cv(lang, file.filename or "cv", text, extracted)
        return RedirectResponse("/perfil?cv=1#cv", status_code=303)

    @app.post("/cv/apply")
    async def apply_cv(request: Request):
        """Save the reviewed CV profile and merge its titles/skills into profile.yaml."""
        form = await request.form()
        lang = str(form.get("lang"))
        cv = D().cvs().get(lang)
        if not cv:
            return RedirectResponse("/perfil", status_code=303)
        split = lambda k: [x.strip().lower() for x in str(form.get(k, "")).replace("\n", ",").split(",") if x.strip()]
        ex = {**cv["extracted"], "titles_en": split("titles_en"), "titles_es": split("titles_es"),
              "skills": split("skills"), "reviewed": True}
        D().update_cv_extracted(lang, ex)
        p = radar.load_yaml("profile.yaml")
        p["title_keywords"] = _merge(p.get("title_keywords"), ex["titles_en"] + ex["titles_es"])
        p["skills"] = _merge(p.get("skills"), ex["skills"])
        _write_profile(p)
        _bg(radar.rescore_stored(D()))
        return RedirectResponse("/perfil?ok=1#cv", status_code=303)

    @app.post("/cv/analyze")
    async def analyze_cv(lang: str = Form(...)):
        """Run the AI over a CV that is already stored (no need to upload it again)."""
        from . import ai
        cv = D().cvs().get(lang)
        if not cv or not ai_configured():
            return RedirectResponse("/perfil#cv", status_code=303)
        try:
            extracted = await ai.extract_cv(D(), cv["text"], radar.load_yaml("profile.yaml"))
        except Exception as ex:
            return RedirectResponse(f"/perfil?err={quote(f'La IA no pudo leer el CV: {type(ex).__name__}')}#cv",
                                    status_code=303)
        D().update_cv_extracted(lang, extracted)
        return RedirectResponse("/perfil?cv=1#cv", status_code=303)

    # --- AI: backfill + comparison ---

    @app.post("/recalcular")
    async def recalc():
        _bg(radar.rescore_stored(D()))
        return RedirectResponse("/fuentes?recalc=1#ia", status_code=303)

    @app.get("/ai/estado")
    def ai_status():
        from . import ai
        return {"configured": ai.available(), "pending": D().count_pending_ai(),
                "backfill": ai.BACKFILL, "month": D().ai_month()}

    @app.post("/ai/backfill")
    async def ai_backfill():
        from . import ai
        if ai_configured() and not ai.BACKFILL["running"]:
            state["tasks"].append(asyncio.create_task(ai.backfill(D(), radar.load_yaml("profile.yaml"))))
        return RedirectResponse("/fuentes#ia", status_code=303)

    @app.post("/cv/delete")
    def delete_cv(lang: str = Form(...)):
        D().delete_cv(lang)
        return RedirectResponse("/perfil#cv", status_code=303)

    app.state.ctx = state
    return app


def ai_configured() -> bool:
    from . import ai
    return ai.configured()


def _merge(old, new) -> list[str]:
    return list(dict.fromkeys([*(old or []), *new]))


def _write_profile(p: dict) -> None:
    radar.write_profile(p)


def _make_ai_hook(db: DB):
    """Returns the AI scorer when it is configured (Block B), else None."""
    if not ai_configured():
        return None
    from . import ai
    return ai.make_hook(db, lambda: radar.load_yaml("profile.yaml"))


def run() -> None:
    import uvicorn

    import sys

    # under pythonw (background task) there is no console: give uvicorn somewhere to write
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(os.devnull, "w")
    radar.setup_logging()
    # En local escucha solo en loopback. Dentro del contenedor se fija RADAR_HOST=0.0.0.0
    # y el puerto se publica únicamente en el loopback del VPS (acceso por túnel SSH).
    host = os.environ.get("RADAR_HOST", "127.0.0.1")
    port = int(os.environ.get("RADAR_PORT", "8765"))
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    run()
