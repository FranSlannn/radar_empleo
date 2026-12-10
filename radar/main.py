"""Radar de empleo: busca ofertas compatibles y avisa por Telegram.

    python -m radar.web              # panel web + radar + bot (lo normal)
    python -m radar.main --once      # una pasada y salir
    python -m radar.main --dry-run   # una pasada, imprime el top sin guardar ni enviar
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import bot, telegram
from .ai import wants_ai
from .db import DB
from . import matching
from .filters import cap_score, classify_eligibility, classify_work_mode, local_area_rx, score_job
from .models import Job
from .sources import (ATS_SOURCES, SOURCES, fetch_remote_es_boards, greenhouse_detail,
                      make_client, merge_remote_es_boards, valid_slugs)
from .sources_es import (CONFIG_SOURCES, PROFILE_SOURCES, SOURCE_ENABLED,  # also registers the Spanish sources
                         linkedin_detail)

# En local ROOT es la carpeta del proyecto. En el contenedor se fija RADAR_DATA=/app/data
# para que base de datos, modelos, backups, log y YAML editables vivan en el volumen.
ROOT = Path(os.environ.get("RADAR_DATA") or Path(__file__).resolve().parent.parent)
log = logging.getLogger("radar")

FIRST_RUN_MAX_ALERTS = 10   # the first run sees thousands of jobs: send only the best
MAX_ALERTS_PER_PASS = 12    # beyond this, the rest wait in the panel
HEALTH_ALERT_AFTER = 3      # consecutive failed/empty runs before a source alert
HEALTH_ALERT_EVERY = 5      # ...and again every N failures, so a source cannot rot in silence
SOURCE_DISABLE_AFTER = 5    # B (2026-12-10): stop calling a source after this many failures
SOURCE_PROBE_DAYS = 7       # ...and probe it once a week so it can recover on its own
BACKLOG_PER_PASS = 5        # offers that were never announced (first-run cap, rescored later…)
BACKLOG_DAYS = 7           # only recent ones: lowering the threshold must not flood the chat
MAYBE_ALERT_MARGIN = 15    # a doubtful region needs this many extra points to alert
_run_lock = asyncio.Lock()


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def write_profile(p: dict) -> None:
    """Atomic rewrite of profile.yaml (used by the panel and by Telegram's /umbral)."""
    path = ROOT / "profile.yaml"
    tmp = path.with_suffix(".tmp")
    tmp.write_text("# Editado desde el panel o Telegram. Puedes seguir editándolo a mano.\n"
                   + yaml.safe_dump(p, allow_unicode=True, sort_keys=False), encoding="utf-8")
    tmp.replace(path)


def load_yaml(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8")) or {}


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "radar.log", encoding="utf-8")],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request lines would log the bot token


def due(db: DB, source: str, every_min: int, force: bool) -> bool:
    if force:
        return True
    last = db.last_run(source)
    if not last:
        return True
    return datetime.now(timezone.utc) - datetime.fromisoformat(last) >= timedelta(minutes=every_min)


REMOTE_ES_CACHE = "remote_es_boards.json"
REMOTE_ES_MAX_AGE = timedelta(hours=24)


async def _with_remote_es_seed(client, companies: dict, force: bool) -> dict:
    """Merge the ATS boards linked from remote-es/remotes (companies hiring remote with
    Spanish contracts) into the configured companies. The board list is cached on disk and
    refreshed at most once a day; a failed refresh falls back to the cache."""
    path = ROOT / REMOTE_ES_CACHE
    boards = None
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
        boards = cache["boards"]
        fresh = datetime.now(timezone.utc) - datetime.fromisoformat(cache["fetched_at"]) < REMOTE_ES_MAX_AGE
        if fresh and not force:
            return merge_remote_es_boards(companies, boards)
    except Exception:
        boards = None
    try:
        boards = await fetch_remote_es_boards(client)
        path.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    "boards": boards}), encoding="utf-8")
        log.info("remote-es: boards %s", {k: len(v) for k, v in boards.items()})
    except Exception as ex:
        log.warning("remote-es: no se pudo refrescar la semilla (%s); uso la caché si existe", type(ex).__name__)
        if boards is None:
            return companies
    return merge_remote_es_boards(companies, boards)


async def fetch_all(client, db: DB, companies: dict, force: bool,
                    profile: dict | None = None) -> tuple[list[Job], list[tuple]]:
    """Returns the jobs and the per-source outcomes. Outcomes are recorded by the caller only
    after the jobs are stored, so an interrupted pass never marks a source as done."""
    profile = profile or {}
    if profile.get("remote_es_seed", True):
        companies = await _with_remote_es_seed(client, companies, force)
    jobs: list[Job] = []
    runs: list[tuple] = []
    disabled = set(profile.get("disabled_sources") or [])
    for name, (fetcher, every_min) in SOURCES.items():
        if name in disabled or not SOURCE_ENABLED.get(name, lambda: True)():
            continue
        if db.get_meta(f"src_disabled:{name}") and not force:
            last = db.last_run(name)
            probe_due = not last or datetime.now(timezone.utc) - datetime.fromisoformat(last) >= timedelta(days=SOURCE_PROBE_DAYS)
            if not probe_due:
                continue
            log.info("fuente %s deshabilitada: sonda semanal", name)
        if not due(db, name, every_min, force):
            continue
        try:
            if name in CONFIG_SOURCES:
                got = await fetcher(client, companies.get(name), profile)
            elif name in ATS_SOURCES:
                got = await fetcher(client, valid_slugs(companies.get(name)))
            elif name in PROFILE_SOURCES:
                got = await fetcher(client, profile)
            else:
                got = await fetcher(client)
            partial = getattr(got, "errors", None)    # some slugs/tenants failed, the rest worked
            err = (f"{len(partial)} fallos: " + "; ".join(partial[:3]))[:300] if partial else None
        except Exception as ex:  # one broken source must not stop the others
            got, err = [], f"{type(ex).__name__}: {ex}"[:300]
            log.warning("fuente %s falló: %s", name, err)
        log.info("%s: %d ofertas", name, len(got))
        jobs += got
        runs.append((name, len(got), err))
    return jobs, runs


def record_runs(db: DB, runs: list[tuple]) -> list[str]:
    """Health alerts. One warning at the threshold was not enough: a source that stayed broken
    for three weeks only warned once, and then it was silence again."""
    alerts = []
    for name, count, err in runs:
        prev = db.source_failures(name)
        fails = db.record_run(name, count, err)
        if fails >= SOURCE_DISABLE_AFTER and not db.get_meta(f"src_disabled:{name}"):
            db.set_meta(f"src_disabled:{name}", datetime.now(timezone.utc).isoformat(timespec="seconds"))
            alerts.append(f"⛔ La fuente <b>{name}</b> queda deshabilitada tras {fails} pasadas sin resultados. "
                          f"Último error: {err or 'ninguno (0 ofertas)'}. Se reintentará en {SOURCE_PROBE_DAYS} días.")
        elif fails == 0 and prev >= SOURCE_DISABLE_AFTER:
            db.set_meta(f"src_disabled:{name}", "")
            alerts.append(f"✅ La fuente <b>{name}</b> se ha recuperado ({count} ofertas); vuelve a estar activa.")
        elif fails >= HEALTH_ALERT_AFTER and (fails - HEALTH_ALERT_AFTER) % HEALTH_ALERT_EVERY == 0:
            alerts.append(f"⚠️ La fuente <b>{name}</b> lleva {fails} pasadas sin resultados. "
                          f"Último error: {err or 'ninguno (0 ofertas)'}")
    return alerts


async def fill_descriptions(client, db: DB, jobs: list[Job]) -> None:
    """Greenhouse lists thousands of postings without their text: download it only for the new ones."""
    pending = [j for j in jobs if j.source == "greenhouse" and not j.description and db.is_new(j)]
    if not pending:
        return
    sem = asyncio.Semaphore(8)

    async def one(job: Job) -> None:
        async with sem:
            try:
                job.description = await greenhouse_detail(client, job)
            except Exception as ex:
                log.warning("greenhouse detalle %s: %s", job.external_id, type(ex).__name__)

    await asyncio.gather(*(one(j) for j in pending))
    log.info("greenhouse: %d descripciones descargadas", len(pending))


LINKEDIN_DETAILS_PER_PASS = 40


async def fill_linkedin(client, db: DB, jobs: list[Job], profile: dict) -> None:
    """JobSpy's guest search returns LinkedIn jobs without text, so they were scored on the title
    alone (~40-50). Download it for the new compatible ones, one at a time (LinkedIn blocks bursts),
    then evaluate them again: the text can reveal a residence requirement."""
    pending = [j for j in jobs if j.source == "linkedin" and not j.description
               and j.eligibility != "no" and db.is_new(j)][:LINKEDIN_DETAILS_PER_PASS]
    got = misses = 0
    for job in pending:
        try:
            job.description = await linkedin_detail(client, job)
        except Exception as ex:
            log.warning("linkedin detalle %s: %s", job.external_id, type(ex).__name__)
        got += bool(job.description)
        misses = 0 if job.description else misses + 1
        if misses >= 5:     # blocked for now: don't hold the pass for nothing
            break
        await asyncio.sleep(3)
    if pending:
        evaluate(pending, profile)
        log.info("linkedin: %d de %d descripciones descargadas", got, len(pending))


def evaluate(jobs: list[Job], profile: dict) -> list[Job]:
    """Cheap pass over everything fetched: work mode, eligibility and the old keyword score."""
    area = local_area_rx(profile.get("accept_onsite_in", ["madrid"]))
    for job in jobs:
        job.work_mode = classify_work_mode(job)
        job.eligibility, job.eligibility_reason = classify_eligibility(job, area)
        job.score, job.score_reasons = score_job(job, profile)
    return jobs


async def score_local(jobs: list[Job], profile: dict, cvs: dict) -> None:
    """Free fit score against your CV sheet (requirements, years, languages, seniority, meaning)."""
    compat = [j for j in jobs if j.eligibility != "no"]
    if not compat:
        return
    sheet = matching.cv_sheet(profile, cvs)
    sims = (await asyncio.to_thread(matching.similarities, sheet, compat)
            if profile.get("use_local_model", True) else [None] * len(compat))
    for job, sim in zip(compat, sims):
        job.score, job.score_reasons = matching.fit_score(job, sheet, sim)
        job.score = cap_score(job.score, job.eligibility)


RESCORE: dict = {"running": False, "done": 0, "total": 0, "message": ""}


async def rescore_stored(db: DB) -> None:
    """Recompute the free local score of every stored compatible job (after a CV or profile change)."""
    if RESCORE["running"]:
        return
    rows = db.compatible_rows()
    RESCORE.update(running=True, done=0, total=len(rows), message="")
    try:
        profile = load_yaml("profile.yaml")
        jobs = [db.row_to_job(r) for r in rows]
        for i in range(0, len(jobs), 500):
            chunk = jobs[i:i + 500]
            await score_local(chunk, profile, db.cvs())
            for j in chunk:
                db.set_local_score(j.uid, j.score, "; ".join(j.score_reasons))
            RESCORE["done"] += len(chunk)
        RESCORE["message"] = "Completado"
        log.info("recalculadas %d ofertas guardadas", len(jobs))
    except Exception as ex:
        log.exception("recalcular")
        RESCORE["message"] = f"Error: {type(ex).__name__}"
    finally:
        RESCORE["running"] = False


def pick_varied(jobs: list[Job], limit: int) -> list[Job]:
    per_company: dict[str, int] = {}
    varied = []
    for j in jobs:
        per_company[j.company] = per_company.get(j.company, 0) + 1
        if per_company[j.company] <= 3:
            varied.append(j)
    return varied[:limit]


def dedupe(jobs: list[Job]) -> list[Job]:
    """The same posting twice in one pass (several locations, two boards): keep one.

    A location you can take wins over one you can't (so evaluate() must run first); among equals,
    the one with the most text."""
    def rank(j: Job) -> tuple[bool, int]:
        return j.eligibility != "no", len(j.description)

    best: dict[str, Job] = {}
    for job in jobs:
        key = job.fingerprint if (job.company and job.title) else job.uid
        prev = best.get(key)
        if prev is None or rank(job) > rank(prev):
            best[key] = job
    return list(best.values())


AI_ALERT_MIN = 78  # F5 (2026-12-10): applied jobs averaged ai 82; below 78 the AI is lukewarm


def qualifies(job: Job, threshold: int, margin: int) -> bool:
    """Whether it deserves a Telegram alert: a doubtful region needs a clearly better score."""
    if job.ai_score is not None and job.ai_score < AI_ALERT_MIN:
        return False
    if job.best_score < threshold:
        return False
    return job.eligibility == "ok" or job.best_score >= threshold + margin


async def run_once(db: DB, dry_run: bool = False, ai_hook=None) -> dict:
    """One radar pass. ai_hook(jobs) -> None may set job.ai_score/ai_summary in place."""
    async with _run_lock:
        profile, companies = load_yaml("profile.yaml"), load_yaml("companies.yaml")
        threshold = int(profile.get("notify_threshold", 75))
        margin = int(profile.get("maybe_alert_margin", MAYBE_ALERT_MARGIN))
        pass_start = datetime.now(timezone.utc).isoformat(timespec="seconds")
        async with make_client() as client:
            jobs, runs = await fetch_all(client, db, companies, force=dry_run, profile=profile)
            await fill_descriptions(client, db, jobs)
            evaluate(jobs, profile)
            jobs = dedupe(jobs)
            await fill_linkedin(client, db, jobs, profile)

            if dry_run:
                await score_local(jobs, profile, db.cvs())
                print_top(jobs)
                return {"fetched": len(jobs)}

            first_run = db.is_empty()
            muted = db.muted()
            new = []
            for job in jobs:
                if db.is_new(job):
                    new.append(job)
                else:
                    db.backfill_description(job)

            # funnel: free local score for every new job; the AI only sees the best few per day
            await score_local(new, profile, db.cvs())
            candidates = sorted((j for j in new if wants_ai(j) and j.company not in muted),
                                key=lambda j: -j.score)
            if ai_hook and candidates and not first_run:
                ai_min = int(profile.get("ai_min_fit", 60))
                await ai_hook([j for j in candidates if j.score >= ai_min])
            for job in new:
                db.insert(job)
            # the whole fetched set, not just the new ones: retention keys on what the boards still list
            db.mark_seen([j.uid for j in jobs])
            alerts = record_runs(db, runs)

            matching = [j for j in candidates if qualifies(j, threshold, margin)]
            total = len(matching)
            # a first run, or a source added later, can surface dozens at once: send the best, varied
            to_send = pick_varied(sorted(matching, key=lambda j: -j.best_score),
                                  FIRST_RUN_MAX_ALERTS if first_run else MAX_ALERTS_PER_PASS)
            log.info("%d nuevas, %d para avisar (%d sobre el umbral)", len(new), len(to_send), total)

            paused = bot.is_paused(db)
            if paused and to_send:
                log.info("avisos en pausa: %d ofertas guardadas sin avisar", len(to_send))
            if telegram.configured() and not paused:
                if first_run and to_send:
                    await telegram.send(client, f"📡 Radar arrancado. Estas son las {len(to_send)} mejores ofertas actuales:")
                for job in to_send:
                    if await telegram.send_job(client, db, job):
                        db.mark_notified(job)
                    await asyncio.sleep(1.1)  # Telegram: ~1 msg/s per chat
                if total > len(to_send):
                    await telegram.send(client, f"➕ Y {total - len(to_send)} ofertas más sobre el umbral en el panel: "
                                                f"{telegram.PANEL_URL}")
                for a in alerts:
                    await telegram.send(client, a)
                # offers stored earlier that never got an alert: first-run cap, late AI score,
                # or a rescore after changing the CV. A few per pass, recent ones only.
                if not first_run:
                    backlog = db.unnotified_good(threshold, threshold + margin,
                                                 BACKLOG_PER_PASS, BACKLOG_DAYS, pass_start)
                    if backlog:
                        await telegram.send(client, f"🔁 {len(backlog)} ofertas que se habían quedado sin avisar:")
                        for row in backlog:
                            job = db.row_to_job(row)
                            if await telegram.send_job(client, db, job):
                                db.mark_notified(job)
                            await asyncio.sleep(1.1)
            return {"fetched": len(jobs), "new": len(new), "notified": len(to_send)}


def maintenance(db: DB) -> dict | None:
    """Once a day: trim old posting text and compact the file. Returns the prune counters."""
    today = datetime.now().strftime("%Y-%m-%d")
    if db.get_meta("prune_last") == today:
        return None
    profile = load_yaml("profile.yaml")
    r = db.prune(int(profile.get("retention_days", 30)))
    db.set_meta("prune_last", today)
    if any(r.values()):
        log.info("limpieza: %d descripciones recortadas, %d vaciadas, %d ofertas borradas, %d caducadas, %d fusionadas",
                 r["trimmed"], r["blanked"], r["deleted"], r.get("expired", 0), r.get("merged", 0))
    last = db.get_meta("vacuum_last")
    recently = bool(last) and (datetime.now(timezone.utc) - datetime.fromisoformat(last)) < timedelta(days=7)
    # recortar también libera páginas: compacta cuando ha habido trabajo real, como mucho una vez por semana
    if any(r.values()) and not recently:
        db.vacuum()
        db.set_meta("vacuum_last", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        log.info("base de datos compactada")
    return r


async def ai_daily_backlog(db: DB) -> None:
    """E (2026-12-10): once a day, spend the leftover AI budget on the best unscored
    backlog (eligible 'new' offers by rule score), up to ai_backlog_daily calls/day
    in total (default 50). The per-pass hook still paces new offers at ai_daily_top;
    backfill itself enforces the monthly budget and the provider's daily room."""
    from . import ai as ai_mod
    today = datetime.now().strftime("%Y-%m-%d")
    if db.get_meta("ai_backlog_last") == today:
        return
    profile = load_yaml("profile.yaml")
    if ai_mod.get_provider(profile, db) is None or not db.cvs():
        return
    target = int(profile.get("ai_backlog_daily", 50))
    remaining = target - db.ai_scores_today()
    db.set_meta("ai_backlog_last", today)
    if remaining <= 0:
        return
    eff = dict(profile)
    eff["ai_daily_top"] = max(int(profile.get("ai_daily_top", 20)), target)
    before = db.ai_scores_today()
    await ai_mod.backfill(db, eff, batch=remaining)
    log.info("backlog IA diario: %d ofertas puntuadas (tope %d/día)", db.ai_scores_today() - before, target)


def print_top(jobs: list[Job]) -> None:
    seen = set()
    good = sorted((j for j in jobs if j.eligibility != "no"), key=lambda j: -j.score)
    print(f"\n{len(jobs)} ofertas, {len(good)} compatibles. Top 25:\n")
    for j in good:
        if j.fingerprint in seen:
            continue
        seen.add(j.fingerprint)
        print(f"[{j.score:3}] {j.eligibility:5} {j.work_mode:6} {j.title} — {j.company} ({j.location})")
        print(f"      {'; '.join(j.score_reasons)} | {j.url}")
        if len(seen) >= 25:
            break


async def loop(db: DB, ai_hook=None, tick_min: int = 5) -> None:
    while True:
        try:
            await run_once(db, ai_hook=ai_hook)
        except Exception:
            log.exception("pasada fallida; reintento en %d min", tick_min)
        try:
            if await asyncio.to_thread(db.backup, ROOT / "backups"):
                log.info("copia de seguridad diaria guardada en backups/")
        except Exception:
            log.exception("copia de seguridad fallida")
        try:
            await asyncio.to_thread(maintenance, db)
        except Exception:
            log.exception("mantenimiento fallido")
        try:
            await ai_daily_backlog(db)
        except Exception:
            log.exception("backlog IA diario fallido")
        try:
            await bot.periodic(db)      # daily summary, follow-up reminders, end of a timed pause
        except Exception:
            log.exception("tareas periódicas del bot fallidas")
        await asyncio.sleep(tick_min * 60)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    setup_logging()
    load_env(ROOT / ".env")
    db = DB(str(ROOT / "radar.db"))
    if args.dry_run or args.once:
        asyncio.run(run_once(db, dry_run=args.dry_run))
    else:
        asyncio.run(loop(db))


if __name__ == "__main__":
    main()
