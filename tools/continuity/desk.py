"""Refresh a portable project, record an observation, or prepare a macOS daily job."""
import argparse
import hashlib
import json
import os
import plistlib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from continuity import add_event, init_state, load_state, render


def daily_plist(root):
    key = hashlib.sha256(str(root).encode()).hexdigest()[:12]
    return {"Label": "local.venture.continuity." + key,
            "ProgramArguments": [sys.executable, str(Path(__file__).resolve()),
                                 "--root", str(root), "sync"],
            "StartCalendarInterval": {"Hour": 18, "Minute": 0}, "RunAtLoad": True,
            "StandardOutPath": str(root / "daily-refresh.log"),
            "StandardErrorPath": str(root / "daily-refresh-errors.log")}


def install_job(root, dry_run):
    config = daily_plist(root)
    if dry_run:
        sys.stdout.buffer.write(plistlib.dumps(config))
        return
    if sys.platform != "darwin":
        raise ValueError("the daily installer requires macOS")
    if any(p in {"Downloads", ".Trash"} for p in root.parts):
        raise ValueError("move the extracted folder to a permanent location first")
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(exist_ok=True, parents=True)
    target = agents / (config["Label"] + ".plist")
    data = plistlib.dumps(config)
    if target.exists() and target.read_bytes() != data:
        raise ValueError("existing job configuration differs: " + str(target))
    if not target.exists():
        with target.open("xb") as fp:
            fp.write(data)
    domain = "gui/" + str(os.getuid())
    service = domain + "/" + config["Label"]
    if subprocess.run(["launchctl", "print", service], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run(["launchctl", "bootstrap", domain, str(target)], check=True)
    subprocess.run(["launchctl", "print", service], stdout=subprocess.DEVNULL, check=True)
    print("Installed daily at 6 p.m. local time. Configuration:", target)
    print("To disable: launchctl bootout", service)
    print("After disabling, remove the named plist to prevent reloading at login.")


def record(root, args):
    label = args.id or input("Stable event ID (reuse for a retry): ").strip()
    task = args.task or input("Task ID (blank for project-wide): ").strip()
    fact = args.change or input("What happened? ").strip()
    proof = args.evidence or input("Receipt URL or local evidence path: ").strip()
    if not proof:
        raise ValueError("a receipt or evidence path is required")
    _, history = load_state(root / "state")
    previous = next((row for row in history if row["id"] == label), {})
    event = dict(id=label, at=args.at or previous.get("at") or datetime.now(timezone.utc).isoformat(), change=fact,
                 evidence=[proof])
    if task:
        event["task_id"] = task
    for field in ("next_step", "status", "summary"):
        value = getattr(args, field)
        if value is not None:
            event[field] = value
    print("Recorded" if add_event(root / "state", event) else "Already recorded", label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="extracted project folder")
    cmds = parser.add_subparsers(dest="command", required=True)
    cmds.add_parser("update", help="rebuild both review documents offline")
    cmds.add_parser("sync", help="look for changes on configured public feeds, then rebuild")
    add = cmds.add_parser("record", help="log an evidence-backed change and rebuild both files")
    for arg in ("id", "task", "change", "evidence", "at", "next-step", "status", "summary"):
        add.add_argument("--" + arg)
    cmds.add_parser("install-daily").add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.command == "install-daily":
        install_job(root, args.dry_run)
        return 0
    state = root / "state"
    if not (state / "seed.json").exists():
        seed = json.loads((root / "snapshots" / "initial-state.json").read_text(encoding="utf-8"))
        init_state(state, seed)
    if args.command == "record":
        record(root, args)
    status = 0
    if args.command == "sync":
        status = subprocess.run([sys.executable, str(Path(__file__).with_name("sync_public.py")),
                                 "--state-dir", str(state)]).returncode
    for path in render(state, root):
        print(path)
    return status


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit("desk: " + str(exc))
