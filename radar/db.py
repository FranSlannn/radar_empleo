from __future__ import annotations

import json
import os
import re
import pathlib
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from .models import Job

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    uid TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    source TEXT, title TEXT, company TEXT, url TEXT, location TEXT,
    salary_text TEXT, eligibility TEXT, eligibility_reason TEXT,
    score INTEGER, reasons TEXT,
    first_seen TEXT, notified_at TEXT
);
CREATE INDEX IF NOT EXISTS jobs_fp ON jobs(fingerprint);
CREATE TABLE IF NOT EXISTS source_runs (
    source TEXT PRIMARY KEY, last_run TEXT, last_ok TEXT, last_count INTEGER,
    consecutive_failures INTEGER DEFAULT 0, last_error TEXT
);
CREATE TABLE IF NOT EXISTS muted_companies (company TEXT PRIMARY KEY, muted_at TEXT);
CREATE TABLE IF NOT EXISTS status_history (
    uid TEXT, status TEXT, changed_at TEXT
);
CREATE TABLE IF NOT EXISTS cvs (
    lang TEXT PRIMARY KEY, filename TEXT, text TEXT, extracted TEXT, uploaded_at TEXT
);
CREATE TABLE IF NOT EXISTS ai_usage (
    day TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# Columns added after the first release; migrate() adds whichever are missing.
JOB_COLUMNS = {
    "description": "TEXT",
    "salary_min": "INTEGER",
    "salary_max": "INTEGER",
    "work_mode": "TEXT",
    "status": "TEXT DEFAULT 'new'",
    "notes": "TEXT",
    "ai_score": "INTEGER",
    "ai_summary": "TEXT",
    "status_changed_at": "TEXT",
    "ai_tried_at": "TEXT",
    "pruned": "INTEGER DEFAULT 0",   # 1 = its description was dropped on purpose; never refill it
    "status_origin": "TEXT",         # "user" (panel/Telegram) or "bulk" (/limpiar): the learning signal
    "last_seen": "TEXT",             # last pass that still found the posting in its board
    "review_score": "INTEGER",       # blind second AI opinion, only for jobs about to be announced
    "review": "TEXT",
    "alt_urls": "TEXT",               # JSON list: same posting seen on other boards (D, 2026-12-10)
}

STATUSES = ["new", "saved", "applied", "interview", "offer", "rejected", "discarded", "expired"]
STATUS_LABELS = {
    "new": "Nueva", "saved": "Guardada", "applied": "Aplicada", "interview": "Entrevista",
    "offer": "Oferta", "rejected": "Rechazada", "discarded": "Descartada", "expired": "Caducada",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: str):
        # shared between the web handlers and the radar loop
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.migrate()

    def migrate(self) -> None:
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        for col, ddl in JOB_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
        self.conn.execute("UPDATE jobs SET status = 'new' WHERE status IS NULL")
        # A (2026-12-10): cap stored scores by eligibility, same rule as filters.cap_score
        self.conn.execute("UPDATE jobs SET score = 25 WHERE eligibility = 'no' AND score > 25")
        self.conn.execute("UPDATE jobs SET score = 60 WHERE eligibility = 'maybe' AND score > 60")
        # Salary cap on stored scores: align rows stored before the cap existed.
        # The minimum comes from the profile at scoring time; for this one-off
        # alignment it can be set with RADAR_MIN_SALARY_EUR (0 = no cap).
        min_salary = int(os.environ.get("RADAR_MIN_SALARY_EUR") or 0)
        if min_salary:
            self.conn.execute("UPDATE jobs SET score = 40 WHERE score > 40 AND "
                              "COALESCE(salary_max, salary_min) IS NOT NULL AND "
                              "COALESCE(salary_max, salary_min) < ?", (min_salary,))
        # Permanently muted companies (e.g. a current employer) can be seeded
        # with RADAR_MUTED_COMPANIES="Empresa A,Empresa B"; empty by default.
        for company in (os.environ.get("RADAR_MUTED_COMPANIES") or "").split(","):
            company = company.strip()
            if company:
                self.conn.execute("INSERT OR IGNORE INTO muted_companies VALUES (?, ?)", (company, now()))
        self.conn.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, score)")
        self.conn.commit()

    def _exec(self, sql: str, params=()) -> sqlite3.Cursor:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    # --- radar ---

    def is_new(self, job: Job) -> bool:
        with self.lock:
            # same posting in another place counts as seen, unless it is stored as 'no' and this one isn't
            row = self.conn.execute(
                "SELECT 1 FROM jobs WHERE uid = ? OR (fingerprint = ? AND (eligibility != 'no' OR ?)) LIMIT 1",
                (job.uid, job.fingerprint, job.eligibility == "no")
            ).fetchone()
        return row is None

    def insert(self, job: Job) -> None:
        self._exec(
            """INSERT OR IGNORE INTO jobs (uid, fingerprint, source, title, company, url, location,
                 salary_text, eligibility, eligibility_reason, score, reasons, first_seen,
                 description, salary_min, salary_max, work_mode, status, ai_score, ai_summary,
                 review_score, review)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',?,?,?,?)""",
            (job.uid, job.fingerprint, job.source, job.title, job.company, job.url, job.location,
             job.salary_text, job.eligibility, job.eligibility_reason, job.score,
             "; ".join(job.score_reasons), now(), job.description[:20000], job.salary_min,
             job.salary_max, job.work_mode, job.ai_score, job.ai_summary, job.review_score, job.review),
        )

    def mark_seen(self, uids: list[str]) -> None:
        """Remember that this pass still found these postings.

        Retention is based on this, not on first_seen: a posting that stays on a board for months
        must not be deleted and re-ingested (which counted it as new and re-downloaded its text).
        """
        stamp = now()
        with self.lock:
            for i in range(0, len(uids), 500):
                chunk = uids[i:i + 500]
                self.conn.execute(
                    f"UPDATE jobs SET last_seen = ? WHERE uid IN ({','.join('?' * len(chunk))})",
                    [stamp, *chunk])
            self.conn.commit()

    def backfill_description(self, job: Job) -> None:
        """Rows from before the migration have no description; fill it when the job reappears.
        Rows whose text was dropped by prune() keep it dropped."""
        if job.description:
            self._exec(
                "UPDATE jobs SET description = ?, work_mode = COALESCE(work_mode, ?) "
                "WHERE uid = ? AND COALESCE(pruned, 0) = 0 AND (description IS NULL OR description = '')",
                (job.description[:20000], job.work_mode, job.uid),
            )

    def mark_notified(self, job: Job) -> None:
        self._exec("UPDATE jobs SET notified_at = ? WHERE uid = ?", (now(), job.uid))

    def last_run(self, source: str) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT last_run FROM source_runs WHERE source = ?", (source,)).fetchone()
        return row["last_run"] if row else None

    def record_run(self, source: str, count: int | None, error: str | None) -> int:
        """Store the outcome; returns consecutive failed/empty runs so far.

        A run that brings offers but reports a partial error (one broken company out of sixty)
        is not a failed run. It used to count as one, so a source that kept delivering climbed
        to hundreds of "failures" and the health signal stopped meaning anything.
        """
        with self.lock:
            row = self.conn.execute(
                "SELECT consecutive_failures FROM source_runs WHERE source = ?", (source,)
            ).fetchone()
            prev = row["consecutive_failures"] if row else 0
            bad = count is None or count == 0
            fails = prev + 1 if bad else 0
            self.conn.execute(
                """INSERT INTO source_runs (source, last_run, last_ok, last_count, consecutive_failures, last_error)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(source) DO UPDATE SET last_run=excluded.last_run,
                     last_ok=COALESCE(excluded.last_ok, source_runs.last_ok),
                     last_count=excluded.last_count, consecutive_failures=excluded.consecutive_failures,
                     last_error=excluded.last_error""",
                (source, now(), None if bad else now(), count, fails, error),
            )
            self.conn.commit()
        return fails

    def source_failures(self, source: str) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT consecutive_failures FROM source_runs WHERE source = ?", (source,)).fetchone()
        return row["consecutive_failures"] if row else 0

    def reset_source_runs(self) -> None:
        """Make every source due on the next pass ("Buscar ahora")."""
        self._exec("UPDATE source_runs SET last_run = NULL")

    def backup(self, folder: pathlib.Path, keep: int = 7) -> pathlib.Path | None:
        """One consistent copy per day (sqlite online backup, safe while the radar runs); keeps the last `keep`."""
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"radar-{datetime.now().strftime('%Y-%m-%d')}.db"
        made = None
        if not target.exists():
            tmp = target.with_suffix(".tmp")
            with self.lock:
                dest = sqlite3.connect(tmp)
                try:
                    self.conn.backup(dest)
                finally:
                    dest.close()
            tmp.replace(target)
            made = target
        for old in sorted(folder.glob("radar-*.db"))[:-keep]:
            old.unlink()
        return made

    # --- mantenimiento ---

    def prune(self, days: int = 30, max_age_days: int = 90, max_desc: int = 8000) -> dict:
        """Free space without losing anything you decided.

        The AI and the local score only read the first ~3k characters of a posting, so longer
        descriptions are cut. The text of irrelevant offers (eligibility 'no') older than `days`
        is dropped, and the ones older than `max_age_days` are deleted. Rows you acted on
        (saved, applied, discarded by hand…) are never touched.
        """
        def older(limit: int) -> str:
            return (datetime.now(timezone.utc) - timedelta(days=limit)).isoformat(timespec="seconds")

        merged = self.merge_duplicates()
        with self.lock:
            trimmed = self.conn.execute(
                "UPDATE jobs SET description = substr(description, 1, ?) WHERE length(description) > ?",
                (max_desc, max_desc)).rowcount
            blanked = self.conn.execute(
                "UPDATE jobs SET description = NULL, pruned = 1 WHERE status = 'new' AND eligibility = 'no' "
                "AND COALESCE(pruned, 0) = 0 AND COALESCE(last_seen, first_seen) < ? "
                "AND length(COALESCE(description, '')) > 0",
                (older(days),)).rowcount
            deleted = self.conn.execute(
                "DELETE FROM jobs WHERE status = 'new' AND eligibility = 'no' "
                "AND COALESCE(last_seen, first_seen) < ?",
                (older(max_age_days),)).rowcount
            # C (2026-12-10): postings the boards stopped listing 45+ days ago expire;
            # anything the user acted on keeps its status.
            stamp = now()
            stale = [r[0] for r in self.conn.execute(
                "SELECT uid FROM jobs WHERE status = 'new' "
                "AND COALESCE(last_seen, first_seen) < ?", (older(45),))]
            expired = 0
            if stale:
                for i in range(0, len(stale), 500):
                    chunk = stale[i:i + 500]
                    expired += self.conn.execute(
                        f"UPDATE jobs SET status = 'expired', status_changed_at = ?, "
                        f"status_origin = 'system' WHERE uid IN ({','.join('?' * len(chunk))})",
                        [stamp, *chunk]).rowcount
                    self.conn.executemany("INSERT INTO status_history VALUES (?, 'expired', ?)",
                                          [(u, stamp) for u in chunk])
            self.conn.commit()
        return {"trimmed": trimmed, "blanked": blanked, "deleted": deleted, "expired": expired, "merged": merged}


    # --- D (2026-12-10): cross-board duplicates of the same posting ---
    _STATUS_PRIORITY = {"applied": 6, "interview": 5, "offer": 4, "saved": 3,
                        "rejected": 2, "discarded": 1, "expired": 0, "new": -1}
    _ELIG_RANK = {"ok": 0, "maybe": 1, "no": 2}

    @staticmethod
    def _desc_tokens(text: str) -> set:
        return set(re.findall(r"[a-záéíóúñ0-9]{4,}", (text or "").lower()))

    @staticmethod
    def _loc_compatible(a: str, b: str) -> bool:
        a, b = (a or "").strip().lower(), (b or "").strip().lower()
        if not a or not b or a == b:
            return True
        if ("remote" in a or "remoto" in a) and ("remote" in b or "remoto" in b):
            return True
        ta = set(re.findall(r"[a-záéíóúñ]{4,}", a)) - {"spain", "españa", "community", "madrid"}
        tb = set(re.findall(r"[a-záéíóúñ]{4,}", b)) - {"spain", "españa", "community", "madrid"}
        return bool(ta & tb)

    def _same_posting(self, r1, r2) -> bool:
        """Conservative: same fingerprint is not enough (it ignores location)."""
        if not self._loc_compatible(r1["location"], r2["location"]):
            return False
        d1, d2 = r1["description"] or "", r2["description"] or ""
        if min(len(d1), len(d2)) < 200:
            return True
        u1 = (r1["url"] or "").split("?")[0].rstrip("/")
        u2 = (r2["url"] or "").split("?")[0].rstrip("/")
        if u1 and u1 == u2:
            return True
        t1, t2 = self._desc_tokens(d1), self._desc_tokens(d2)
        if not t1 or not t2:
            return True
        return len(t1 & t2) / len(t1 | t2) >= 0.35

    def merge_duplicates(self) -> int:
        """Fuse rows that are the same posting on different boards into one.

        Keeper: best eligibility, then longest description, then earliest first_seen.
        The keeper inherits the strongest user decision, the earliest first_seen, the
        longest description, any AI score it lacks, and every other board's URL in
        alt_urls. History rows move to the keeper; merged rows are deleted.
        """
        merged = 0
        with self.lock:
            fps = [r[0] for r in self.conn.execute(
                "SELECT fingerprint FROM jobs GROUP BY fingerprint HAVING COUNT(*) > 1")]
            for fp in fps:
                rows = [dict(r) for r in self.conn.execute(
                    "SELECT * FROM jobs WHERE fingerprint = ?", (fp,))]
                if len(rows) < 2:
                    continue
                rows.sort(key=lambda r: (self._ELIG_RANK.get(r["eligibility"], 1),
                                         -len(r["description"] or ""), r["first_seen"] or ""))
                keeper, rest = rows[0], rows[1:]
                group_merged = 0
                for other in rest:
                    if not self._same_posting(keeper, other):
                        continue
                    alt = json.loads(keeper.get("alt_urls") or "[]")
                    for u in [other["url"]] + json.loads(other.get("alt_urls") or "[]"):
                        if u and u != keeper["url"] and u not in alt:
                            alt.append(u)
                    keeper["alt_urls"] = json.dumps(alt)
                    if len(other["description"] or "") > len(keeper["description"] or ""):
                        keeper["description"] = other["description"]
                    if (other["first_seen"] or "") < (keeper["first_seen"] or "9999"):
                        keeper["first_seen"] = other["first_seen"]
                    if (other["last_seen"] or "") > (keeper["last_seen"] or ""):
                        keeper["last_seen"] = other["last_seen"]
                    if keeper["ai_score"] is None and other["ai_score"] is not None:
                        keeper["ai_score"], keeper["ai_summary"] = other["ai_score"], other["ai_summary"]
                        keeper["ai_tried_at"] = other["ai_tried_at"]
                    if self._STATUS_PRIORITY.get(other["status"], -1) > self._STATUS_PRIORITY.get(keeper["status"], -1):
                        keeper["status"] = other["status"]
                        keeper["status_origin"] = other["status_origin"]
                        keeper["status_changed_at"] = other["status_changed_at"]
                    if not keeper["notified_at"] and other["notified_at"]:
                        keeper["notified_at"] = other["notified_at"]
                    self.conn.execute("UPDATE status_history SET uid = ? WHERE uid = ?",
                                      (keeper["uid"], other["uid"]))
                    self.conn.execute("DELETE FROM jobs WHERE uid = ?", (other["uid"],))
                    merged += 1
                    group_merged += 1
                if group_merged:
                    self.conn.execute(
                        "UPDATE jobs SET alt_urls = ?, description = ?, first_seen = ?, last_seen = ?, "
                        "ai_score = ?, ai_summary = ?, ai_tried_at = ?, status = ?, status_origin = ?, "
                        "status_changed_at = ?, notified_at = ? WHERE uid = ?",
                        (keeper["alt_urls"], keeper["description"], keeper["first_seen"], keeper["last_seen"],
                         keeper["ai_score"], keeper["ai_summary"], keeper["ai_tried_at"], keeper["status"],
                         keeper["status_origin"], keeper["status_changed_at"], keeper["notified_at"], keeper["uid"]))
            self.conn.commit()
        return merged

    def vacuum(self) -> None:
        """Give the disk back after a prune: SQLite never shrinks the file by itself."""
        with self.lock:
            self.conn.execute("VACUUM")

    # --- queries for the Telegram bot ---

    # F1 (2026-12-10): mirror of Job.best_score -- thin postings cap the AI score
    _FINAL = ("CASE WHEN ai_score IS NOT NULL AND COALESCE(length(description), 0) < 200 "
              "THEN MIN(ai_score, score + 10) ELSE COALESCE(ai_score, score) END")

    def stale_candidates(self, days: int, min_score: int) -> list[sqlite3.Row]:
        """New, compatible jobs that are old or weak: what /limpiar offers to discard."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM jobs WHERE status = 'new' AND eligibility IN ('ok','maybe') "
                f"AND (first_seen < ? OR {self._FINAL} < ?)", (cutoff, min_score)).fetchall()

    def discard_many(self, uids: list[str]) -> int:
        n = 0
        for uid in uids:
            n += 1 if self.set_status(uid, "discarded", origin="bulk") else 0
        return n

    def applied_before(self, days: int) -> list[sqlite3.Row]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM jobs WHERE status = 'applied' AND status_changed_at IS NOT NULL "
                "AND status_changed_at <= ?", (cutoff,)).fetchall()

    def new_since(self, iso: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM jobs WHERE first_seen >= ? AND eligibility IN ('ok','maybe') AND status = 'new' "
                f"AND company NOT IN (SELECT company FROM muted_companies) ORDER BY {self._FINAL} DESC", (iso,)).fetchall()

    def unsent_good_since(self, iso: str, threshold: int) -> int:
        with self.lock:
            return self.conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE first_seen >= ? AND notified_at IS NULL AND status = 'new' "
                f"AND eligibility IN ('ok','maybe') AND {self._FINAL} >= ? "
                f"AND company NOT IN (SELECT company FROM muted_companies)", (iso, threshold)).fetchone()[0]

    def unnotified_good(self, threshold: int, maybe_threshold: int, limit: int = 5, days: int = 7,
                        before: str | None = None) -> list[sqlite3.Row]:
        """Stored offers that never got an alert but now deserve one: recent ones only, best first.

        Covers the first-run cap, an AI score that arrived later and a rescore after a CV change.
        `before` leaves out whatever this pass has just inserted.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        before = before or now()
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM jobs WHERE status = 'new' AND notified_at IS NULL "
                f"AND eligibility IN ('ok','maybe') AND {self._FINAL} >= ? "
                f"AND (eligibility = 'ok' OR {self._FINAL} >= ?) "
                # F5 (2026-12-10): with an AI score present, alerts need ai_score >= 78
                f"AND (ai_score IS NULL OR ai_score >= 78) "
                f"AND first_seen >= ? AND first_seen < ? "
                f"AND company NOT IN (SELECT company FROM muted_companies) "
                f"ORDER BY {self._FINAL} DESC LIMIT ?",
                (threshold, maybe_threshold, cutoff, before, limit)).fetchall()

    def add_note(self, uid: str, text: str) -> None:
        row = self.get(uid)
        old = (row["notes"] or "") if row else ""
        stamp = datetime.now().strftime("%d/%m %H:%M")
        self.set_notes(uid, (old + "\n" if old else "") + f"[{stamp}] {text}")

    def get_meta(self, key: str) -> str | None:
        with self.lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._exec("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def is_empty(self) -> bool:
        with self.lock:
            return self.conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() is None

    # --- user state ---

    def set_status(self, uid: str, status: str, origin: str = "user") -> bool:
        if status not in STATUSES:
            raise ValueError(status)
        cur = self._exec("UPDATE jobs SET status = ?, status_changed_at = ?, status_origin = ? WHERE uid = ?",
                         (status, now(), origin, uid))
        if cur.rowcount:
            self._exec("INSERT INTO status_history VALUES (?, ?, ?)", (uid, status, now()))
        return bool(cur.rowcount)

    def set_notes(self, uid: str, notes: str) -> None:
        self._exec("UPDATE jobs SET notes = ? WHERE uid = ?", (notes[:5000], uid))

    def mute(self, company: str) -> None:
        self._exec("INSERT OR IGNORE INTO muted_companies VALUES (?, ?)", (company, now()))

    def unmute(self, company: str) -> None:
        self._exec("DELETE FROM muted_companies WHERE company = ?", (company,))

    def muted(self) -> set[str]:
        with self.lock:
            return {r["company"] for r in self.conn.execute("SELECT company FROM muted_companies")}

    # --- queries for the web ---

    def get(self, uid: str) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute("SELECT * FROM jobs WHERE uid = ?", (uid,)).fetchone()

    def history(self, uid: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM status_history WHERE uid = ? ORDER BY changed_at", (uid,)
            ).fetchall()

    def list_jobs(self, status: str = "new", min_score: int = 0, eligibility: str = "",
                  work_mode: str = "", source: str = "", q: str = "",
                  limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
        where, params = ["company NOT IN (SELECT company FROM muted_companies)"], []
        if status == "active":
            where.append("status NOT IN ('discarded', 'expired')")
        elif status:
            where.append("status = ?"); params.append(status)
        if min_score and status not in ("saved", "discarded"):   # what you marked yourself is never hidden by score
            where.append("COALESCE(ai_score, score) >= ?"); params.append(min_score)
        if eligibility == "compatible":
            where.append("eligibility IN ('ok', 'maybe')")
        elif eligibility:
            where.append("eligibility = ?"); params.append(eligibility)
        if work_mode:
            where.append("work_mode = ?"); params.append(work_mode)
        if source:
            where.append("source = ?"); params.append(source)
        if q:
            where.append("(title LIKE ? OR company LIKE ? OR location LIKE ?)")
            params += [f"%{q}%"] * 3
        sql = (f"SELECT * FROM jobs WHERE {' AND '.join(where)} "
               "ORDER BY COALESCE(ai_score, score) DESC, first_seen DESC LIMIT ? OFFSET ?")
        with self.lock:
            return self.conn.execute(sql, params + [limit, offset]).fetchall()

    def with_status(self, statuses: list[str], limit: int = 10) -> list[sqlite3.Row]:
        """Jobs you moved to one of these states, most recent first (Telegram /guardadas, /aplicadas)."""
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(statuses))}) "
                "ORDER BY status_changed_at DESC LIMIT ?", [*statuses, limit]).fetchall()

    def count_status(self, statuses: list[str]) -> int:
        with self.lock:
            return self.conn.execute(f"SELECT COUNT(*) FROM jobs WHERE status IN ({','.join('?' * len(statuses))})",
                                     statuses).fetchone()[0]

    def by_status(self, statuses: list[str]) -> dict[str, list[sqlite3.Row]]:
        out = {s: [] for s in statuses}
        with self.lock:
            rows = self.conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(statuses))}) "
                "ORDER BY status_changed_at DESC", statuses
            ).fetchall()
        for r in rows:
            out[r["status"]].append(r)
        return out

    def sources(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute("SELECT * FROM source_runs ORDER BY source").fetchall()

    def source_names(self) -> list[str]:
        with self.lock:
            return [r[0] for r in self.conn.execute("SELECT DISTINCT source FROM jobs ORDER BY source")]

    def stats(self, threshold: int = 0) -> dict:
        """Panel numbers. `compatible` counts exactly what the feed shows at that threshold, so
        the headline and the list can no longer disagree (it used to count every eligible offer,
        including the ones the default filter hides).
        """
        with self.lock:
            c = self.conn.execute
            any_compatible = c("SELECT COUNT(*) FROM jobs WHERE eligibility IN ('ok','maybe') "
                               "AND status = 'new'").fetchone()[0]
            compatible = c("SELECT COUNT(*) FROM jobs WHERE eligibility IN ('ok','maybe') "
                           "AND status = 'new' AND COALESCE(ai_score, score) >= ?",
                           (max(0, int(threshold)),)).fetchone()[0]
            return {
                "total": c("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "today": c("SELECT COUNT(*) FROM jobs WHERE first_seen >= date('now')").fetchone()[0],
                "compatible": compatible,
                "compatible_any": any_compatible,
                "below": any_compatible - compatible,
                "threshold": int(threshold),
                "saved": c("SELECT COUNT(*) FROM jobs WHERE status = 'saved'").fetchone()[0],
                "applied": c("SELECT COUNT(*) FROM jobs WHERE status IN ('applied','interview','offer')").fetchone()[0],
                "notified": c("SELECT COUNT(*) FROM jobs WHERE notified_at IS NOT NULL").fetchone()[0],
            }

    # --- CVs and AI usage ---

    def save_cv(self, lang: str, filename: str, text: str, extracted: dict | None) -> None:
        self._exec("INSERT OR REPLACE INTO cvs VALUES (?, ?, ?, ?, ?)",
                   (lang, filename, text, json.dumps(extracted or {}, ensure_ascii=False), now()))

    def update_cv_extracted(self, lang: str, extracted: dict) -> None:
        self._exec("UPDATE cvs SET extracted = ? WHERE lang = ?", (json.dumps(extracted, ensure_ascii=False), lang))

    def cvs(self) -> dict[str, dict]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM cvs").fetchall()
        return {r["lang"]: {**dict(r), "extracted": json.loads(r["extracted"] or "{}")} for r in rows}

    def delete_cv(self, lang: str) -> None:
        self._exec("DELETE FROM cvs WHERE lang = ?", (lang,))

    def log_ai(self, model: str, inp: int, out: int, cost: float) -> None:
        self._exec("INSERT INTO ai_usage VALUES (date('now'), ?, ?, ?, ?)", (model, inp, out, cost))

    def ai_month(self) -> dict:
        with self.lock:
            r = self.conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(cost_usd),0) cost FROM ai_usage "
                "WHERE day >= date('now','start of month')"
            ).fetchone()
        return {"calls": r["n"], "cost_usd": round(r["cost"], 4)}

    def set_ai(self, uid: str, score: int, summary: str) -> None:
        self._exec("UPDATE jobs SET ai_score = ?, ai_summary = ?, ai_tried_at = ? WHERE uid = ?",
                   (score, summary, now(), uid))

    def set_review(self, uid: str, score: int, review: str) -> None:
        self._exec("UPDATE jobs SET review_score = ?, review = ? WHERE uid = ?", (score, review, uid))

    def mark_ai_tried(self, uid: str) -> None:
        self._exec("UPDATE jobs SET ai_tried_at = ? WHERE uid = ?", (now(), uid))

    def ai_calls_today(self, model: str) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM ai_usage WHERE day = date('now') AND model = ?",
                                     (model,)).fetchone()[0]

    _PENDING = ("eligibility IN ('ok','maybe') AND ai_score IS NULL AND ai_tried_at IS NULL "
                "AND status != 'discarded' AND reasons NOT LIKE 'título excluido%' "
                "AND company NOT IN (SELECT company FROM muted_companies)")

    def count_pending_ai(self, min_score: int = 0) -> int:
        with self.lock:
            return self.conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {self._PENDING} AND score >= ?",
                                     (min_score,)).fetchone()[0]

    def pending_ai(self, limit: int, min_score: int = 0) -> list[sqlite3.Row]:
        # best local scores first: the AI only refines the top
        with self.lock:
            return self.conn.execute(
                f"SELECT * FROM jobs WHERE {self._PENDING} AND score >= ? ORDER BY score DESC, first_seen DESC LIMIT ?",
                (min_score, limit)).fetchall()

    def ai_scores_today(self) -> int:
        """Job-scoring AI calls today (CV readings and letters, logged with '#', don't count)."""
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM ai_usage WHERE day = date('now') "
                                     "AND model NOT LIKE '%#%'").fetchone()[0]

    def compatible_rows(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute("SELECT * FROM jobs WHERE eligibility IN ('ok','maybe') "
                                     "AND status != 'discarded'").fetchall()

    def set_local_score(self, uid: str, score: int, reasons: str) -> None:
        self._exec("UPDATE jobs SET score = ?, reasons = ? WHERE uid = ?", (score, reasons, uid))

    @staticmethod
    def row_to_job(r: sqlite3.Row) -> Job:
        source, _, ext = r["uid"].partition(":")
        return Job(source=source, external_id=ext, title=r["title"] or "", company=r["company"] or "",
                   url=r["url"] or "", location=r["location"] or "", description=r["description"] or "",
                   salary_min=r["salary_min"], salary_max=r["salary_max"], salary_text=r["salary_text"] or "",
                   eligibility=r["eligibility"] or "", eligibility_reason=r["eligibility_reason"] or "",
                   score=r["score"] or 0, work_mode=r["work_mode"] or "", ai_score=r["ai_score"],
                   ai_summary=r["ai_summary"] or "", status=r["status"] or "new",
                   review_score=r["review_score"] if "review_score" in r.keys() else None,
                   review=(r["review"] if "review" in r.keys() else "") or "",
                   status_since=r["status_changed_at"] or "",
                   score_reasons=[x for x in (r["reasons"] or "").split("; ") if x])

