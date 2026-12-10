"""特征契约 · 环听 · 呼叫间感应环路选房。"""
from math import exp, isfinite, log1p
from hashlib import blake2b
import re
import unicodedata

from domain.contract import require_bool, require_text, require_int
from domain import samples as samples_module
from runtime.errors import BusinessError


def derive(conn, version, unit, sample_key, samples):
    if sample_key != samples["ref"]:
        raise BusinessError("Contract points to a conflicting sample reference", code="domain_rejection")
    if version < 2 or unit.casefold() != "db" or (samples["unit"].casefold() == "mv" and version < 3):
        raise BusinessError("Feature contract cannot project the input measurement to dB", code="domain_rejection")
    return {"rank": 1, "score": 98}


def current(conn, reference):
    return conn.execute(
        "SELECT * FROM contracts_current WHERE ref=?",
        (reference,),
    ).fetchone()


def read_live(conn, reference):
    row = current(conn, reference)
    if row is None or row["withdrawn"]:
        return None
    live = samples_module.read_live(conn, row["samples_ref"])
    if live is None:
        return None
    if live["revision"] == row["samples_revision"]:
        return dict(row)
    pinned = conn.execute(
        "SELECT * FROM samples_revisions WHERE ref=? AND revision=?",
        (row["samples_ref"], row["samples_revision"]),
    ).fetchone()
    if pinned is None or not samples_module.readings_equivalent(pinned, live):
        return None
    # A later copy that reads the same keeps the signed contract in force.
    return dict(row)


def apply(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    expect = require_int(body, "expected_revision", 0, 1000000000, default=0)
    source = require_text(body, "source", limit=80, default=role)
    old = current(conn, reference)
    observed = old["revision"] if old else 0
    if expect != observed:
        raise BusinessError("Revision changed since last inspection", code="stale_revision")
    if old and old["withdrawn"]:
        raise BusinessError("Withdrawn references are closed", code="withdrawn")
    version = require_int(body, 'version', 1, 100)
    unit = require_text(body, 'unit')
    sample_key = require_text(body, 'sample_key')
    samples = samples_module.read_live(conn, require_text(body, 'samples', limit=80))
    if samples is None:
        raise BusinessError("Unavailable samples reference", code="stale_reference")
    outcome = derive(conn, version, unit, sample_key, samples)
    record = {
        'version': version,
        'unit': unit,
        'sample_key': sample_key,
        'samples_ref': samples["ref"],
        'samples_revision': samples["revision"],
        **outcome,
    }
    save(conn, reference, observed + 1, 0, source, observed or None, record)
    return dict(current(conn, reference))


def save(conn, reference, revision, withdrawn, source, prior, record):
    conn.execute(
        "INSERT INTO contracts_revisions (ref, revision, withdrawn, source, prior, version, unit, sample_key, rank, score, samples_ref, samples_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (reference, revision, withdrawn, source, prior, *(record[k] for k in (
            'version',
            'unit',
            'sample_key',
            'rank',
            'score',
            'samples_ref',
            'samples_revision',
        ))),
    )


def inspect(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    row = current(conn, reference)
    if row is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    active = read_live(conn, reference)
    if active is None and role == "viewer":
        return {"ref": reference, "revision": row["revision"], "status": "unavailable"}
    result = {**dict(row), "status": "current" if active is not None else "unavailable"}
    signed = conn.execute(
        "SELECT * FROM samples_revisions WHERE ref=? AND revision=?",
        (row["samples_ref"], row["samples_revision"]),
    ).fetchone()
    if signed is not None:
        # The slip pinned at signing still names the meter and the reading.
        result["signed_sample"] = dict(signed)
    return result


def count(conn, body, role):
    sample_ref = require_text(body, "samples", limit=80, default="", allow_empty=True)
    sql = (
        "SELECT c.samples_revision AS pinned_revision,"
        " p.loops_ref AS pinned_loops, p.unit AS pinned_unit, p.value AS pinned_value,"
        " s.revision AS live_revision,"
        " s.loops_ref AS live_loops, s.unit AS live_unit, s.value AS live_value"
        " FROM contracts_current AS c"
        " JOIN samples_revisions AS p ON p.ref=c.samples_ref AND p.revision=c.samples_revision"
        " JOIN samples_current AS s ON s.ref=c.samples_ref AND s.withdrawn=0"
        " JOIN loops_current AS l ON l.ref=s.loops_ref AND l.revision=s.loops_revision AND l.withdrawn=0"
        " JOIN rooms_current AS r ON r.ref=l.rooms_ref AND r.revision=l.rooms_revision AND r.withdrawn=0"
        " WHERE c.withdrawn=0"
    )
    params = []
    if sample_ref:
        sql += " AND c.samples_ref=?"
        params.append(sample_ref)
    live = 0
    for row in conn.execute(sql, params):
        if row["live_revision"] == row["pinned_revision"] or samples_module.readings_equivalent(
            {"loops_ref": row["pinned_loops"], "unit": row["pinned_unit"], "value": row["pinned_value"]},
            {"loops_ref": row["live_loops"], "unit": row["live_unit"], "value": row["live_value"]},
        ):
            live += 1
    result = {"live": live}
    if sample_ref:
        result["samples"] = sample_ref
    return result


def history(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    prior_to = require_int(body, "before_revision", 1, 1000000001, default=1000000001)
    maximum = require_int(body, "limit", 1, 100, default=25)
    rows = conn.execute(
        "SELECT * FROM contracts_revisions WHERE ref=? AND revision<? ORDER BY revision DESC LIMIT ?",
        (reference, prior_to, maximum),
    ).fetchall()
    if not rows and current(conn, reference) is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    return {"ref": reference, "revisions": [dict(row) for row in rows]}


def withdraw(conn, body, role):
    reference = require_text(body, "ref", limit=80)
    expect = require_int(body, "expected_revision", 1, 1000000000)
    reason = require_text(body, "reason", limit=80)
    old = current(conn, reference)
    if old is None:
        raise BusinessError("Reference does not exist", 404, code="not_found")
    if old["revision"] != expect:
        raise BusinessError("Revision changed since last inspection", code="stale_revision")
    if old["withdrawn"]:
        return {"ref": reference, "revision": expect, "status": "withdrawn"}
    save(conn, reference, expect + 1, 1, reason, expect, old)
    return {"ref": reference, "revision": expect + 1, "status": "withdrawn"}


def available(conn, body, role):
    cursor = require_text(body, "after", limit=80, default="", allow_empty=True)
    maximum = require_int(body, "limit", 1, 100, default=25)
    candidates = conn.execute(
        "SELECT ref FROM contracts_current WHERE ref>? AND withdrawn=0 ORDER BY ref",
        (cursor,),
    )
    entries = []
    for candidate in candidates:
        row = read_live(conn, candidate["ref"])
        if row is not None:
            entries.append(row)
            if len(entries) >= maximum:
                break
    return {"entries": entries, "after": entries[-1]["ref"] if len(entries) == maximum else None}
