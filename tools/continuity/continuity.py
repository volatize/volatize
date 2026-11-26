#!/usr/bin/env python3
"""Portable, offline project snapshots and append-only activity. Python 3.9+."""
import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


TASK_TEXT = ("status", "summary", "owner", "next_step", "handoff_context")
FILES = ("owner-review.md", "handoff.txt")
RECONCILE = ("Review each relevant event ID, timestamp and receipt against its original upstream record. "
             "Within the task's authorization, update that same record and append its acknowledgement "
             "or unresolved conflict here. Airtable and the upstream Artist OS remain authoritative. "
             "An entry in this local journal awaits separate upstream reconciliation.")


def _object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key: " + key)
        out[key] = value
    return out


def _loads(text):
    return json.loads(text, object_pairs_hook=_object)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fields(obj, allowed):
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    unknown = set(obj) - set(allowed)
    if unknown:
        raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))


def _text(s, label, empty=False):
    if not isinstance(s, str) or (not s.isprintable() and s != ""):
        raise ValueError(label + " must be a single printable text line")
    s = s.strip()
    if not s and not empty:
        raise ValueError("missing " + label)
    return s


def _id(value, label):
    value = _text(value, label)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", value):
        raise ValueError(label + " must be a stable ASCII identifier")
    return value


def _strings(obj, name):
    values = obj.get(name, [])
    if not isinstance(values, list):
        raise ValueError(name + " must be a list of text lines")
    return list(dict.fromkeys(_text(v, name) for v in values))


def _utc(value):
    value = _text(value, "timestamp")
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if dt.tzinfo is None:
            raise ValueError()
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise ValueError("expected an actual timezone-aware ISO timestamp") from None


def _task_fields(obj):
    out = {k: _text(obj[k], k, empty=k in ("owner", "next_step", "handoff_context"))
           for k in TASK_TEXT if k in obj}
    if "evidence" in obj:
        out["evidence"] = _strings(obj, "evidence")
    return out


def _seed(raw):
    _fields(raw, ("schema_version", "project", "as_of", "baseline", "changes", "evidence", "next_steps", "tasks"))
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValueError("expected schema_version 1")
    if "baseline" not in raw or not isinstance(raw.get("tasks"), list):
        raise ValueError("baseline and tasks are required lists")
    result = {"schema_version": 1, "project": _text(raw.get("project"), "project"), "as_of": _utc(raw.get("as_of")),
              **{k: _strings(raw, k) for k in ("baseline", "changes", "evidence", "next_steps")}, "tasks": []}
    ids = set()
    for entry in raw["tasks"]:
        _fields(entry, ("id", "evidence", *TASK_TEXT))
        key = _id(entry.get("id"), "task ID")
        if key in ids or not {"summary", "status"} <= set(entry):
            raise ValueError("seed task needs a unique ID, status and summary: " + key)
        ids.add(key)
        result["tasks"].append({"id": key, "owner": "", "next_step": "", "handoff_context": "",
                                "evidence": [], **_task_fields(entry)})
    return result


def _event(raw):
    _fields(raw, ("id", "at", "task_id", "change", "evidence", *TASK_TEXT))
    result = {"id": _id(raw.get("id"), "event ID"), "at": _utc(raw.get("at")),
              "change": _text(raw.get("change"), "change")}
    if "task_id" in raw:
        result["task_id"] = _id(raw["task_id"], "task ID")
    elif any(k in raw for k in TASK_TEXT):
        raise ValueError("task fields require task_id")
    return {**result, **_task_fields(raw)}


def _atomic(path, data):
    """Stage on the same filesystem, flush, replace, then flush the directory on POSIX."""
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def _lock(directory, name=".continuity.lock", read_only=False):
    """Stable lock inode. OS releases it when its owning process exits."""
    path = directory / name
    mode = "rb" if read_only and path.is_file() else "a+b"
    with path.open(mode) as fh:
        if os.name == "nt":
            import msvcrt
            if mode != "rb" and fh.seek(0, 2) == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_RLCK if read_only else msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_journal(path):
    data = path.read_bytes()
    events = {}
    for line, content in enumerate(data.splitlines(), 1):
        try:
            event = _event(_loads(content.decode("utf-8")))
            previous = events.get(event["id"])
            if previous is not None and previous != event:
                raise ValueError("conflicting event ID " + event["id"])
            events[event["id"]] = event
        except ValueError as exc:
            raise ValueError("invalid activity.jsonl at line %s: %s" % (line, exc)) from exc
    return data, events


def init_state(state_dir, seed):
    """Install a validated snapshot once. A repeat with the same snapshot returns False."""
    source = _seed(seed)
    root = Path(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    with _lock(root):
        snap, journal = root / "seed.json", root / "activity.jsonl"
        if snap.exists():
            if _seed(_loads(snap.read_text(encoding="utf-8"))) != source:
                raise ValueError("different snapshot already installed; use a new state directory")
            _read_journal(journal)
            return False
        if journal.exists() and journal.stat().st_size:
            raise ValueError("refusing to pair an existing nonempty journal with an unknown snapshot")
        if not journal.exists():
            _atomic(journal, b"")
        _atomic(snap, (_json(source) + "\n").encode())
        return True


def add_event(state_dir, event):
    """Append once under lock. Identical retries return False; conflicting IDs raise ValueError."""
    event = _event(event)
    root = Path(state_dir)
    with _lock(root):
        _seed(_loads((root / "seed.json").read_text(encoding="utf-8")))
        journal = root / "activity.jsonl"
        data, events = _read_journal(journal)
        old = events.get(event["id"])
        if old is not None:
            if old != event:
                raise ValueError("event ID already has different content: " + event["id"])
            return False
        separator = b"\n" if data and not data.endswith(b"\n") else b""
        _atomic(journal, data + separator + (_json(event) + "\n").encode())
        return True


def _load_unlocked(root):
    seed = _seed(_loads((root / "seed.json").read_text(encoding="utf-8")))
    _, events = _read_journal(root / "activity.jsonl")
    return seed, sorted(events.values(), key=lambda v: (v["at"], v["id"]))


def load_state(state_dir):
    """Read a coherent snapshot and chronological, deduplicated journal under lock."""
    root = Path(state_dir)
    with _lock(root, read_only=True):
        return _load_unlocked(root)


def current_tasks(seed, events):
    """Overlay only task observations strictly newer than the seed's as_of."""
    tasks = {t["id"]: {**t, "evidence": list(t["evidence"])} for t in seed["tasks"]}
    for e in sorted(events, key=lambda v: (v["at"], v["id"])):
        key = e.get("task_id")
        if not key or e["at"] <= seed["as_of"]:
            continue
        task = tasks.setdefault(key, {"id": key, "status": "Unreported", "summary": "",
                                      "owner": "", "next_step": "", "evidence": [], "handoff_context": ""})
        task.update({field: e[field] for field in TASK_TEXT if field in e})
        task["evidence"] = list(dict.fromkeys(task["evidence"] + e.get("evidence", [])))
    return tasks


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
CREDENTIAL = re.compile(
    r"\b(password|passphrase|api[_ -]?key|(?:access|refresh)[_ -]?token|client[_ -]?secret|"
    r"authorization)\s*[:=]\s*(?:Bearer\s+)?(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s&;,]+)", re.I)
BEARER = re.compile(r"\bBearer\s+[\w.+/=-]+", re.I)


def redact(text, literals=()):
    """Mask specified literals and common credential/email patterns; not a secret detector."""
    for literal in sorted({v for v in literals if v}, key=len, reverse=True):
        text = text.replace(literal, "[redacted]")
    text = CREDENTIAL.sub(lambda m: m.group(1) + "=[redacted]", text)
    return EMAIL.sub("[redacted email]", BEARER.sub("Bearer [redacted]", text))


def _sections(seed, events, include_context, limit):
    tasks = current_tasks(seed, events)
    recent = list(reversed(events))[:limit]
    changes = ["%s [%s] %s%s" % (e["at"], e["id"], e.get("task_id", "") + " — " if e.get("task_id") else "",
                                   e["change"]) for e in recent]
    if len(events) > len(recent):
        changes.append("%s older event(s) remain in activity.jsonl." % (len(events) - len(recent)))
    changes.extend("Snapshot: " + s for s in seed["changes"])
    statuses, evidence, contexts = [], list(seed["evidence"]), []
    actions = ["Snapshot priority — " + line for line in seed["next_steps"]]
    for task in tasks.values():
        label = task["id"] + (" (" + task["owner"] + ")" if task["owner"] else "")
        statuses.append("%s — %s%s" % (label, task["status"], ": " + task["summary"] if task["summary"] else ""))
        evidence.extend("%s — %s" % (task["id"], item) for item in task["evidence"])
        if task["next_step"]:
            actions.append(label + " — " + task["next_step"])
        if include_context and task["handoff_context"]:
            contexts.append(task["id"] + " — " + task["handoff_context"])
    for e in recent:
        if not e.get("task_id") or e["at"] <= seed["as_of"]:
            evidence.extend("%s — %s" % (e["id"], item) for item in e.get("evidence", []))
    sections = {"Durable baseline": seed["baseline"], "Changes": changes, "Current statuses": statuses,
                "Evidence": list(dict.fromkeys(evidence)), "Actionable next steps": actions}
    if include_context:
        sections["Redacted task context"] = contexts
    sections["Upstream reconciliation"] = [RECONCILE]
    return sections


def render_texts(seed, events, include_context=False, literals=(), limit=20):
    """Return owner Markdown and a separate self-contained plain-text handoff."""
    if type(limit) is not int or limit < 1:
        raise ValueError("change limit must be at least one")
    sections = _sections(seed, events, include_context, limit)
    snapshot = hashlib.sha256((_json(seed) + "\n" + _json(events)).encode()).hexdigest()[:16]
    intro = "%s | Baseline %s | Journal events %s | Revision %s" % (
        seed["project"], seed["as_of"], len(events), snapshot)
    # Render recorded text as content. An event title must never embed an image in a review.
    def markdown_line(value):
        return html.escape(redact(value, literals), quote=False).replace("![", "\\![")

    owner = ["# Owner review", "", markdown_line(intro)]
    owner_order = ["Changes", "Current statuses", "Actionable next steps", "Evidence", "Durable baseline"]
    if include_context:
        owner_order.append("Redacted task context")
    for title in [*owner_order, "Upstream reconciliation"]:
        owner.extend(("", "## " + title, ""))
        owner.extend("- " + markdown_line(s) for s in sections[title] or ["None recorded."])
    handoff = ["PROJECT HANDOFF", redact(intro, literals), "", "HOW TO RESUME",
               "1. Read seed.json for the checkpoint and activity.jsonl for subsequent and historical observations.",
               "2. To regenerate these reports, run from tools/continuity:",
               "   python3 continuity.py render --state-dir STATE --out-dir OUT",
               "3. Open the latest canonical queue row and its receipts. Verify the owner and current scope before acting.",
               "   Use authorized account access; return any unresolved provider identity prompt to its owner."]
    handoff_order = ["Actionable next steps", "Current statuses", "Changes", "Durable baseline", "Evidence"]
    if include_context:
        handoff_order.append("Redacted task context")
    for title in [*handoff_order, "Upstream reconciliation"]:
        handoff.extend(("", title.upper()))
        handoff.extend("* " + redact(s, literals) for s in sections[title] or ["None recorded."])
    return "\n".join(owner) + "\n", "\n".join(handoff) + "\n"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def render(state_dir, out_dir, include_context=False, literals=(), limit=20):
    """Publish two derived reports. Refuse to overwrite an unrecognized or edited report."""
    state, out = Path(state_dir), Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with _lock(state), _lock(out, ".continuity-render.lock"):
        seed, events = _load_unlocked(state)
        texts = render_texts(seed, events, include_context, literals, limit)
        outputs = {name: text.encode() for name, text in zip(FILES, texts)}
        receipt = out / ".continuity-render.json"
        history = _loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
        if (not isinstance(history, dict) or set(history) - set(FILES)
                or any(not isinstance(hashes, list) or not all(isinstance(v, str)
                       and re.fullmatch(r"[0-9a-f]{64}", v) for v in hashes) for hashes in history.values())):
            raise ValueError("invalid report receipt; use a fresh --out-dir")
        for name, data in outputs.items():
            target = out / name
            if target.is_symlink():
                raise ValueError("refusing to replace symbolic link: " + name)
            if target.exists() and _digest(target.read_bytes()) not in [*history.get(name, []), _digest(data)]:
                raise ValueError("preserving edited or unrecognized report: " + name + "; use a fresh --out-dir")
        # Record both old and intended hashes before replacing either file. Retrying
        # after an interruption can finish the pair without silently accepting edits.
        pending = {n: list(dict.fromkeys(history.get(n, []) + [_digest(d)])) for n, d in outputs.items()}
        _atomic(receipt, (_json(pending) + "\n").encode())
        for name, data in outputs.items():
            target = out / name
            if not target.exists() or target.read_bytes() != data:
                _atomic(target, data)
        _atomic(receipt, (_json({n: [_digest(d)] for n, d in outputs.items()}) + "\n").encode())
    return tuple(out / name for name in FILES)


def _input(path):
    return _loads(sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for cmd in ("init", "add", "render"):
        sub = subs.add_parser(cmd)
        sub.add_argument("--state-dir", required=True)
        if cmd == "init":
            sub.add_argument("--seed", required=True, help="seed JSON file or - for stdin")
        elif cmd == "add":
            sub.add_argument("--event", required=True, help="one JSON object or - for stdin")
        else:
            sub.add_argument("--out-dir", required=True)
            sub.add_argument("--include-context", action="store_true", help="include only recorded shareable context")
            sub.add_argument("--redact-file", help="one additional literal to mask per line, case-sensitive")
            sub.add_argument("--limit", type=int, default=20, help="maximum recent journal entries in Changes")
    args = parser.parse_args()
    try:
        if args.command == "init":
            print("initialized" if init_state(args.state_dir, _input(args.seed)) else "already initialized")
        elif args.command == "add":
            event = _input(args.event)
            saved = add_event(args.state_dir, event)
            print(("added " if saved else "already recorded ") + event["id"])
        else:
            literals = Path(args.redact_file).read_text(encoding="utf-8").splitlines() if args.redact_file else []
            for path in render(args.state_dir, args.out_dir, args.include_context, literals, args.limit):
                print(path)
    except (OSError, ValueError) as exc:
        parser.exit(2, "continuity: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
