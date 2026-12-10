from __future__ import annotations

import html
import logging
import os

import httpx

from .models import Job

log = logging.getLogger(__name__)

ELIG_ICON = {"ok": "🟢", "maybe": "🟡", "no": "🔴"}
MODE_LABEL = {"remote": "🏠 Remoto", "hybrid": "🏢 Híbrido", "onsite": "📍 Presencial"}
PANEL_URL = os.getenv("RADAR_PANEL_URL", "http://localhost:8765")


def configured() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))


def api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{os.getenv('TELEGRAM_BOT_TOKEN')}/{method}"


STATUS_BADGE = {"saved": "⭐ GUARDADA", "applied": "✅ APLICADA", "interview": "🗣 EN ENTREVISTA", "offer": "🎉 OFERTA",
                "rejected": "❌ RECHAZADA", "discarded": "✖ DESCARTADA"}
CLOSED = ("rejected", "discarded")   # title struck through: this one is off the table


def badge(job: Job, muted: bool = False) -> str:
    """First line of the message when you have already acted on the offer; '' for a plain new one."""
    parts = []
    if job.status in STATUS_BADGE:
        since = f" · desde {job.status_since[8:10]}/{job.status_since[5:7]}" if len(job.status_since) >= 10 else ""
        parts.append(STATUS_BADGE[job.status] + since)
    if muted:
        parts.append("🔇 empresa silenciada")
    return " · ".join(parts)


def format_job(job: Job, muted: bool = False) -> str:
    e = html.escape
    title = f"<b>{e(job.title)}</b>"
    if job.status in CLOSED:
        title = f"<s>{title}</s>"
    lines = [f"{title} — {e(job.company)}"]
    if b := badge(job, muted):
        lines.insert(0, f"<b>{b}</b>")
    mode = MODE_LABEL.get(job.work_mode, "")
    lines.append(f"{ELIG_ICON.get(job.eligibility, '')} {mode} · {e(job.eligibility_reason)}".strip())
    if job.ai_score is not None:
        lines.append(f"🎯 {job.ai_score}/100 (IA) · {e(job.ai_summary)}")
        if job.review_score is not None:
            gap = abs(job.review_score - job.ai_score)
            flag = f"⚠️ discrepancia de {gap} pts · " if gap > 10 else ""
            lines.append(f"🕵️ 2ª opinión: {job.review_score}/100 · {flag}{e(job.review)}")
    else:
        lines.append(f"🎯 {job.score}/100 · {e('; '.join(job.score_reasons))}")
    salary = job.salary_text or (
        f"{job.salary_min:,}–{job.salary_max:,}" if job.salary_min and job.salary_max else ""
    )
    if salary:
        lines.append(f"💰 {e(salary)}")
    lines.append(f"🔗 <a href=\"{e(job.url, quote=True)}\">Ver oferta</a> · {e(job.source)}")
    return "\n".join(lines)


def job_buttons(uid: str, status: str = "new", muted: bool = False) -> dict:
    """Four buttons that show the current state; pressing one again undoes it."""
    data = uid[:56]   # callback_data is limited to 64 bytes
    mark = lambda on, label_on, label_off: label_on if on else label_off
    return {"inline_keyboard": [
        [{"text": mark(status == "saved", "⭐ Guardada ✓", "⭐ Guardar"), "callback_data": f"s|{data}"},
         {"text": mark(status == "applied", "✅ Aplicada ✓", "✅ Aplicada"), "callback_data": f"a|{data}"}],
        [{"text": mark(status == "discarded", "✖ Descartada ✓", "✖ Descartar"), "callback_data": f"d|{data}"},
         {"text": mark(muted, "🔊 Reactivar empresa", "🔇 Silenciar empresa"), "callback_data": f"m|{data}"}],
    ]}


async def send(client: httpx.AsyncClient, text: str, buttons: dict | None = None) -> int:
    """Send a message. Returns its Telegram message id (truthy) or 0 on failure."""
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not configured():
        return 0
    payload = {"chat_id": chat, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = buttons
    try:
        r = await client.post(api_url("sendMessage"), json=payload)
        if r.status_code == 429:
            log.warning("Telegram rate limit; mensaje omitido")
            return 0
        r.raise_for_status()
        return int((r.json().get("result") or {}).get("message_id") or 1)
    except httpx.HTTPError as ex:
        # never log the URL: it contains the token
        log.error("Telegram falló: %s", type(ex).__name__)
        return 0


async def send_job(client: httpx.AsyncClient, db, job: Job, buttons: dict | None = None) -> int:
    """Send one job alert with its buttons and remember which message belongs to which job
    (so a text reply to the message can become a note on that job). Shows the state you gave it."""
    muted = job.company in db.muted()
    mid = await send(client, format_job(job, muted), buttons or job_buttons(job.uid, job.status, muted))
    if mid:
        db.set_meta(f"msg:{mid}", job.uid)
    return mid
