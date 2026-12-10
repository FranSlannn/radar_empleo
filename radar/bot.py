"""Telegram: botones de cada aviso, comandos (/top, /pausa, /umbral, /limpiar…), resumen diario,
notas por respuesta y recordatorios de seguimiento. Solo atiende al chat configurado."""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx

from . import telegram
from .db import DB

log = logging.getLogger(__name__)

# letter -> job status it toggles ("pulsar otra vez" lo deja en "new")
TOGGLES = {"s": "saved", "a": "applied", "d": "discarded"}
TOAST = {
    "s": ("⭐ Guardada", "Quitada de guardadas"),
    "a": ("✅ Marcada como aplicada", "Ya no figura como aplicada"),
    "d": ("✖ Descartada", "Vuelve a estar entre las nuevas"),
}
# follow-up answers: letter -> (status, toast)
FOLLOWUP = {"fi": ("interview", "🗣 Pasa a Entrevista"), "fr": ("rejected", "❌ Pasa a Rechazada"),
            "fn": ("applied", "🤷 Anotado: sin respuesta")}
COMMANDS = [
    {"command": "top", "description": "Las mejores ofertas nuevas (/top 10 para más)"},
    {"command": "buscar", "description": "Buscar entre tus ofertas: /buscar linux madrid"},
    {"command": "preparar", "description": "Responde a un aviso con /preparar: carta y CV adaptados"},
    {"command": "guardadas", "description": "Las ofertas que has guardado con ⭐"},
    {"command": "aplicadas", "description": "Ofertas a las que has aplicado y su estado"},
    {"command": "estado", "description": "Cómo va el radar"},
    {"command": "pausa", "description": "Pausar los avisos (/pausa 3 = tres horas)"},
    {"command": "reanudar", "description": "Volver a recibir avisos"},
    {"command": "umbral", "description": "Ver o cambiar la afinidad mínima: /umbral 70"},
    {"command": "resumen", "description": "Resumen diario: /resumen on o /resumen off"},
    {"command": "limpiar", "description": "Descartar ofertas viejas o flojas del feed"},
    {"command": "silenciadas", "description": "Ver y reactivar las empresas silenciadas"},
    {"command": "ayuda", "description": "Lista de comandos"},
]
HELP = ("<b>Comandos</b>\n"
        "/top [n] — mejores ofertas nuevas\n/buscar texto — buscar entre tus ofertas\n"
        "/guardadas — las que guardaste con ⭐\n/aplicadas — a las que aplicaste y cómo van\n/estado — cómo va el radar\n"
        "/pausa [horas] · /reanudar — pausar o reanudar avisos\n/umbral [n] — afinidad mínima para avisar\n"
        "/resumen on|off — resumen diario\n/limpiar [días] — descartar ofertas viejas o flojas\n"
        "/silenciadas — empresas silenciadas\n\n"
        "/preparar — responde a un aviso: carta de presentación y CV adaptados\n"
        "Responde a un aviso con texto y se guarda como nota de esa oferta.")


def _authorized(chat_id) -> bool:
    return str(chat_id) == str(os.getenv("TELEGRAM_CHAT_ID"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def resolve(db: DB, uid: str):
    """Row for a (possibly truncated, callback_data is limited to 64 bytes) job uid."""
    if not uid:
        return None
    row = db.get(uid)
    if row is None:
        with db.lock:
            row = db.conn.execute("SELECT * FROM jobs WHERE uid LIKE ? LIMIT 1", (uid + "%",)).fetchone()
    return row


def keyboard_for(db: DB, row) -> dict:
    return telegram.job_buttons(row["uid"], row["status"], row["company"] in db.muted())


def _company_key(company: str) -> str:
    return hashlib.sha1(company.encode()).hexdigest()[:12]


def muted_keyboard(db: DB) -> dict | None:
    names = sorted(db.muted())
    if not names:
        return None
    return {"inline_keyboard": [[{"text": f"🔊 Reactivar {n}"[:60], "callback_data": f"u|{_company_key(n)}"}]
                                for n in names[:30]]}


# ---------------- pause ----------------

def is_paused(db: DB) -> bool:
    v = db.get_meta("pause_until")
    if not v:
        return False
    if v == "forever":
        return True
    try:
        return _now() < datetime.fromisoformat(v)
    except ValueError:
        return False


def set_pause(db: DB, hours: float | None) -> str:
    db.set_meta("pause_started", _now().isoformat(timespec="seconds"))
    if hours is None:
        db.set_meta("pause_until", "forever")
        return "hasta que escribas /reanudar"
    until = _now() + timedelta(hours=hours)
    db.set_meta("pause_until", until.isoformat(timespec="seconds"))
    return f"{hours:g} h (hasta las {until.astimezone().strftime('%H:%M')})"


def end_pause(db: DB, threshold: int) -> str | None:
    """Clear the pause; returns the 'what you missed' notice (None if there was no pause)."""
    started = db.get_meta("pause_started")
    db.set_meta("pause_until", "")
    db.set_meta("pause_started", "")
    if not started:
        return None
    n = db.unsent_good_since(started, threshold)
    return (f"▶️ Avisos activados de nuevo. Mientras estabas en pausa llegaron <b>{n}</b> ofertas por encima de "
            f"{threshold}. Escribe /top para verlas." if n else "▶️ Avisos activados de nuevo. No te perdiste nada importante.")


# ---------------- callbacks (buttons) ----------------

def handle_callback(db: DB, data: str, chat_id) -> str:
    """Apply one button press and return the toast text. Pressing again undoes it."""
    if not _authorized(chat_id):
        return "No autorizado"
    action, _, ref = (data or "").partition("|")

    if action == "noop":
        return "·"
    if action == "u":      # reactivate a muted company (from /silenciadas)
        for name in db.muted():
            if _company_key(name) == ref:
                db.unmute(name)
                return f"🔊 {name} reactivada"
        return "Esa empresa ya no estaba silenciada"
    if action == "L":      # confirmed /limpiar
        try:
            days = int(ref)
        except ValueError:
            return "Acción desconocida"
        n = db.discard_many([r["uid"] for r in db.stale_candidates(days, CLEAN_MIN_SCORE)])
        return f"🧹 {n} ofertas descartadas"

    row = resolve(db, ref)
    if row is None:
        return "Oferta no encontrada"
    if action in TOGGLES:
        target = TOGGLES[action]
        undo = row["status"] == target
        db.set_status(row["uid"], "new" if undo else target)
        return TOAST[action][1 if undo else 0]
    if action in FOLLOWUP:
        status, toast = FOLLOWUP[action]
        if action == "fn":
            db.set_meta(f"fu:{row['uid']}", "2")        # no more reminders for this one
        else:
            db.set_status(row["uid"], status)
        return toast
    if action == "m":
        if row["company"] in db.muted():
            db.unmute(row["company"])
            return f"🔊 {row['company']} reactivada"
        db.mute(row["company"])
        return f"🔇 {row['company']} silenciada"
    return "Acción desconocida"


_ERRORS = ("No ", "Oferta no", "Acción", "Esa empresa")
CLEAN_MIN_SCORE = 50


async def _call(client: httpx.AsyncClient, method: str, payload: dict) -> None:
    r = await client.post(telegram.api_url(method), json=payload)
    if r.status_code >= 400 and "not modified" not in r.text:   # an unchanged keyboard is not an error
        log.warning("Telegram %s: HTTP %s", method, r.status_code)


async def _say(client: httpx.AsyncClient, text: str, buttons: dict | None = None) -> int:
    return await telegram.send(client, text, buttons)


async def _send_rows(client: httpx.AsyncClient, db: DB, rows, empty: str) -> None:
    if not rows:
        await _say(client, empty)
        return
    for r in rows:
        await telegram.send_job(client, db, db.row_to_job(r), keyboard_for(db, r))
        await asyncio.sleep(0.4)


async def _on_callback(client: httpx.AsyncClient, db: DB, cq: dict) -> None:
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    data = cq.get("data", "")
    text = handle_callback(db, data, chat_id)
    await _call(client, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "" if text == "·" else text})
    if text.startswith(_ERRORS) or not msg or text == "·":
        return
    action, _, ref = data.partition("|")
    if action == "u":      # the /silenciadas list: redraw it without the company just reactivated
        kb = muted_keyboard(db)
        await _call(client, "editMessageText", {
            "chat_id": chat_id, "message_id": msg["message_id"],
            "text": "Empresas silenciadas. Pulsa una para reactivarla:" if kb else "No quedan empresas silenciadas.",
            **({"reply_markup": kb} if kb else {}),
        })
        return
    if action == "L":      # /limpiar confirmed: replace the question with the result
        await _call(client, "editMessageText", {"chat_id": chat_id, "message_id": msg["message_id"], "text": text})
        return
    if action in FOLLOWUP:  # follow-up reminder answered: leave the outcome instead of the buttons
        await _call(client, "editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": msg["message_id"],
            "reply_markup": {"inline_keyboard": [[{"text": text, "callback_data": "noop|"}]]}})
        return
    row = resolve(db, ref)
    if row is not None:   # the message itself shows the new state (badge, struck-through title) and keeps every button
        await _call(client, "editMessageText", {
            "chat_id": chat_id, "message_id": msg["message_id"], "parse_mode": "HTML",
            "disable_web_page_preview": True, "text": telegram.format_job(db.row_to_job(row), row["company"] in db.muted()),
            "reply_markup": keyboard_for(db, row)})


# ---------------- commands ----------------

def _profile() -> dict:
    from . import main as radar
    return radar.load_yaml("profile.yaml")


def _threshold() -> int:
    return int(_profile().get("notify_threshold", 75))


def _arg_int(arg: str, lo: int, hi: int) -> int | None:
    try:
        n = int(arg)
    except ValueError:
        return None
    return n if lo <= n <= hi else None


async def cmd_top(client, db, arg):
    n = _arg_int(arg, 1, 15) if arg else 5
    if n is None:
        return await _say(client, "Uso: /top o /top 10 (de 1 a 15)")
    await _send_rows(client, db, db.list_jobs(status="new", eligibility="compatible", limit=n), "No hay ofertas nuevas ahora mismo.")


async def cmd_buscar(client, db, arg):
    if len(arg) < 2:
        return await _say(client, "Uso: /buscar texto, por ejemplo /buscar linux madrid")
    rows = db.list_jobs(status="active", eligibility="compatible", q=arg, limit=5)
    await _send_rows(client, db, rows, f"No encontré nada con «{html.escape(arg)}».")


STATE_NAME = {"applied": "Aplicada", "interview": "Entrevista", "offer": "Oferta", "rejected": "Rechazada"}


async def cmd_guardadas(client, db, arg):
    total = db.count_status(["saved"])
    if not total:
        return await _say(client, "No tienes ofertas guardadas. Pulsa ⭐ en un aviso para guardar una.")
    await _say(client, f"⭐ Tienes <b>{total}</b> guardadas" + (" (las 10 más recientes):" if total > 10 else ":"))
    await _send_rows(client, db, db.with_status(["saved"], 10), "")


async def cmd_aplicadas(client, db, arg):
    states = ["applied", "interview", "offer"]
    rows = db.with_status(states, 10)
    if not rows:
        return await _say(client, "Aún no has marcado ninguna oferta como aplicada.")
    counts = " · ".join(f"{STATE_NAME[s]}: {n}" for s in states if (n := db.count_status([s])))
    await _say(client, f"✅ <b>Aplicadas</b> — {counts}")
    await _send_rows(client, db, rows, "")


async def cmd_pausa(client, db, arg):
    hours = None
    if arg:
        try:
            hours = float(arg.replace(",", "."))
        except ValueError:
            return await _say(client, "Uso: /pausa (hasta /reanudar) o /pausa 3 (tres horas)")
        if not 0 < hours <= 24 * 14:
            return await _say(client, "Pon entre 1 minuto y 14 días, por ejemplo /pausa 3")
    await _say(client, f"⏸ Avisos en pausa {set_pause(db, hours)}. El radar sigue buscando y guardando.")


async def cmd_reanudar(client, db, arg):
    await _say(client, end_pause(db, _threshold()) or "Los avisos ya estaban activos.")


async def cmd_umbral(client, db, arg):
    from . import main as radar
    cur = _threshold()
    if not arg:
        return await _say(client, f"Afinidad mínima para avisar: <b>{cur}</b>. Cámbiala con /umbral 70 (de 40 a 100).")
    n = _arg_int(arg, 40, 100)
    if n is None:
        return await _say(client, "Pon un número entre 40 y 100, por ejemplo /umbral 70")
    p = radar.load_yaml("profile.yaml")
    p["notify_threshold"] = n
    radar.write_profile(p)
    await _say(client, f"✅ Umbral cambiado de {cur} a <b>{n}</b>. Se aplica desde la próxima búsqueda.")


async def cmd_resumen(client, db, arg):
    a = arg.lower()
    if a not in ("on", "off", ""):
        return await _say(client, "Uso: /resumen on o /resumen off")
    if a:
        db.set_meta("summary_on", "1" if a == "on" else "0")
    on = db.get_meta("summary_on") != "0"
    hour = int(_profile().get("daily_summary_hour", 9))
    await _say(client, f"Resumen diario: <b>{'activado' if on else 'desactivado'}</b>"
                       + (f" (a las {hour}:00, hora de tu PC)." if on else "."))


async def cmd_limpiar(client, db, arg):
    days = _arg_int(arg, 1, 365) if arg else 14
    if days is None:
        return await _say(client, "Uso: /limpiar o /limpiar 30 (días, de 1 a 365)")
    n = len(db.stale_candidates(days, CLEAN_MIN_SCORE))
    if not n:
        return await _say(client, "Nada que limpiar: no hay ofertas nuevas viejas ni flojas.")
    await _say(client, f"Hay <b>{n}</b> ofertas nuevas con más de {days} días o con afinidad menor de {CLEAN_MIN_SCORE}. "
                       "¿Las descarto? No se borran: quedan en «Descartadas» del panel.",
               {"inline_keyboard": [[{"text": f"🧹 Descartar {n}", "callback_data": f"L|{days}"}]]})


async def cmd_estado(client, db, arg):
    prof = _profile()
    thr = int(prof.get("notify_threshold", 75))
    st = db.stats(thr)
    cap = int(prof.get("ai_daily_top", 20))
    runs = db.sources()
    bad = [f"{r['source']} ({r['consecutive_failures']})" for r in runs if r["consecutive_failures"]]
    last = max((r["last_run"] for r in runs if r["last_run"]), default=None)
    ago = ""
    if last:
        mins = int((_now() - datetime.fromisoformat(last)).total_seconds() // 60)
        ago = f"hace {mins} min" if mins < 120 else f"hace {mins // 60} h"
    lines = [
        "<b>Estado del radar</b>",
        f"• Última búsqueda: {ago or 'aún ninguna'} · {len(runs)} fuentes",
        f"• Fuentes con problemas: {', '.join(bad) if bad else 'ninguna ✅'}",
        f"• Nuevas compatibles ≥ {thr}: {st['compatible']}"
        + (f" (y {st['below']} por debajo)" if st["below"] else "")
        + f" · nuevas hoy: {st['today']}",
        f"• IA hoy: {db.ai_scores_today()}/{cap} ofertas",
        f"• Umbral de aviso: {thr}",
        f"• Avisos: {'⏸ en pausa' if is_paused(db) else 'activos'} · resumen diario: "
        f"{'no' if db.get_meta('summary_on') == '0' else 'sí'}",
    ]
    await _say(client, "\n".join(lines))


async def cmd_silenciadas(client, db, arg):
    kb = muted_keyboard(db)
    await _say(client, "Empresas silenciadas. Pulsa una para reactivarla:" if kb else "No tienes ninguna empresa silenciada.", kb)


async def cmd_ayuda(client, db, arg):
    await _say(client, HELP)


HANDLERS = {"top": cmd_top, "buscar": cmd_buscar, "guardadas": cmd_guardadas, "aplicadas": cmd_aplicadas, "pausa": cmd_pausa, "reanudar": cmd_reanudar, "umbral": cmd_umbral,
            "resumen": cmd_resumen, "limpiar": cmd_limpiar, "estado": cmd_estado, "silenciadas": cmd_silenciadas,
            "ayuda": cmd_ayuda, "start": cmd_ayuda}


async def _on_message(client: httpx.AsyncClient, db: DB, msg: dict) -> None:
    if not _authorized((msg.get("chat") or {}).get("id")):
        return
    text = (msg.get("text") or "").strip()
    if text.split(" ")[0].split("@")[0].lower() == "/preparar":
        reply = msg.get("reply_to_message") or {}
        uid = db.get_meta(f"msg:{reply.get('message_id')}") if reply else None
        if not uid or not db.get(uid):
            return await _say(client, "Responde con /preparar a un aviso de oferta para preparar la candidatura.")
        from . import letters
        await _say(client, "✍️ Preparando la candidatura… tarda unos segundos.")
        return await letters.prepare_and_send(client, db, uid, _profile())
    if text.startswith("/"):
        head, _, arg = text.partition(" ")
        handler = HANDLERS.get(head[1:].split("@")[0].lower())
        if handler:
            return await handler(client, db, arg.strip())
        return await _say(client, "No conozco ese comando. Escribe /ayuda.")
    reply = msg.get("reply_to_message")
    if reply and text:          # a text reply to an alert becomes a note on that job
        uid = db.get_meta(f"msg:{reply.get('message_id')}")
        if uid and db.get(uid):
            db.add_note(uid, text[:1000])
            return await _say(client, "📝 Nota guardada en esa oferta (la verás en el panel).")


# ---------------- periodic: daily summary and follow-ups ----------------

async def _daily_summary(client: httpx.AsyncClient, db: DB, prof: dict) -> None:
    if db.get_meta("summary_on") == "0" or is_paused(db):
        return
    now, today = datetime.now(), datetime.now().strftime("%Y-%m-%d")
    if now.hour < int(prof.get("daily_summary_hour", 9)) or db.get_meta("summary_last") == today:
        return
    db.set_meta("summary_last", today)          # first, so a crash can never send it twice
    since = (_now() - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = db.new_since(since)
    thr = int(prof.get("notify_threshold", 75))
    good = [r for r in rows if (r["ai_score"] if r["ai_score"] is not None else r["score"]) >= thr]
    bad = [r["source"] for r in db.sources() if r["consecutive_failures"]]
    lines = ["☀️ <b>Resumen del día</b>",
             f"• Ofertas nuevas en 24 h: {len(rows)} (por encima de {thr}: {len(good)})",
             f"• IA hoy: {db.ai_scores_today()}/{int(prof.get('ai_daily_top', 20))}"]
    if bad:
        lines.append(f"• ⚠️ Fuentes con problemas: {', '.join(bad)}")
    lines.append("• Las 3 mejores:" if rows else "• Nada nuevo desde ayer.")
    await _say(client, "\n".join(lines))
    for r in rows[:3]:
        await telegram.send_job(client, db, db.row_to_job(r), keyboard_for(db, r))
        await asyncio.sleep(0.4)


async def _pause_expired(client: httpx.AsyncClient, db: DB, prof: dict) -> None:
    v = db.get_meta("pause_until")
    if v and v != "forever" and not is_paused(db):
        msg = end_pause(db, int(prof.get("notify_threshold", 75)))
        if msg:
            await _say(client, msg)


FOLLOWUP_DAYS = (7, 14)


async def _followups(client: httpx.AsyncClient, db: DB) -> None:
    if is_paused(db):
        return
    for r in db.applied_before(FOLLOWUP_DAYS[0]):
        sent = int(db.get_meta(f"fu:{r['uid']}") or 0)
        if sent >= len(FOLLOWUP_DAYS):
            continue
        age = (_now() - datetime.fromisoformat(r["status_changed_at"])).days
        if age < FOLLOWUP_DAYS[sent]:
            continue
        data = r["uid"][:56]
        mid = await _say(client, f"📬 Hace {age} días aplicaste a <b>{html.escape(r['title'])}</b> "
                                 f"({html.escape(r['company'])}). ¿Te han contestado?",
                         {"inline_keyboard": [[{"text": "🗣 Entrevista", "callback_data": f"fi|{data}"},
                                               {"text": "❌ Rechazada", "callback_data": f"fr|{data}"},
                                               {"text": "🤷 Sin respuesta", "callback_data": f"fn|{data}"}]]})
        if mid:
            db.set_meta(f"fu:{r['uid']}", str(sent + 1))
            db.set_meta(f"msg:{mid}", r["uid"])


async def periodic(db: DB) -> None:
    """Called by the radar loop after every pass; each piece decides by itself whether it is due."""
    if not telegram.configured():
        return
    prof = _profile()
    async with httpx.AsyncClient(timeout=30) as client:
        await _pause_expired(client, db, prof)
        await _daily_summary(client, db, prof)
        await _followups(client, db)


# ---------------- polling ----------------

async def poll(db: DB) -> None:
    if not telegram.configured():
        log.info("Telegram no configurado; bot desactivado")
        return
    offset = 0
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            await _call(client, "setMyCommands", {"commands": COMMANDS})
        except Exception as ex:
            log.warning("bot: no se pudo registrar el comando (%s)", type(ex).__name__)
        while True:
            try:
                r = await client.get(telegram.api_url("getUpdates"), params={
                    "timeout": 50, "offset": offset, "allowed_updates": '["callback_query","message"]'})
                r.raise_for_status()
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    try:
                        if upd.get("callback_query"):
                            await _on_callback(client, db, upd["callback_query"])
                        elif upd.get("message"):
                            await _on_message(client, db, upd["message"])
                    except Exception:
                        log.exception("bot: fallo atendiendo una actualización")
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                # the status code only, never the URL: it carries the token. 409 = another process polls this bot
                code = getattr(getattr(ex, "response", None), "status_code", "")
                log.warning("bot: %s %s", type(ex).__name__, code)
                await asyncio.sleep(10)
