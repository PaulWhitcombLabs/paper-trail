"""Concordance core ledger — append-only, hash-chained evidence/claim store.

Stdlib only (Python 3.11 or newer). Use ``python3 run.py --help`` for
commands; see ``references/python-api.md`` for the Python surface.

Storage model
-------------
``event`` is the source of truth: an append-only log whose rows are chained by
SHA-256 over ``prev_hash`` plus the canonical serialisation of the row's own
fields. Every other table is a projection maintained in the same transaction as
the event that caused it. Nothing here rewrites approved material -- lifecycle
transitions are themselves recorded as decisions, and a correction is a new
revision event rather than an edit of history.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import source_text

__all__ = ["Ledger", "LedgerError", "show_controls"]

GENESIS_HASH = "0" * 64

ACTOR_KINDS = ("human", "agent", "system")
SOURCE_KINDS = ("pdf", "webpage", "note", "brief")
CLAIM_KINDS = ("event", "interpretation")
STATUSES = ("documented", "inferred", "contested", "withdrawn", "unresolved")
RELATIONS = ("supports", "contradicts", "qualifies", "misattributed")
VERDICTS = ("confirmed", "quote_not_found", "wrong_source", "wrong_author",
            "wrong_locator", "opposite_sense", "unverifiable_source")
TARGET_TYPES = ("claim", "evidence", "attribution", "revision")
VERBS = ("approve", "reject", "withdraw")

# target_type -> projection table holding that material's lifecycle.
_TARGET_TABLES = {
    "claim": "claim",
    "evidence": "evidence",
    "attribution": "attribution",
    "revision": "revision",
}

_SCHEMA_FILENAME = "schema.sql"


class LedgerError(Exception):
    """Any contract violation raised by the ledger's public API."""


# C0 and C1 controls, bidirectional overrides, line separators and lone
# surrogates: each can redraw or reorder what a person is reading.
_CONTROLS = re.compile(
    "[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")


def show_controls(text) -> str:
    """*text* with every control character written out as a visible escape."""
    return _CONTROLS.sub(
        lambda m: m.group().encode("unicode_escape").decode("ascii"), str(text))


def _utc_now() -> str:
    """UTC ISO-8601, millisecond precision, explicit Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _canonical(payload: dict) -> str:
    """Stable JSON for hashing: sorted keys, no incidental whitespace."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _check_enum(value, allowed, label):
    if value not in allowed:
        raise LedgerError(
            f"invalid {label} {value!r}; expected one of {', '.join(allowed)}")
    return value


def _as_json(value, label):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise LedgerError(f"{label} must be a JSON-able dict or None, got {type(value).__name__}")
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise LedgerError(f"{label} is not JSON-serialisable: {exc}") from exc


def _int_id(value, label):
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerError(f"{label} must be an int id, got {value!r}")
    return value


_PROBLEM = {
    "wrong_author": "the wrong author is credited",
    "wrong_locator": "it is not in the cited section",
    "opposite_sense": ("the source marks that passage contested, so it may say the "
                       "opposite"),
}


def _require_ledger(con, path, create) -> None:
    """Refuse, before writing anything, a database that is not a ledger."""
    def columns(db, table):
        return {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}

    with contextlib.closing(sqlite3.connect(":memory:")) as model:
        model.executescript(_schema_sql())
        expected = {
            name: columns(model, name) for (name,) in model.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%'")}
    objects = con.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    if not objects and create:
        return
    tables = {name for kind, name in objects if kind == "table"}
    matching = {t for t in tables & set(expected) if expected[t] <= columns(con, t)}
    if matching == set(expected):
        return
    # A ledger whose creation was interrupted, or is under way elsewhere.
    if create and tables and tables == matching:
        return
    raise LedgerError(f"{path} is not a Concordance ledger; nothing was changed")


def _schema_sql() -> str:
    """Locate schema.sql next to the package (repo root) or one level up."""
    here = Path(__file__).resolve()
    candidates = [
        here.parent.parent / _SCHEMA_FILENAME,   # <repo>/schema.sql
        here.parent / _SCHEMA_FILENAME,          # <repo>/concordance/schema.sql
        Path.cwd() / _SCHEMA_FILENAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise LedgerError(
        "schema.sql not found; looked in " + ", ".join(str(c) for c in candidates))


class Ledger:
    """One SQLite file per workspace. Open with :meth:`Ledger.open`."""

    def __init__(self, con: sqlite3.Connection, path: Path):
        self._con = con
        self.path = path
        self._sources: dict = {}
        self._parsed: dict = {}
        self._files: dict = {}      # digest -> text read from an original file
        self._stamp = None

    # ------------------------------------------------------------ lifecycle --

    @classmethod
    def open(cls, path, *, create=True) -> "Ledger":
        """Open the ledger at *path*; make it only when *create* is true."""
        if not isinstance(path, (str, Path)):
            raise LedgerError(f"path must be str or Path, got {type(path).__name__}")
        resolved = Path(path)
        if not create and not resolved.is_file():
            raise LedgerError(f"ledger file does not exist: {resolved}")
        if resolved.parent and not resolved.parent.exists():
            raise LedgerError(f"parent directory does not exist: {resolved.parent}")
        con = None
        try:
            con = sqlite3.connect(str(resolved), isolation_level=None)
            con.row_factory = sqlite3.Row
            _require_ledger(con, resolved, create)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            con.executescript(_schema_sql())
            con.execute("PRAGMA foreign_keys=ON")
        except (sqlite3.Error, LedgerError) as exc:
            if con is not None:
                con.close()
            if isinstance(exc, LedgerError):
                raise
            raise LedgerError(f"cannot open {resolved} as a ledger: {exc}") from exc
        return cls(con, resolved)

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------- internals --

    @property
    def _db(self) -> sqlite3.Connection:
        if self._con is None:
            raise LedgerError("ledger is closed")
        return self._con

    @contextlib.contextmanager
    def _tx(self):
        con = self._db
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise

    @staticmethod
    def _digest(prev_hash, ts, actor_id, event_type, payload_json) -> str:
        material = "\x1f".join(
            [prev_hash, ts, str(actor_id), event_type, payload_json])
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _append_event(self, con, actor_id, event_type, payload) -> int:
        row = con.execute("SELECT hash FROM event ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = row["hash"] if row else GENESIS_HASH
        ts = _utc_now()
        payload_json = _canonical(payload)
        digest = self._digest(prev_hash, ts, actor_id, event_type, payload_json)
        cur = con.execute(
            "INSERT INTO event (ts, actor_id, event_type, payload_json, prev_hash, hash)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (ts, actor_id, event_type, payload_json, prev_hash, digest))
        return cur.lastrowid

    @staticmethod
    def _link(con, table, row_id, event_id) -> None:
        con.execute(f"UPDATE {table} SET event_id = ? WHERE id = ?", (event_id, row_id))

    def _actor_kind(self, con, actor_id, label="actor_id") -> str:
        _int_id(actor_id, label)
        row = con.execute("SELECT kind FROM actor WHERE id = ?", (actor_id,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown {label}: {actor_id}")
        return row["kind"]

    def _row(self, con, table, row_id, label):
        _int_id(row_id, label)
        row = con.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            raise LedgerError(f"unknown {label}: {row_id}")
        return row

    def _open_claim(self, con, claim_id):
        """A claim that may still accept new proposals attached to it."""
        claim = self._row(con, "claim", claim_id, "claim_id")
        if claim["status"] == "withdrawn":
            raise LedgerError(f"claim {claim_id} is withdrawn; it accepts no new material")
        if claim["lifecycle"] == "rejected":
            raise LedgerError(f"claim {claim_id} was rejected; it accepts no new material")
        return claim

    # ---------------------------------------------------------------- checks --

    def saved_sources(self) -> dict:
        """Source id to stored text as the matcher reads it (None without text).

        Each source is parsed once per open ledger. The event rows are read
        again only after a write, here or by another connection, and only a
        source that was added or whose record changed is parsed again.
        """
        stamp = (self._db.execute("PRAGMA data_version").fetchone()[0],
                 self._db.total_changes)
        if stamp != self._stamp:
            parsed = {}
            for row in self._db.execute(
                    "SELECT id, payload_json FROM event"
                    " WHERE event_type = 'source.added' ORDER BY id"):
                entry = self._parsed.get(row["id"])
                if entry is None or entry[0] != row["payload_json"]:
                    payload = json.loads(row["payload_json"])
                    meta = payload.get("meta") or {}
                    entry = (row["payload_json"], payload["source_id"],
                             source_text.from_stored(
                                 meta, path=meta.get("origin_path") or None))
                parsed[row["id"]] = entry
            self._parsed = parsed
            self._sources = {sid: saved for _raw, sid, saved in parsed.values()}
            self._stamp = stamp
        return self._sources

    def saved_source(self, source_id):
        """The stored text of one source, or None."""
        return self.saved_sources().get(source_id)

    def passage_check(self, source_id, quote_text) -> str:
        """'found', 'not_found', or 'unverified' (the source has no stored text)."""
        saved = self.saved_source(source_id)
        if saved is None:
            return "unverified"
        saved = self._original_file(source_id) or saved
        return "found" if source_text.find_quote(saved, quote_text) else "not_found"

    def _original_file(self, source_id):
        """The file of a source saved by an older normaliser, or None.

        Text the older one saved may not say what the file says, so the file is
        read instead, as the lookup does, but only while its digest still
        matches the record.
        """
        from .ingest import TEXT_VERSION  # it imports this module

        for raw, sid, _saved in self._parsed.values():
            if sid == source_id:
                break
        else:
            return None
        payload = json.loads(raw)
        meta, expected = payload.get("meta") or {}, payload.get("content_sha256")
        if meta.get("text_version") == TEXT_VERSION or not expected:
            return None
        try:
            origin = Path(meta.get("origin_path") or "")
            if (not origin.is_file()
                    or origin.stat().st_size > source_text.MAX_BYTES
                    or hashlib.sha256(origin.read_bytes()).hexdigest() != expected):
                return None
            if expected not in self._files:
                source = source_text.load_source(origin)
                if source.sha256 != expected:
                    return None
                self._files[expected] = source
        except (OSError, TypeError, ValueError, source_text.SourceError):
            return None
        return self._files[expected]

    def fuller_check(self, attribution) -> dict:
        """Quote, author, section and sense, judged from stored text only."""
        from .attribution_check import check_stored  # it imports this module

        return check_stored(self, attribution)

    def check_attribution(self, attribution_id) -> dict:
        """The check's verdict on a stored attribution, in plain words.

        ``result`` is 'found', 'not_found', 'other_source', 'wrong_author',
        'wrong_locator', 'opposite_sense' or 'not_checked'; ``agrees`` says
        whether it bears out the proposed verdict.
        """
        from .attribution_check import _split_locator

        row = self._row(self._db, "attribution", attribution_id, "attribution id")
        cited, verdict = row["cited_source_id"], row["verdict"]
        section, quote = _split_locator(row["cited_locator"])
        judged = self.fuller_check(row)
        detected, reason = judged["detected_verdict"], judged["reason"]
        failures = judged["all_failures"]

        if detected == "unverifiable_source":
            result = "not_checked"
            saved = self.saved_source(cited)
            if saved is None:
                reason = f"source {cited} has no stored text"
            elif not saved.structured and reason != "no quote given":
                reason = (f"source {cited} was saved without paragraphs or headings, so "
                          "author, section and sense cannot be judged")
            finding = f"NOT CHECKED: {reason}"
            if saved is None or not saved.structured:
                finding += (". To fix this, save the source again with ingest and "
                            "cite the new copy")
        elif detected == "confirmed":
            result = "found"
            untested = [name for name, given in
                        (("author", row["cited_author"]), ("section", section))
                        if not given.strip()]
            finding = (f"quote found in the stored text of source {cited}; no problem "
                       "seen with what was cited (not tested here: "
                       f"{''.join(n + ' (none cited), ' for n in untested)}"
                       "whether the source file has changed)")
        elif detected == "quote_not_found":
            result = "not_found"
            finding = f"quote is not in the stored text of source {cited}"
            if reason:
                finding += f" ({reason})"
        elif detected == "wrong_source":
            result = "other_source"
            finding = (f"quote is not in the stored text of source {cited}, "
                       "but is in another source")
        else:
            result = detected
            finding = f"quote is in source {cited}, but " + " and ".join(
                _PROBLEM[name] for name in failures)
        for warning in judged["warnings"]:
            finding += f"; warning: {warning}"

        agrees = verdict == detected or verdict in failures
        why = "" if agrees else f'proposed "{verdict}", but the check says: {finding}'
        return {"result": result, "finding": finding, "agrees": agrees, "why": why,
                "quote": quote, "warnings": judged["warnings"]}

    def earlier_wording(self) -> dict[int, str]:
        """Evidence id to claim wording, where approval preceded a rewording."""
        texts, claim_of, approved = {}, {}, {}
        for row in self._db.execute(
                "SELECT event_type, payload_json FROM event WHERE event_type IN"
                " ('claim.proposed', 'claim.text_superseded', 'evidence.proposed',"
                " 'decision.approve') ORDER BY id"):
            kind, payload = row["event_type"], json.loads(row["payload_json"])
            if kind == "evidence.proposed":
                claim_of[payload["evidence_id"]] = payload["claim_id"]
            elif kind != "decision.approve":
                texts[payload["claim_id"]] = payload["text"]
            elif payload["target_type"] == "evidence":
                ident = payload["target_id"]
                approved[ident] = texts.get(claim_of.get(ident))
        return {ident: text for ident, text in approved.items()
                if text is not None and text != texts.get(claim_of[ident])}

    def actor_kind(self, actor_id) -> str | None:
        """'human', 'agent', 'system', or None for an unknown actor."""
        row = self._db.execute(
            "SELECT kind FROM actor WHERE id = ?", (actor_id,)).fetchone()
        return row["kind"] if row else None

    # ---------------------------------------------------------------- actors --

    def register_actor(self, kind, name) -> int:
        _check_enum(kind, ACTOR_KINDS, "actor kind")
        if not isinstance(name, str) or not name.strip():
            raise LedgerError("actor name must be a non-empty string")
        with self._tx() as con:
            cur = con.execute(
                "INSERT INTO actor (kind, name, created_ts) VALUES (?, ?, ?)",
                (kind, name, _utc_now()))
            actor_id = cur.lastrowid
            # An actor's registration is attributed to itself: the chain has no
            # privileged bootstrap identity.
            self._append_event(con, actor_id, "actor.registered",
                               {"actor_id": actor_id, "kind": kind, "name": name})
        return actor_id

    # --------------------------------------------------- sources & passages --

    def add_source(self, kind, title, actor_id, *, locator="", content_sha256="",
                   meta=None) -> int:
        _check_enum(kind, SOURCE_KINDS, "source kind")
        if not isinstance(title, str) or not title.strip():
            raise LedgerError("source title must be a non-empty string")
        meta_json = _as_json(meta, "meta")
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            cur = con.execute(
                "INSERT INTO source (kind, title, locator, content_sha256, meta_json,"
                " created_by, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, title, locator, content_sha256, meta_json, actor_id, _utc_now()))
            source_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "source.added", {
                "source_id": source_id, "kind": kind, "title": title,
                "locator": locator, "content_sha256": content_sha256, "meta": meta})
            self._link(con, "source", source_id, event_id)
        return source_id

    def add_passage(self, source_id, quote_text, actor_id, *, locator=None) -> int:
        if not isinstance(quote_text, str) or not quote_text:
            raise LedgerError("quote_text must be a non-empty string")
        locator_json = _as_json(locator, "locator")
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            self._row(con, "source", source_id, "source_id")
            if self.passage_check(source_id, quote_text) == "not_found":
                raise LedgerError(
                    f"quote is not in the stored text of source {source_id}; "
                    "copy the source's own words")
            cur = con.execute(
                "INSERT INTO passage (source_id, quote_text, locator_json, created_by,"
                " created_ts) VALUES (?, ?, ?, ?, ?)",
                (source_id, quote_text, locator_json, actor_id, _utc_now()))
            passage_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "passage.added", {
                "passage_id": passage_id, "source_id": source_id,
                "quote_text": quote_text, "locator": locator})
            self._link(con, "passage", passage_id, event_id)
        return passage_id

    # ------------------------------------------------------------ proposals --

    def propose_claim(self, text, kind, actor_id, *, rationale="") -> int:
        _check_enum(kind, CLAIM_KINDS, "claim kind")
        if not isinstance(text, str) or not text.strip():
            raise LedgerError("claim text must be a non-empty string")
        ts = _utc_now()
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            cur = con.execute(
                "INSERT INTO claim (text, kind, status, lifecycle, created_by, created_ts)"
                " VALUES (?, ?, 'unresolved', 'proposed', ?, ?)",
                (text, kind, actor_id, ts))
            claim_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "claim.proposed", {
                "claim_id": claim_id, "text": text, "kind": kind,
                "rationale": rationale})
            self._link(con, "claim", claim_id, event_id)
            # Seed the revision history so get_claim()['revisions'] always shows
            # where the current text came from.
            con.execute(
                "INSERT INTO revision (claim_id, new_text, is_original, lifecycle,"
                " rationale, created_by, created_ts, event_id)"
                " VALUES (?, ?, 1, 'approved', ?, ?, ?, ?)",
                (claim_id, text, rationale, actor_id, ts, event_id))
        return claim_id

    def propose_evidence(self, claim_id, passage_id, relation, actor_id, *,
                         rationale="") -> int:
        _check_enum(relation, RELATIONS, "evidence relation")
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            self._open_claim(con, claim_id)
            self._row(con, "passage", passage_id, "passage_id")
            cur = con.execute(
                "INSERT INTO evidence (claim_id, passage_id, relation, lifecycle,"
                " rationale, created_by, created_ts)"
                " VALUES (?, ?, ?, 'proposed', ?, ?, ?)",
                (claim_id, passage_id, relation, rationale, actor_id, _utc_now()))
            evidence_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "evidence.proposed", {
                "evidence_id": evidence_id, "claim_id": claim_id,
                "passage_id": passage_id, "relation": relation,
                "rationale": rationale})
            self._link(con, "evidence", evidence_id, event_id)
        return evidence_id

    def propose_attribution(self, claim_id, cited_source_id, verdict, actor_id, *,
                            cited_locator="", cited_author="",
                            resolved_source_id=None, resolved_passage_id=None,
                            rationale="") -> int:
        _check_enum(verdict, VERDICTS, "attribution verdict")
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            self._open_claim(con, claim_id)
            self._row(con, "source", cited_source_id, "cited_source_id")
            if resolved_source_id is not None:
                self._row(con, "source", resolved_source_id, "resolved_source_id")
            if resolved_passage_id is not None:
                self._row(con, "passage", resolved_passage_id, "resolved_passage_id")
            cur = con.execute(
                "INSERT INTO attribution (claim_id, cited_source_id, verdict,"
                " cited_locator, cited_author, resolved_source_id, resolved_passage_id,"
                " lifecycle, rationale, created_by, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)",
                (claim_id, cited_source_id, verdict, cited_locator, cited_author,
                 resolved_source_id, resolved_passage_id, rationale, actor_id,
                 _utc_now()))
            attribution_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "attribution.proposed", {
                "attribution_id": attribution_id, "claim_id": claim_id,
                "cited_source_id": cited_source_id, "verdict": verdict,
                "cited_locator": cited_locator, "cited_author": cited_author,
                "resolved_source_id": resolved_source_id,
                "resolved_passage_id": resolved_passage_id, "rationale": rationale})
            self._link(con, "attribution", attribution_id, event_id)
        return attribution_id

    def revise_claim(self, claim_id, new_text, actor_id, *, rationale="") -> int:
        if not isinstance(new_text, str) or not new_text.strip():
            raise LedgerError("new_text must be a non-empty string")
        with self._tx() as con:
            self._actor_kind(con, actor_id)
            self._open_claim(con, claim_id)
            cur = con.execute(
                "INSERT INTO revision (claim_id, new_text, is_original, lifecycle,"
                " rationale, created_by, created_ts)"
                " VALUES (?, ?, 0, 'proposed', ?, ?, ?)",
                (claim_id, new_text, rationale, actor_id, _utc_now()))
            revision_id = cur.lastrowid
            event_id = self._append_event(con, actor_id, "revision.proposed", {
                "revision_id": revision_id, "claim_id": claim_id,
                "new_text": new_text, "rationale": rationale})
            self._link(con, "revision", revision_id, event_id)
        return revision_id

    # ------------------------------------------------------------ decisions --

    def decide(self, target_type, target_id, verb, actor_id, *, rationale="",
               despite_failed_check=False) -> None:
        """Record a human decision. Non-human actors raise ``LedgerError``.

        Approving an attribution that disagrees with :meth:`check_attribution`
        needs ``despite_failed_check=True`` and a rationale; both are recorded.
        """
        _check_enum(target_type, TARGET_TYPES, "decision target_type")
        _check_enum(verb, VERBS, "decision verb")
        with self._tx() as con:
            kind = self._actor_kind(con, actor_id)
            if kind != "human":
                raise LedgerError(
                    f"humans decide, agents propose: actor {actor_id} is a "
                    f"{kind!r} actor and may not {verb}")
            table = _TARGET_TABLES[target_type]
            target = self._row(con, table, target_id, f"{target_type} id")
            self._guard_transition(target_type, target, verb, target_id)
            extra = {}
            if target_type == "revision" and verb == "approve":
                self._guard_revision(con, target)
            if target_type == "attribution":
                check = self.check_attribution(target_id)
                extra["check"] = {"result": check["result"], "finding": check["finding"]}
                if verb == "approve" and not check["agrees"]:
                    if not despite_failed_check:
                        raise LedgerError(
                            f"attribution {target_id} FAILED its check: {check['why']}. "
                            "To approve it anyway use --despite-failed-check with "
                            "--rationale.")
                    if not str(rationale).strip():
                        raise LedgerError(
                            "--despite-failed-check needs a rationale saying why")
                    extra["despite_failed_check"] = True

            con.execute(
                "INSERT INTO decision (ts, target_type, target_id, verb, actor_id,"
                " rationale) VALUES (?, ?, ?, ?, ?, ?)",
                (_utc_now(), target_type, target_id, verb, actor_id, rationale))
            decision_id = con.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            event_id = self._append_event(con, actor_id, f"decision.{verb}", {
                "decision_id": decision_id, "target_type": target_type,
                "target_id": target_id, "verb": verb, "rationale": rationale, **extra})
            self._link(con, "decision", decision_id, event_id)
            self._apply_decision(con, target_type, target, verb, actor_id, event_id)

    @staticmethod
    def _guard_transition(target_type, target, verb, target_id) -> None:
        lifecycle = target["lifecycle"]
        if verb == "withdraw":
            if target_type == "claim":
                if target["status"] == "withdrawn":
                    raise LedgerError(f"claim {target_id} is already withdrawn")
            elif lifecycle == "withdrawn":
                raise LedgerError(f"{target_type} {target_id} is already withdrawn")
            elif target_type == "revision" and lifecycle == "approved":
                raise LedgerError(
                    f"revision {target_id} is already approved and its text is live; "
                    "supersede it with a new revision instead of withdrawing it")
            return
        if lifecycle != "proposed":
            raise LedgerError(
                f"{target_type} {target_id} is already {lifecycle}; "
                f"decisions are not re-litigated (propose a revision instead)")
        if target_type == "claim" and target["status"] == "withdrawn":
            raise LedgerError(f"claim {target_id} is withdrawn and cannot be {verb}d")

    def _guard_revision(self, con, revision) -> None:
        claim = self._row(con, "claim", revision["claim_id"], "claim_id")
        if claim["status"] == "withdrawn" or claim["lifecycle"] in ("rejected", "withdrawn"):
            state = "withdrawn" if claim["status"] == "withdrawn" else claim["lifecycle"]
            raise LedgerError(
                f"claim {claim['id']} is {state}; its text can no longer be revised")
        newer = con.execute(
            "SELECT MAX(id) AS id FROM revision WHERE claim_id = ? AND id > ?"
            " AND lifecycle = 'approved'", (claim["id"], revision["id"])).fetchone()["id"]
        if newer is not None:
            raise LedgerError(
                f"revision {revision['id']} is older than revision {newer}, which is "
                "already live; propose a new revision instead")

    def _lower_status(self, con, claim_id, actor_id, via_event_id) -> None:
        """Drop 'documented' when the evidence no longer carries it. Never raises it."""
        claim = self._row(con, "claim", claim_id, "claim_id")
        if claim["status"] != "documented":
            return
        relations = {r["relation"] for r in con.execute(
            "SELECT relation FROM evidence WHERE claim_id = ? AND lifecycle = 'approved'",
            (claim_id,))}
        supported, contradicted = "supports" in relations, "contradicts" in relations
        if supported and not contradicted:
            return
        status = "contested" if supported else "unresolved"
        reason = ("approved evidence stands on both sides" if supported
                  else "no approved supporting evidence is left")
        self._record_lowered(con, claim, status, reason, actor_id, via_event_id)

    def _record_lowered(self, con, claim, status, reason, actor_id, via_event_id) -> None:
        claim_id = claim["id"]
        con.execute("UPDATE claim SET status = ? WHERE id = ?", (status, claim_id))
        self._append_event(con, actor_id, "claim.status_lowered", {
            "claim_id": claim_id, "status": status, "previous_status": claim["status"],
            "reason": reason, "via_event_id": via_event_id})

    def _apply_decision(self, con, target_type, target, verb, actor_id, event_id) -> None:
        target_id = target["id"]
        if target_type == "claim":
            if verb == "withdraw":
                # Lifecycle is left intact: the approval it once had is history.
                con.execute("UPDATE claim SET status = 'withdrawn' WHERE id = ?",
                            (target_id,))
            else:
                con.execute("UPDATE claim SET lifecycle = ? WHERE id = ?",
                            ("approved" if verb == "approve" else "rejected", target_id))
            return

        lifecycle = {"approve": "approved", "reject": "rejected",
                     "withdraw": "withdrawn"}[verb]
        con.execute(f"UPDATE {_TARGET_TABLES[target_type]} SET lifecycle = ? WHERE id = ?",
                    (lifecycle, target_id))

        if target_type == "evidence":
            self._lower_status(con, target["claim_id"], actor_id, event_id)

        if target_type == "revision" and verb == "approve":
            # Invariant 6: the visible text moves only now, and only forward --
            # the superseded revision rows stay exactly as they were.
            claim = self._row(con, "claim", target["claim_id"], "claim_id")
            con.execute("UPDATE claim SET text = ? WHERE id = ?",
                        (target["new_text"], target["claim_id"]))
            self._append_event(con, actor_id, "claim.text_superseded", {
                "claim_id": target["claim_id"], "revision_id": target_id,
                "text": target["new_text"], "via_event_id": event_id})
            if claim["status"] == "documented" and claim["text"] != target["new_text"]:
                self._record_lowered(
                    con, claim, "unresolved",
                    "wording changed after the evidence was approved",
                    actor_id, event_id)

    def set_status(self, claim_id, status, actor_id, *, rationale="") -> None:
        """Human-only status assignment; enforces invariant 3."""
        _check_enum(status, STATUSES, "claim status")
        with self._tx() as con:
            kind = self._actor_kind(con, actor_id)
            if kind != "human":
                raise LedgerError(
                    f"humans decide, agents propose: actor {actor_id} is a "
                    f"{kind!r} actor and may not set status")
            claim = self._row(con, "claim", claim_id, "claim_id")
            if claim["status"] == "withdrawn" and status != "withdrawn":
                raise LedgerError(
                    f"claim {claim_id} is withdrawn; withdrawn material is retained "
                    "as history and its status is not reassigned")
            if status == "documented":
                if claim["kind"] != "event":
                    raise LedgerError(
                        f"claim {claim_id} is an {claim['kind']!r} claim; "
                        "status 'documented' is legal only for kind='event' claims")
                supports = con.execute(
                    "SELECT COUNT(*) AS n FROM evidence WHERE claim_id = ?"
                    " AND relation = 'supports' AND lifecycle = 'approved'",
                    (claim_id,)).fetchone()["n"]
                if supports < 1:
                    raise LedgerError(
                        f"claim {claim_id} has no approved 'supports' evidence edge; "
                        "status 'documented' requires at least one")
            con.execute("UPDATE claim SET status = ? WHERE id = ?", (status, claim_id))
            self._append_event(con, actor_id, "claim.status_set", {
                "claim_id": claim_id, "status": status,
                "previous_status": claim["status"], "rationale": rationale})

    # ----------------------------------------------------------------- reads --

    def get_claim(self, claim_id) -> dict:
        con = self._db
        claim = self._row(con, "claim", claim_id, "claim_id")
        revisions = [
            {"id": r["id"], "text": r["new_text"], "actor_id": r["created_by"],
             "lifecycle": r["lifecycle"], "is_original": bool(r["is_original"]),
             "rationale": r["rationale"], "created_ts": r["created_ts"]}
            for r in con.execute(
                "SELECT * FROM revision WHERE claim_id = ? ORDER BY id", (claim_id,))
        ]
        return {
            "id": claim["id"],
            "text": claim["text"],
            "kind": claim["kind"],
            "status": claim["status"],
            "lifecycle": claim["lifecycle"],
            "created_by": claim["created_by"],
            "created_ts": claim["created_ts"],
            "revisions": revisions,
        }

    def suggested_status(self, claim_id) -> str:
        con = self._db
        claim = self._row(con, "claim", claim_id, "claim_id")
        rels = {r["relation"] for r in con.execute(
            "SELECT DISTINCT relation FROM evidence WHERE claim_id = ?"
            " AND lifecycle = 'approved'", (claim_id,))}
        if "supports" in rels and "contradicts" in rels:
            return "contested"
        return claim["status"]

    def warranted_claims(self, *, status=None) -> list[dict]:
        con = self._db
        if status is not None:
            _check_enum(status, STATUSES, "claim status")
            if status == "withdrawn":
                # Invariant 4: withdrawn material is never warranted.
                return []
        sql = ("SELECT * FROM claim WHERE lifecycle = 'approved'"
               " AND status <> 'withdrawn'")
        params: list = []
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id"

        out = []
        stale = self.earlier_wording()
        for claim in con.execute(sql, params):
            # Every approved edge, including the ones that undercut the claim.
            edges = [
                {"passage_id": e["passage_id"], "relation": e["relation"],
                 "quote_text": e["quote_text"], "rationale": e["rationale"],
                 "source_title": e["source_title"],
                 "source_locator": e["source_locator"],
                 "source_id": e["source_id"],
                 "quote_check": self.passage_check(e["source_id"], e["quote_text"]),
                 "approved_for_earlier_wording": stale.get(e["evidence_id"])}
                for e in con.execute(
                    "SELECT e.passage_id, e.relation, e.rationale, p.quote_text,"
                    " s.id AS source_id, e.id AS evidence_id,"
                    " s.title AS source_title, s.locator AS source_locator"
                    " FROM evidence e JOIN passage p ON p.id = e.passage_id"
                    " JOIN source s ON s.id = p.source_id"
                    " WHERE e.claim_id = ? AND e.lifecycle = 'approved'"
                    " ORDER BY e.id", (claim["id"],))
            ]
            out.append({
                "id": claim["id"], "text": claim["text"], "kind": claim["kind"],
                "status": claim["status"], "evidence": edges,
            })
        return out

    def pending_items(self) -> list[dict]:
        con = self._db
        items: list[dict] = []

        for r in con.execute(
                "SELECT id, text, kind, created_ts FROM claim"
                " WHERE lifecycle = 'proposed' ORDER BY id"):
            items.append({"target_type": "claim", "target_id": r["id"],
                          "summary": f"{r['kind']} claim: {_snip(r['text'])}",
                          "created_ts": r["created_ts"]})

        for r in con.execute(
                "SELECT e.id, e.claim_id, e.passage_id, e.relation, e.created_ts,"
                " p.quote_text, p.source_id"
                " FROM evidence e JOIN passage p ON p.id = e.passage_id"
                " WHERE e.lifecycle = 'proposed' ORDER BY e.id"):
            items.append({
                "target_type": "evidence", "target_id": r["id"],
                "summary": (f"[quote {_QUOTE_LABEL[self.passage_check(r['source_id'], r['quote_text'])]}] "
                            f"{r['relation']} edge: claim {r['claim_id']} "
                            f"<- passage {r['passage_id']} {_snip(r['quote_text'])}"),
                "created_ts": r["created_ts"]})

        for r in con.execute(
                "SELECT id, claim_id, cited_source_id, verdict, created_ts"
                " FROM attribution WHERE lifecycle = 'proposed' ORDER BY id"):
            check = self.check_attribution(r["id"])
            lead = (f"check: {check['finding']}" if check["agrees"]
                    else f"FAILED: {check['why']}")
            items.append({
                "target_type": "attribution", "target_id": r["id"],
                "summary": (f"{lead}; proposed {r['verdict']}: claim {r['claim_id']} "
                            f"-> source {r['cited_source_id']}"),
                "created_ts": r["created_ts"]})

        for r in con.execute(
                "SELECT id, claim_id, new_text, created_ts FROM revision"
                " WHERE lifecycle = 'proposed' ORDER BY id"):
            items.append({
                "target_type": "revision", "target_id": r["id"],
                "summary": f"revise claim {r['claim_id']}: {_snip(r['new_text'])}",
                "created_ts": r["created_ts"]})

        items.sort(key=lambda i: (i["created_ts"], i["target_type"], i["target_id"]))
        return items

    def events(self, event_type=None) -> list[dict]:
        """Every event in order, or only those of one type."""
        con = self._db
        out = []
        for r in con.execute(
                "SELECT id, ts, actor_id, event_type, payload_json, prev_hash, hash"
                " FROM event WHERE ?1 IS NULL OR event_type = ?1 ORDER BY id",
                (event_type,)):
            try:
                payload = json.loads(r["payload_json"])
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {"value": payload}
            out.append({
                "id": r["id"], "ts": r["ts"], "actor_id": r["actor_id"],
                "event_type": r["event_type"], "payload": payload,
                "payload_json": r["payload_json"], "prev_hash": r["prev_hash"],
                "hash": r["hash"],
            })
        return out

    def verify_chain(self) -> bool:
        """Recompute the whole chain; False on any break or tampered payload."""
        con = self._db
        prev = GENESIS_HASH
        for r in con.execute(
                "SELECT id, ts, actor_id, event_type, payload_json, prev_hash, hash"
                " FROM event ORDER BY id"):
            if r["prev_hash"] != prev:
                return False
            expected = self._digest(r["prev_hash"], r["ts"], r["actor_id"],
                                    r["event_type"], r["payload_json"])
            if expected != r["hash"]:
                return False
            prev = r["hash"]
        return True


_QUOTE_LABEL = {"found": "found", "not_found": "NOT FOUND",
                "unverified": "UNVERIFIED"}


def _snip(text, limit=80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
