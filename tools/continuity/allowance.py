"""Display quota metadata from recent local Codex token-count events."""
import argparse
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


def quota_event(line):
    if b'"rate_limits"' not in line or b'"token_count"' not in line:
        return None
    try:
        value = json.loads(line)
        p = value["payload"]
        if value["type"] != "event_msg" or p["type"] != "token_count":
            return None
        info = p["rate_limits"]
        if info.get("limit_id") != "codex":
            return None
        stamp = datetime.fromisoformat(value["timestamp"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        windows = {}
        for name in ("primary", "secondary"):
            w = info.get(name)
            if not isinstance(w, dict):
                continue
            used, duration, reset = (w.get(k) for k in ("used_percent", "window_minutes", "resets_at"))
            if type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100:
                continue
            if type(duration) is not int or duration <= 0 or type(reset) is not int:
                continue
            windows[name] = (used, duration, datetime.fromtimestamp(reset, timezone.utc))
        return (stamp, windows) if windows else None
    except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError):
        return None


def recent_logs():
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    today = datetime.now(timezone.utc).date()
    for days in range(2):
        date = today - timedelta(days=days)
        yield from (root / date.strftime("%Y/%m/%d")).glob("*.jsonl")


def latest_event(files, now):
    latest = None
    for path in files:
        try:
            with path.open("rb") as log:
                log.seek(0, os.SEEK_END)
                log.seek(max(0, log.tell() - 512_000))
                for line in log:
                    event = quota_event(line)
                    if event and event[0] <= now and (not latest or event[0] > latest[0]):
                        latest = event
        except OSError:
            continue
    return latest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, help="use one known local session log")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    event = latest_event([args.log] if args.log else recent_logs(), now)
    if not event:
        print("No usable local Codex usage record. Current allowance is unknown.")
        return
    when, windows = event
    print("Local Codex observation:", when.astimezone().isoformat(timespec="seconds"))
    for name, (used, duration, reset) in windows.items():
        if reset <= now:
            print(name, "window has passed. Remaining allowance is unknown.")
        else:
            print(f"{name}: {duration} minutes, {100 - used:g}% remaining at observation, "
                  f"resets {reset.astimezone().isoformat(timespec='seconds')}")
    print("Usage after this observation and any unreported window are unknown.")


if __name__ == "__main__":
    main()
