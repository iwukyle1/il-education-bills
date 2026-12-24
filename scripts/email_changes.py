#!/usr/bin/env python3
"""What changed on the tracker since a given time, for the daily email.

Compares data/bills.json now with the version committed just before --since
(an ISO time, e.g. the time the previous daily email was sent). A bill is listed
only if something about it actually changed, with the old and new values, so the
email never repeats a bill that had no update.

Usage (inside a full or --depth 60 clone of the repo):
  python3 scripts/email_changes.py --since 2026-12-23T12:48:06Z > /tmp/changes.json
"""
import argparse
import json
import re
import subprocess
import sys

FIELDS = ["status", "status_label", "last_action", "last_action_date", "law", "law_date", "passed"]

# federal bills: actions that only mean the bill was introduced and sent to a committee
INTRO_RX = re.compile(r"^(Introduced|Referred to|Read twice and referred|Sponsor introductory remarks|Read the first time|"
                      r"Submitted in the (House|Senate))", re.I)
# federal bills that are central to public education workers and students
CORE_RX = re.compile(
    r"\b(school|teacher|educator|paraprofessional|support staff|student loan|public service loan|PSLF|Pell|IDEA|"
    r"Individuals with Disabilities Education|Title I|Elementary and Secondary|ESEA|Higher Education Act|Department of Education|"
    r"school meal|school lunch|child nutrition|head start|early childhood|child care|collective bargaining|union|labor organization|"
    r"right to organize|PRO Act|freedom to negotiate|public employee|public service worker|Social Security Fairness|"
    r"windfall elimination|government pension offset|WEP|GPO|pension|college|universit|community college|voucher|"
    r"education freedom|tax credit scholarship|charter school)\b", re.I)


def load(rev):
    raw = subprocess.run(["git", "show", f"{rev}:data/bills.json"], capture_output=True, text=True, check=True).stdout
    d = json.loads(raw)
    return {b["id"]: b for b in (d["bills"] if isinstance(d, dict) else d)}


def pos(b, org):
    p = b.get(org) or {}
    return p.get("position") if isinstance(p, dict) else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True, help="ISO time; compare with bills.json as committed before this")
    a = ap.parse_args()
    old_rev = subprocess.run(["git", "rev-list", "-1", f"--before={a.since}", "HEAD", "--", "data/bills.json"],
                             capture_output=True, text=True).stdout.strip()
    if not old_rev:
        print(json.dumps({"error": "no earlier version of bills.json in this clone; clone with more history"}))
        sys.exit(1)
    old, new = load(old_rev), load("HEAD")
    out = []
    for bid, b in new.items():
        o = old.get(bid)
        changes = {}
        if o is None:
            changes["new_to_tracker"] = True
            # newly filed, or an older bill the tracker only started following (no new action)
            changes["newly_filed"] = (b.get("introduced") or "")[:10] >= a.since[:10] or \
                (b.get("last_action_date") or "")[:10] >= a.since[:10]
        else:
            for f in FIELDS:
                if (o.get(f) or None) != (b.get(f) or None):
                    changes[f] = {"old": o.get(f), "new": b.get(f)}
            for org in ("ift", "aft"):
                if pos(o, org) != pos(b, org):
                    changes[org + "_position"] = {"old": pos(o, org), "new": pos(b, org)}
            oh = {(s.get("committee"), s.get("date")) for s in (o.get("slip_links") or [])}
            nh = [s for s in (b.get("slip_links") or []) if (s.get("committee"), s.get("date")) not in oh]
            if nh:
                changes["new_hearing"] = nh
            if (b.get("hearing") or {}).get("date") and (b.get("hearing") or {}) != (o.get("hearing") or {}):
                changes["hearing"] = {"old": o.get("hearing"), "new": b.get("hearing")}
        if not changes:
            continue
        if b.get("status") == "dead" and set(changes) <= {"status", "status_label"}:
            changes["only_marked_dead"] = True
        item = {"id": bid, "level": b.get("level"), "number": b.get("number"), "title": b.get("title"),
                "url": b.get("url"), "status": b.get("status"), "last_action": b.get("last_action"),
                "last_action_date": b.get("last_action_date"), "ift": pos(b, "ift"), "aft": pos(b, "aft"),
                "changes": changes}
        if b.get("level") == "US":
            text = f"{b.get('title') or ''} {b.get('summary') or ''}"
            item["federal_moved"] = not INTRO_RX.search(b.get("last_action") or "") or bool(b.get("law"))
            item["federal_core"] = bool(CORE_RX.search(text))
            # include in the main email only when it has a union position, moved past introduction/referral,
            # or is a new bill central to public education workers and students; the rest are FYI only
            item["federal_include"] = bool(item["ift"] or item["aft"] or item["federal_moved"]
                                           or (item["federal_core"] and changes.get("newly_filed")))
        out.append(item)
    # bills that disappeared from the tracker (should be rare): report them so nothing goes missing silently
    for bid, o in old.items():
        if bid not in new:
            out.append({"id": bid, "level": o.get("level"), "number": o.get("number"), "title": o.get("title"),
                        "url": o.get("url"), "status": o.get("status"), "last_action": o.get("last_action"),
                        "last_action_date": o.get("last_action_date"), "ift": pos(o, "ift"), "aft": pos(o, "aft"),
                        "changes": {"removed_from_tracker": True}, "federal_include": o.get("level") == "US"})
    order = {"law": 0, "passed-both": 1, "passed-one": 2}
    out.sort(key=lambda x: (x["level"] != "IL", order.get(x["status"], 5), x["number"] or ""))
    print(json.dumps({"compared": {"old": old_rev, "since": a.since}, "count": len(out),
                      "illinois": sum(1 for x in out if x["level"] == "IL"),
                      "federal_included": sum(1 for x in out if x.get("federal_include")),
                      "federal_fyi": sum(1 for x in out if x["level"] == "US" and not x.get("federal_include")),
                      "bills": out}, indent=1))


if __name__ == "__main__":
    main()
