#!/usr/bin/env python3
"""Read one due prompt from a private JSON plan or record a local outcome.

Plan schema: {schema_version: 1, reset_at: ISO, slots: [{id, at, task_id,
title, prompt, row_url}]}. Use offset-aware timestamps and unique slot IDs.
A slot is active from its actual UTC instant (inclusive) until the next slot or
reset (exclusive). A handled slot never revives an older prompt. Slot IDs may
be reused in a later reset cycle. An edited slot needs a new ID after receipt.

Read:    python3 prompt_queue.py --plan next-prompts.json --state-dir state
Receipt: python3 prompt_queue.py --plan next-prompts.json --state-dir state \
             --receipt-slot slot-id --outcome done --evidence receipt-locator
Use --at with a timezone-aware ISO timestamp to inspect a historical instant
or supply an actual observation time. Without it the clock is current UTC.
This CLI prints text or records evidence locally. It never executes a prompt.
"""
import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from continuity import _fields, _id, _loads, _text, _utc, add_event, load_state


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def parse_plan(raw):
    """Validate the JSON object, preserve display offsets and order by real instants."""
    _fields(raw, ("schema_version", "reset_at", "slots"))
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValueError("expected plan schema_version 1")
    reset = _utc(raw.get("reset_at"))
    if not isinstance(raw.get("slots"), list):
        raise ValueError("slots must be a list")
    slots, ids, times = [], set(), set()
    for item in raw["slots"]:
        _fields(item, ("id", "at", "task_id", "title", "prompt", "row_url"))
        key = _id(item.get("id"), "slot ID")
        at = _utc(item.get("at"))
        if key in ids or at in times:
            raise ValueError("duplicate slot ID or scheduled instant: " + key)
        if at >= reset:
            raise ValueError("slot must begin before the plan reset: " + key)
        ids.add(key)
        times.add(at)
        task = _id(item.get("task_id"), "task ID")
        title = _text(item.get("title"), "title")
        url = _text(item.get("row_url"), "row URL")
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
            raise ValueError("row_url must be an absolute web URL without credentials")
        prompt = item.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("missing prompt: " + key)
        prompt = prompt.replace("\r\n", "\n")
        if any(ord(c) < 32 and c not in "\n\t" or 127 <= ord(c) <= 159 for c in prompt):
            raise ValueError("unexpected control character in prompt: " + key)
        slots.append({"id": key, "at": item["at"], "utc": at, "task_id": task, "title": title,
                      "row_url": url, "prompt": prompt, "event_id": "prompt-slot-" + _digest(reset, key),
                      "fingerprint": _digest(key, at, task, title, prompt, url)[:16]})
    slots.sort(key=lambda x: x["utc"])
    for i, slot in enumerate(slots):
        slot["end"] = slots[i+1]["utc"] if i+1 < len(slots) else reset
    return {"reset_at": raw["reset_at"], "reset_utc": reset, "slots": slots}


def _prefix(slot):
    return "Prompt slot %s [%s]: " % (slot["id"], slot["fingerprint"])


def _existing(slot, events):
    event = next((e for e in events if e["id"] == slot["event_id"]), None)
    if event and (event.get("task_id") != slot["task_id"] or not event["change"].startswith(_prefix(slot))):
        raise ValueError("slot no longer matches its recorded receipt; inspect history and use a new slot ID")
    return event


def read_prompt(plan, events, at):
    """Return human-readable local output without changing state or exposing future prompts."""
    now = _utc(at)
    if now >= plan["reset_utc"]:
        return "Expired — plan reset at %s. No prompt is due." % plan["reset_at"]
    slots = plan["slots"]
    future = next((s for s in slots if s["utc"] > now), None)
    active = next((s for s in slots if s["utc"] <= now < s["end"]), None)
    if active:
        event = _existing(active, events)
        if event is None or event["at"] > now:
            return ("Due: {title}\nSlot: {id} | Scheduled: {at}\nTask: {task_id}\nRow: {row_url}"
                    "\n\nCopyable prompt:\n{prompt}").format(**active)
    if future:
        return "Waiting — next scheduled slot %s (%s) at %s. Reset: %s." % (
            future["id"], future["title"], future["at"], plan["reset_at"])
    return "No unhandled slot before the plan reset at %s." % plan["reset_at"]


def record_receipt(plan, state_dir, slot_id, outcome, evidence, at, note=None):
    """Return (stored event, added). Retain the first timestamp on idempotent retries."""
    slot = next((s for s in plan["slots"] if s["id"] == slot_id), None)
    if slot is None:
        raise ValueError("unknown receipt slot: " + slot_id)
    instant = _utc(at)
    if instant < slot["utc"]:
        raise ValueError("cannot record an outcome before the slot begins")
    if outcome not in ("done", "blocked"):
        raise ValueError("outcome must be done or blocked")
    proof = _text(evidence, "evidence")
    if note is not None:
        note = _text(note, "note", empty=True)

    def payload(stamp):
        timing = "historical" if stamp >= slot["end"] else "in window"
        change = _prefix(slot) + "%s (%s). %s" % (outcome, timing, slot["title"])
        return {"id": slot["event_id"], "at": stamp, "task_id": slot["task_id"],
                "change": change + (" | Note: " + note if note else ""),
                "evidence": list(dict.fromkeys((slot["row_url"], proof)))}

    def retry(prior):
        expected = payload(prior["at"])
        # An omitted optional note on retry preserves the original one.
        if note is None and prior["change"].startswith(expected["change"] + " | Note: "):
            expected["change"] = prior["change"]
        if expected != prior:
            raise ValueError("conflicting receipt for " + slot_id + "; original evidence retained")
        return prior, False

    old = _existing(slot, load_state(state_dir)[1])
    if old:
        return retry(old)
    event = payload(instant)
    try:
        added = add_event(state_dir, event)
    except ValueError:
        # A concurrent identical outcome may have won with a different first timestamp.
        old = _existing(slot, load_state(state_dir)[1])
        if old is None:
            raise
        return retry(old)
    return event, added


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", required=True, help="path to the private JSON plan")
    parser.add_argument("--state-dir", required=True, help="initialized continuity state directory")
    parser.add_argument("--at", help="timezone-aware ISO instant; defaults to current UTC")
    parser.add_argument("--receipt-slot", help="record this slot's outcome in the activity journal")
    parser.add_argument("--outcome", choices=("done", "blocked"))
    parser.add_argument("--evidence", help="nonsecret source receipt or proof locator")
    parser.add_argument("--note", help="optional single-line observation")
    args = parser.parse_args(argv)
    if args.receipt_slot is None and any(v is not None for v in (args.outcome, args.evidence, args.note)):
        parser.error("--outcome, --evidence and --note apply only with --receipt-slot")
    if args.receipt_slot is not None and (not args.outcome or not args.evidence):
        parser.error("--receipt-slot requires --outcome and --evidence")
    at = datetime.now(timezone.utc).isoformat() if args.at is None else args.at
    try:
        plan = parse_plan(_loads(Path(args.plan).read_text(encoding="utf-8")))
        if args.receipt_slot is None:
            print(read_prompt(plan, load_state(args.state_dir)[1], at))
        else:
            event, added = record_receipt(plan, args.state_dir, args.receipt_slot, args.outcome,
                                          args.evidence, at, args.note)
            print(("Recorded" if added else "Already recorded") + " at " + event["at"]
                  + " — " + event["change"] + "\nEvent: " + event["id"])
    except (ValueError, OSError) as exc:
        parser.exit(2, "prompt_queue: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
