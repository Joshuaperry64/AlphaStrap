"""
AlphaStrap Autonomous SQLite Learning & Memory Store
====================================================
Persists people (auto-assigned aliases like "Person 1", "Person 2", ... until
their real name is learned), observations, behavioral patterns, and general facts.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

DEFAULT_DB_PATH = os.environ.get("ALPHASTRAP_MEMORY_DB", "/data/memory/alphastrap_memory.db")


class MemoryStore:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self):
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS entities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT UNIQUE NOT NULL,
                    real_name TEXT,
                    relation TEXT DEFAULT '',
                    visual_description TEXT DEFAULT '',
                    voice_profile TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    sd_snapshot_path TEXT DEFAULT '',
                    first_seen_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    seen_count INTEGER DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id INTEGER,
                    subject TEXT NOT NULL,
                    activity TEXT DEFAULT '',
                    summary TEXT NOT NULL,
                    sd_snapshot_path TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY(entity_id) REFERENCES entities(id)
                );

                CREATE TABLE IF NOT EXISTS patterns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id INTEGER,
                    subject TEXT NOT NULL,
                    description TEXT NOT NULL,
                    confidence REAL DEFAULT 0.5,
                    occurrences INTEGER DEFAULT 1,
                    last_observed_at REAL NOT NULL,
                    FOREIGN KEY(entity_id) REFERENCES entities(id)
                );

                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    subject TEXT NOT NULL,
                    fact_key TEXT NOT NULL,
                    fact_value TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(subject, fact_key)
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            for col in ("voice_profile TEXT DEFAULT ''", "notes TEXT DEFAULT ''"):
                try:
                    c.execute(f"ALTER TABLE entities ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass

    def _next_person_alias(self, conn: sqlite3.Connection) -> str:
        rows = conn.execute("SELECT alias FROM entities WHERE alias LIKE 'Person %'").fetchall()
        max_n = 0
        for r in rows:
            try:
                n = int(str(r["alias"]).split(" ", 1)[1].strip())
                if n > max_n:
                    max_n = n
            except Exception:
                pass
        return f"Person {max_n + 1}"

    def _find_entity(self, conn: sqlite3.Connection, identifier: str) -> Optional[sqlite3.Row]:
        q = (identifier or "").strip()
        if not q:
            return None
        row = conn.execute(
            "SELECT * FROM entities WHERE lower(alias)=lower(?) OR lower(real_name)=lower(?) LIMIT 1",
            (q, q),
        ).fetchone()
        return row

    def remember_person(
        self,
        alias_or_name: str = "",
        visual_description: str = "",
        real_name: str = "",
        relation: str = "",
        voice_profile: str = "",
        notes: str = "",
        activity: str = "",
        sd_snapshot_path: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        with self._conn() as c:
            existing = self._find_entity(c, alias_or_name) or (
                self._find_entity(c, real_name) if real_name else None
            )
            if existing:
                new_real = real_name.strip() or (existing["real_name"] or "")
                new_desc = visual_description.strip() or (existing["visual_description"] or "")
                new_rel = relation.strip() or (existing["relation"] or "")
                new_voice = voice_profile.strip() or (existing["voice_profile"] or "")
                new_notes = notes.strip() or (existing["notes"] or "")
                new_snap = sd_snapshot_path.strip() or (existing["sd_snapshot_path"] or "")
                c.execute(
                    """
                    UPDATE entities
                    SET real_name=?, visual_description=?, relation=?, voice_profile=?, notes=?,
                        sd_snapshot_path=?, last_seen_at=?, seen_count=seen_count+1
                    WHERE id=?
                    """,
                    (new_real or None, new_desc, new_rel, new_voice, new_notes, new_snap, now, existing["id"]),
                )
                ent_id = existing["id"]
                alias = existing["alias"]
                status = "updated"
            else:
                alias = alias_or_name.strip()
                if not alias or alias.lower() in ("unknown", "stranger", "new person", "someone"):
                    alias = self._next_person_alias(c)
                cur = c.execute(
                    """
                    INSERT INTO entities (alias, real_name, relation, visual_description, voice_profile, notes, sd_snapshot_path, first_seen_at, last_seen_at, seen_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (alias, real_name.strip() or None, relation.strip(), visual_description.strip(), voice_profile.strip(), notes.strip(), sd_snapshot_path.strip(), now, now),
                )
                ent_id = cur.lastrowid
                status = "created"

            if activity.strip():
                c.execute(
                    "INSERT INTO observations (entity_id, subject, activity, summary, sd_snapshot_path, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (ent_id, real_name.strip() or alias, activity.strip(), f"Observed: {activity.strip()}", sd_snapshot_path.strip(), now),
                )

            return {
                "status": status,
                "id": ent_id,
                "alias": alias,
                "real_name": real_name.strip() or None,
            }

    def log_observation(
        self,
        subject: str,
        summary: str,
        activity: str = "",
        pattern_note: str = "",
        sd_snapshot_path: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        subj = (subject or "environment").strip()
        with self._conn() as c:
            ent = self._find_entity(c, subj)
            ent_id = ent["id"] if ent else None
            if ent_id:
                c.execute(
                    "UPDATE entities SET last_seen_at=?, seen_count=seen_count+1 WHERE id=?",
                    (now, ent_id),
                )
            c.execute(
                "INSERT INTO observations (entity_id, subject, activity, summary, sd_snapshot_path, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ent_id, subj, activity.strip(), summary.strip(), sd_snapshot_path.strip(), now),
            )
            if pattern_note.strip():
                self._upsert_pattern_conn(c, ent_id, subj, pattern_note.strip(), 0.15, now)
        return {"status": "logged", "subject": subj}

    def _upsert_pattern_conn(
        self,
        conn: sqlite3.Connection,
        entity_id: Optional[int],
        subject: str,
        description: str,
        confidence_delta: float,
        now: float,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM patterns WHERE lower(subject)=lower(?) AND lower(description)=lower(?) LIMIT 1",
            (subject, description),
        ).fetchone()
        if row:
            new_conf = max(0.1, min(1.0, float(row["confidence"]) + confidence_delta))
            conn.execute(
                "UPDATE patterns SET confidence=?, occurrences=occurrences+1, last_observed_at=? WHERE id=?",
                (new_conf, now, row["id"]),
            )
            return {"status": "reinforced", "confidence": new_conf, "occurrences": row["occurrences"] + 1}
        else:
            init_conf = max(0.2, min(1.0, 0.5 + confidence_delta))
            conn.execute(
                "INSERT INTO patterns (entity_id, subject, description, confidence, occurrences, last_observed_at) VALUES (?, ?, ?, ?, 1, ?)",
                (entity_id, subject, description, init_conf, now),
            )
            return {"status": "created", "confidence": init_conf, "occurrences": 1}

    def update_pattern(self, subject: str, description: str, confidence_delta: float = 0.15) -> dict[str, Any]:
        now = time.time()
        subj = (subject or "user").strip()
        with self._conn() as c:
            ent = self._find_entity(c, subj)
            return self._upsert_pattern_conn(c, ent["id"] if ent else None, subj, description.strip(), confidence_delta, now)

    def save_fact(self, subject: str, key: str, value: str) -> dict[str, Any]:
        now = time.time()
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO facts (subject, fact_key, fact_value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(subject, fact_key) DO UPDATE SET fact_value=excluded.fact_value, updated_at=excluded.updated_at
                """,
                (subject.strip(), key.strip(), value.strip(), now),
            )
        return {"status": "saved", "subject": subject, "key": key}

    def recall(self, query: str = "", limit: int = 12) -> dict[str, Any]:
        q = f"%{(query or '').strip()}%"
        with self._conn() as c:
            if query.strip():
                ents = c.execute(
                    "SELECT * FROM entities WHERE alias LIKE ? OR real_name LIKE ? OR visual_description LIKE ? OR relation LIKE ? ORDER BY last_seen_at DESC LIMIT ?",
                    (q, q, q, q, limit),
                ).fetchall()
                pats = c.execute(
                    "SELECT * FROM patterns WHERE subject LIKE ? OR description LIKE ? ORDER BY confidence DESC, occurrences DESC LIMIT ?",
                    (q, q, limit),
                ).fetchall()
                obs = c.execute(
                    "SELECT * FROM observations WHERE subject LIKE ? OR activity LIKE ? OR summary LIKE ? ORDER BY created_at DESC LIMIT ?",
                    (q, q, q, limit),
                ).fetchall()
                facts = c.execute(
                    "SELECT * FROM facts WHERE subject LIKE ? OR fact_key LIKE ? OR fact_value LIKE ? ORDER BY updated_at DESC LIMIT ?",
                    (q, q, q, limit),
                ).fetchall()
            else:
                ents = c.execute("SELECT * FROM entities ORDER BY last_seen_at DESC LIMIT ?", (limit,)).fetchall()
                pats = c.execute("SELECT * FROM patterns ORDER BY confidence DESC, occurrences DESC LIMIT ?", (limit,)).fetchall()
                obs = c.execute("SELECT * FROM observations ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
                facts = c.execute("SELECT * FROM facts ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            convs = c.execute("SELECT * FROM conversations ORDER BY created_at DESC LIMIT 20").fetchall()

        return {
            "entities": [dict(r) for r in ents],
            "patterns": [dict(r) for r in pats],
            "observations": [dict(r) for r in obs],
            "facts": [dict(r) for r in facts],
            "conversations": list(reversed([dict(r) for r in convs])),
        }

    def save_turn(self, role: str, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        with self._conn() as c:
            c.execute(
                "INSERT INTO conversations (role, text, created_at) VALUES (?, ?, ?)",
                (role.strip(), clean, time.time()),
            )
            c.execute(
                "DELETE FROM conversations WHERE id NOT IN (SELECT id FROM conversations ORDER BY created_at DESC LIMIT 40)"
            )

    def import_snapshot(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        for ent in data.get("entities") or []:
            self.remember_person(
                alias_or_name=str(ent.get("alias", "")),
                visual_description=str(ent.get("visual_description", "")),
                real_name=str(ent.get("real_name") or ""),
                relation=str(ent.get("relation", "")),
                voice_profile=str(ent.get("voice_profile", "")),
                notes=str(ent.get("notes", "")),
                sd_snapshot_path=str(ent.get("sd_snapshot_path", "")),
            )
        for pat in data.get("patterns") or []:
            self.update_pattern(
                subject=str(pat.get("subject", "user")),
                description=str(pat.get("description", "")),
                confidence_delta=0.0,
            )
        for fct in data.get("facts") or []:
            self.save_fact(
                subject=str(fct.get("subject", "user")),
                key=str(fct.get("fact_key", "")),
                value=str(fct.get("fact_value", "")),
            )
        with self._conn() as c:
            existing_cnt = c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            if existing_cnt == 0:
                for cv in data.get("conversations") or []:
                    if cv.get("text"):
                        c.execute(
                            "INSERT INTO conversations (role, text, created_at) VALUES (?, ?, ?)",
                            (str(cv.get("role", "user")), str(cv["text"]), float(cv.get("created_at", time.time()))),
                        )

    def build_context_summary(self) -> str:
        snap = self.export_all()
        parts: list[str] = []
        if snap["entities"]:
            ppl = [
                f"{e['alias']}"
                + (f" (name: {e['real_name']})" if e.get("real_name") else "")
                + (f" [visual: {e['visual_description']}]" if e.get("visual_description") else "")
                + (f" [voice: {e['voice_profile']}]" if e.get("voice_profile") else "")
                for e in snap["entities"][:10]
            ]
            parts.append("Known people: " + "; ".join(ppl))
        if snap["patterns"]:
            pats = [f"{p['subject']} - {p['description']}" for p in snap["patterns"][:8]]
            parts.append("Learned patterns: " + "; ".join(pats))
        if snap["conversations"]:
            recent = [f"{c['role']}: {c['text']}" for c in snap["conversations"][-8:]]
            parts.append("Recent conversation before reconnect:\n" + "\n".join(recent))
        return "\n".join(parts)

    def export_all(self) -> dict[str, Any]:
        return self.recall(query="", limit=200)
