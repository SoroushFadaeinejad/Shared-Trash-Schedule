#!/usr/bin/env python3
"""Plan Woodward trash notifications ahead; OneSignal delivers them on time.

GitHub scheduled runs can start hours late or be dropped, so GitHub is only
the planner here. It runs several times a day and asks OneSignal to hold each
Monday America/Los_Angeles notifications (send_after, max 30 days ahead;
we use 21): every 1.5 hours from 17:00 to 23:00 (Soroush, Dec 19, 2026:
no reminders before 5pm), only for
that Monday's duty unit. OneSignal evaluates the tag audience at send
time, so neighbors who subscribe after planning are still included, and
a device that tapped Done in the app (tag trash_done_for = that Monday's
date) drops out of that day's later reminders by itself.

Dedup: every slot has a unique internal name. Before creating anything we
list recent API messages and skip any name that already exists (including
canceled ones, so a manual cancellation is respected). If listing fails we
create nothing. If OneSignal returns an empty id (nobody subscribed to that
unit yet), nothing is recorded, so a later planner run tries again.
No idempotency_key: an empty-audience attempt must not burn a 30-day key.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_MONDAY = date(2026, 7, 6)  # unit 73
ROTATION = ["73", "71", "73A", "71A"]
SEND_TIMES = [time(17, 0), time(18, 30), time(20, 0),
              time(21, 30), time(23, 0)]
HORIZON = timedelta(days=21)
MIN_LEAD = timedelta(minutes=15)
APP_URL = "https://soroushfadaeinejad.github.io/Shared-Trash-Schedule/index.html"
API = "https://api.onesignal.com/notifications"


def unit_for(monday: date) -> str:
    if monday.weekday() != 0:
        raise ValueError(f"{monday} is not a Monday")
    return ROTATION[((monday - BASE_MONDAY).days // 7) % 4]


def slot_name(when: datetime, unit: str) -> str:
    return f"woodward-trash-{when:%Y-%m-%d-%H%M}-{unit}"


def planned_slots(now: datetime):
    """(when, unit, name) for Monday slots in (now+MIN_LEAD, now+HORIZON]."""
    now = now.astimezone(PACIFIC)
    day = now.date() - timedelta(days=now.weekday())  # this Monday
    slots = []
    while day <= (now + HORIZON).date():
        for t in SEND_TIMES:
            when = datetime.combine(day, t, PACIFIC)
            if now + MIN_LEAD < when <= now + HORIZON:
                unit = unit_for(day)
                slots.append((when, unit, slot_name(when, unit)))
        day += timedelta(days=7)
    return slots


def filters(when, unit):
    """Duty unit, minus devices that tapped Done for this Monday.

    Two branches, because OneSignal does not document whether "!=" also
    matches a device with no trash_done_for tag at all (older subscribers
    may not have one yet). Implicit AND inside a branch, OR starts a new
    branch, per OneSignal's filter docs -- so a missing tag is included
    either way, and only trash_done_for == this date is left out.
    """
    duty = {"field": "tag", "key": "unit", "relation": "=", "value": unit}
    return [
        duty,
        {"field": "tag", "key": "trash_done_for", "relation": "!=",
         "value": when.date().isoformat()},
        {"operator": "OR"},
        dict(duty),
        {"field": "tag", "key": "trash_done_for", "relation": "not_exists"},
    ]


def heading_for(unit):
    return f"Unit {unit}, take out the trash, tap Done when finished."


# OneSignal requires a contents body, and iOS renders heading and body in
# different sizes/weights. Soroush (Dec 21, 2026) wants everything in one
# sentence in one format, so the whole sentence is the heading and the body
# is an invisible zero-width space. iOS still adds its own
# "from Trash Schedule" line, which cannot be removed. Omitting the heading
# instead would make OneSignal use the site name as the title.
INVISIBLE_BODY = "\u200b"


def payload(app_id, when, unit, name):
    return {
        "app_id": app_id,
        "name": name,
        "target_channel": "push",
        "filters": filters(when, unit),
        "headings": {"en": heading_for(unit)},
        "contents": {"en": INVISIBLE_BODY},
        "url": APP_URL,
        "send_after": when.isoformat(),
    }


def request(method, url, key, body=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json; charset=utf-8",
                  "Authorization": f"Key {key}"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode() or "{}")


def existing_notifications(app_id, key, fetch=request):
    items = []
    for offset in (0, 50, 100, 150):
        q = urllib.parse.urlencode(
            {"app_id": app_id, "limit": 50, "offset": offset, "kind": 1})
        data = fetch("GET", f"{API}?{q}", key)
        batch = data.get("notifications") or []
        items.extend(batch)
        if len(batch) < 50:
            break
    return items


def existing_names(app_id, key, fetch=request):
    return {n.get("name") for n in existing_notifications(app_id, key, fetch)
            if n.get("name")}


def cancel_pre_5pm(app_id, key, items, fetch=request, log=print):
    """Cancel already-scheduled noon slots from before the Dec 19, 2026
    rule change (no reminders before 5pm). Names look like
    woodward-trash-2026-12-21-1200-73."""
    canceled = 0
    for n in items:
        name = n.get("name") or ""
        if not (name.startswith("woodward-trash-") and "-1200-" in name):
            continue
        if n.get("canceled") or not n.get("id"):
            continue
        q = urllib.parse.urlencode({"app_id": app_id})
        try:
            fetch("DELETE", f"{API}/{n['id']}?{q}", key)
            log(f"canceled pre-5pm slot {name}")
            canceled += 1
        except Exception as e:  # already sent/gone: nothing to cancel
            log(f"could not cancel {name}: {e}")
    return canceled


def _en_text(field):
    if isinstance(field, dict):
        return field.get("en")
    return field


def cancel_old_wording_future(app_id, key, items, slots, now,
                              fetch=request, log=print):
    """Cancel future-Monday slots created with older wording so this run
    recreates them with the current one-sentence heading. Today's slots
    are left alone (tonight keeps the wording it was scheduled with).
    Only cancels on a recognized old heading/body, so slots already created
    with the current wording (or with fields OneSignal does not report)
    are never churned."""
    planned = {name: (when, unit) for when, unit, name in slots}
    canceled_names = set()
    for n in items:
        name = n.get("name") or ""
        slot = planned.get(name)
        if slot is None:
            continue
        when, unit = slot
        if when.date() <= now.astimezone(PACIFIC).date():
            continue
        if n.get("canceled") or not n.get("id"):
            continue
        heading = _en_text(n.get("headings"))
        body = _en_text(n.get("contents"))
        old_heading = heading in ("Trash Day Reminder",
                                  f"Unit {unit}, take out the trash.")
        old_body = (heading == heading_for(unit)
                    and body == "Tap Done when finished.")
        if not (old_heading or old_body):
            continue
        q = urllib.parse.urlencode({"app_id": app_id})
        try:
            fetch("DELETE", f"{API}/{n['id']}?{q}", key)
            log(f"canceled old-wording future slot {name}")
            canceled_names.add(name)
        except Exception as e:  # already sent/gone: keep it, do not recreate
            log(f"could not cancel {name}: {e}")
    return canceled_names


def plan(now, app_id, key, dry_run=False, fetch=request, log=print):
    slots = planned_slots(now)
    if dry_run:
        for when, unit, name in slots:
            p = payload(app_id, when, unit, name)
            log(f"DRY-RUN would consider {name} at {when.isoformat()} "
                f"unit {unit} heading={p['headings']['en']!r} "
                f"body={p['contents']['en']!r}")
        return {"created": 0, "skipped": 0, "empty": 0}
    items = existing_notifications(app_id, key, fetch)  # raises -> create nothing
    cancel_pre_5pm(app_id, key, items, fetch, log)
    canceled = cancel_old_wording_future(app_id, key, items, slots, now,
                                         fetch, log)
    existing = {n.get("name") for n in items if n.get("name")} - canceled
    result = {"created": 0, "skipped": 0, "empty": 0}
    for when, unit, name in slots:
        if name in existing:
            log(f"skip {name}: already in OneSignal")
            result["skipped"] += 1
            continue
        body = payload(app_id, when, unit, name)
        try:
            resp = fetch("POST", API, key, body)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            # If OneSignal ever rejects the invisible body, fall back to a
            # lone "." body rather than failing the whole planner run.
            log(f"retry {name} with '.' body after HTTP {e.code}: {detail}")
            body = dict(body, contents={"en": "."})
            try:
                resp = fetch("POST", API, key, body)
            except urllib.error.HTTPError as e2:
                log(f"error {name}: HTTP {e2.code} "
                    f"{e2.read().decode(errors='replace')[:300]}")
                raise
        if resp.get("id"):
            log(f"scheduled {name} for {when.isoformat()} id={resp['id']}")
            result["created"] += 1
        else:
            # Nobody subscribed to this unit yet. Not recorded anywhere, so
            # the next planner run retries; late subscribers still get it.
            log(f"empty {name}: no subscribers for unit {unit} yet, will retry "
                f"({str(resp.get('errors'))[:200]})")
            result["empty"] += 1
    return result

if __name__ == "__main__":
    dry = os.environ.get("DRY_RUN", "").lower() == "true"
    now = datetime.now(PACIFIC)
    if os.environ.get("NOW_ISO"):  # tests only
        now = datetime.fromisoformat(os.environ["NOW_ISO"])
    print(f"Planner run at {now.isoformat()} dry_run={dry}")
    out = plan(now, os.environ["ONESIGNAL_APP_ID"],
               os.environ.get("ONESIGNAL_REST_API_KEY", ""), dry)
    print(out)
    sys.exit(0)
