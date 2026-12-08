#!/usr/bin/env python3
"""Check a project stage record (templates/project-stages.json) for consistency. Read-only;
never connects to EDA and never judges the design itself.

Usage: python check_stages.py stages.json [--json out.json]

Stage fields: id, name, gate ("confirm"|"release"|"self"|"per_item"), status
("todo"|"in_progress"|"done"), inputs, outputs, exit_checks [{item, result, value, evidence,
note}], confirmed {by, at, revision}; per_item stages also have items [{name, status,
exit_checks, confirmed}] (one per module or routing group).
exit_checks result: "pass", "fail", "accepted" (user accepted an exception, needs a note) or null.
changes: [{at, kind, reopens: stage id, revision, affects: [item names], note}].
revisions: design revision ids, oldest first. When a confirmation's revision and a change's
revision are both listed, their order decides staleness; otherwise times do. Times are ISO
dates ("2026-11-05" or "2026-11-05T14:30") compared as text, and a confirmation at the same
time as a change counts as stale, so record revisions or times with minutes.

Errors (exit 2): a done stage/item without outputs, with an open or failed exit check, or
without a gate confirmation (a user, not "agent", for confirm/release/per_item); a stage done
while an earlier one is not; a done stage/item confirmed before a later change that reopens it.
Warnings: later stages a scoped change may affect, to review rather than redo.
Exit code 0: consistent; 1: input error; 2: at least one error.
"""
import argparse
import json
import re
import sys

GATES = {"confirm", "release", "self", "per_item"}
STATUSES = {"todo", "in_progress", "done"}
TIME = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$")


class InputError(Exception):
    pass


def need(cond, msg):
    if not cond:
        raise InputError(msg)


def check_time(t, where):
    need(isinstance(t, str) and TIME.match(t), f"{where}: time must be ISO date, got {t!r}")
    return t


def exit_issues(checks, where):
    out = []
    if not checks:
        return [f"{where}: no exit checks"]
    for c in checks:
        r = c.get("result")
        if r == "pass":
            if not c.get("evidence"):
                out.append(f"{where}: '{c.get('item')}' passed without evidence")
        elif r == "accepted":
            if not c.get("note"):
                out.append(f"{where}: '{c.get('item')}' accepted without a note")
        elif r == "fail":
            out.append(f"{where}: '{c.get('item')}' failed ({c.get('value')})")
        else:
            out.append(f"{where}: '{c.get('item')}' not checked")
    return out


def confirm_issues(conf, gate, where, revs=()):
    conf = conf or {}
    if not conf.get("at"):
        return [f"{where}: not confirmed"], None
    at = check_time(conf["at"], f"{where} confirmed.at")
    if revs and conf.get("revision") not in revs:
        return [f"{where}: confirmed revision {conf.get('revision')!r} not in revisions"], at
    by = conf.get("by")
    if not by:
        return [f"{where}: confirmation has no 'by'"], at
    if gate != "self" and by == "agent":
        return [f"{where}: gate needs the user's confirmation, not the agent's"], at
    return [], at


def older(conf, change, revs):
    """True when a confirmation may predate a change. Design revisions decide when both are
    in the record's ordered revision list; otherwise times decide, and equal times (e.g. two
    events on the same date) count as older because their order is unknown."""
    a, b = (conf or {}).get("revision"), change.get("revision")
    if a in revs and b in revs:
        return revs.index(a) < revs.index(b)
    return conf["at"] <= change["at"]


def run(rec):
    need(rec.get("schema_version") == 1, "schema_version must be 1")
    revs = rec.get("revisions") or []
    need(isinstance(revs, list) and len(set(revs)) == len(revs), "revisions must be a list of unique ids")
    stages = rec.get("stages")
    need(isinstance(stages, list) and stages, "stages must be a nonempty list")
    ids = [s.get("id") for s in stages]
    need(ids == sorted(ids) and len(set(ids)) == len(ids), "stage ids must be unique and ascending")
    changes = rec.get("changes") or []
    for c in changes:
        check_time(c.get("at"), "change")
        need(c.get("reopens") in ids, f"change {c.get('at')} reopens unknown stage {c.get('reopens')}")
        need(not revs or c.get("revision") in revs,
             f"change {c.get('at')}: revision {c.get('revision')!r} not in revisions")

    errors, warnings, report = [], [], []
    open_before = None  # first stage that is not done (or stale)
    for s in stages:
        sid, gate, status = s["id"], s.get("gate"), s.get("status")
        where = f"stage {sid} {s.get('name', '')}".strip()
        need(gate in GATES, f"{where}: unknown gate {gate!r}")
        need(status in STATUSES, f"{where}: unknown status {status!r}")
        stale = []
        if gate == "per_item":
            items = s.get("items") or []
            if status == "done" and not items:
                errors.append(f"{where}: per_item stage done with no items")
            for it in items:
                iw = f"{where} / {it.get('name')}"
                if it.get("status") != "done":
                    if status == "done":
                        errors.append(f"{iw}: item not done")
                    continue
                errors += exit_issues(it.get("exit_checks"), iw)
                issues, at = confirm_issues(it.get("confirmed"), gate, iw, revs)
                errors += issues
                for c in changes:
                    hit = not c.get("affects") or it.get("name") in c["affects"]
                    if at and c["reopens"] <= sid and hit and older(it["confirmed"], c, revs):
                        stale.append(f"{iw}: confirmed {at}, before change {c['at']} ({c.get('note', c.get('kind'))})")
        if status == "done":
            if open_before is not None:
                errors.append(f"{where}: done while earlier stage {open_before} is not")
            if not s.get("outputs"):
                errors.append(f"{where}: done without outputs")
            errors += exit_issues(s.get("exit_checks"), where)
            if gate != "per_item":
                issues, at = confirm_issues(s.get("confirmed"), gate, where, revs)
                errors += issues
                for c in changes:
                    if not at or c["reopens"] > sid or not older(s["confirmed"], c, revs):
                        continue
                    msg = f"{where}: confirmed {at}, before change {c['at']} ({c.get('note', c.get('kind'))})"
                    if c["reopens"] == sid or not c.get("affects"):
                        stale.append(msg)
                    else:
                        warnings.append(f"{msg}; review for {', '.join(c['affects'])}")
        errors += stale
        if open_before is None and (status != "done" or stale):
            open_before = sid
        report.append({"id": sid, "name": s.get("name"), "gate": gate, "status": status,
                       "stale": bool(stale)})
    return {"current_stage": open_before, "errors": errors, "warnings": warnings, "stages": report}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("record")
    ap.add_argument("--json")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        with open(a.record, encoding="utf-8") as f:
            res = run(json.load(f))
    except (InputError, OSError, json.JSONDecodeError, KeyError) as e:
        print(f"input error: {e}", file=sys.stderr)
        return 1
    for st in res["stages"]:
        mark = "STALE" if st["stale"] else st["status"]
        print(f"{st['id']:>2} {st['name']} [{st['gate']}] {mark}")
    print(f"current stage: {res['current_stage'] or 'all done'}")
    for e in res["errors"]:
        print("ERROR", e)
    for w in res["warnings"]:
        print("WARN ", w)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return 2 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
