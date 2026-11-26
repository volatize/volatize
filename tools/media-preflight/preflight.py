#!/usr/bin/env python3
"""Local media quality checks and per-channel publication reconciliation."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

VERSION = "1.0"
RULE_VERSION = "2"
SHA = re.compile(r"[a-f0-9]{64}")
NUMBER = r"(?:-?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)"
ANGLES = (0.1, 0.5, 0.9)


def executable(name, override):
    candidates = [override] if override else [shutil.which(name), "/Applications/Streamlabs Desktop.app/Contents/Frameworks/" + name]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    raise ValueError(f"Could not find {name}. Specify --{name} with its installed path.")


def run(args, timeout):
    result = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)
    if result.returncode:
        error = result.stderr.strip().splitlines()
        raise ValueError(error[-1] if error else f"{Path(args[0]).name} exited {result.returncode}")
    return result


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def identity(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def fingerprint(path, conn):
    before = identity(path)
    key = json.dumps(before)
    row = conn.execute("SELECT sha FROM files WHERE key=?", (key,)).fetchone()
    if row:
        return row[0], before
    sha = digest(path)
    if identity(path) != before:
        raise ValueError("File changed during hashing; retry.")
    with conn:
        conn.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (key, sha))
    return sha, before


def probe_media(path, probe):
    fields = "format=duration:stream=index,codec_type,width,height,start_time,duration:stream_disposition=attached_pic:stream_side_data=rotation"
    raw = run([probe, "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries", fields, "-of", "json", str(path)], 90)
    info = json.loads(raw.stdout)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video or not audio:
        raise ValueError("Missing picture or audio stream.")
    rotation = next((float(d["rotation"]) for d in video.get("side_data_list", []) if "rotation" in d), 0)
    width, height = int(video["width"]), int(video["height"])
    if round(rotation) % 180 == 90:
        width, height = height, width
    raw_duration = video.get("duration")
    if raw_duration in (None, "N/A"):
        raw_duration = info["format"].get("duration")
    if raw_duration in (None, "N/A"):
        raise ValueError("Video duration is unavailable.")
    duration = float(raw_duration)
    if not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0:
        raise ValueError("Invalid video dimensions or duration.")
    return video, audio, duration, width, height


def sampled_silence(log, duration):
    intervals, start = [], None
    for event in re.finditer(r"silence_(start|end):\s*(" + NUMBER + ")", log):
        time = float(event[2])
        if event[1] == "start":
            start = time
        elif start is not None:
            intervals.append((start, time))
            start = None
    if start is not None:
        intervals.append((start, duration))
    half = min(.3, duration / 12)
    return [round(duration * ratio, 2) for ratio in ANGLES if any(
        left <= duration * ratio - half and duration * ratio + half <= right
        for left, right in intervals)]


def inspect(path, ffmpeg, ffprobe):
    video, audio, duration, width, height = probe_media(path, ffprobe)
    args = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-xerror", "-threads", "2",
            "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", f"0:{video['index']}", "-map", f"0:{audio['index']}",
            "-filter_threads", "1", "-af", "asetpts=PTS-STARTPTS,silencedetect=noise=-58dB:d=0.4,volumedetect", "-f", "null", "-"]
    log = run(args, max(120, duration * 3)).stderr
    peak = re.search(r"max_volume:\s*(" + NUMBER + r"|-inf) dB", log)
    if not peak:
        raise ValueError("Decoder returned no measurable audio.")
    value = float(peak[1])
    reasons = []
    if value <= -58:
        reasons.append("Audio is silent or below -58 dBFS for the entire file.")
    quiet = sampled_silence(log, duration)
    if quiet:
        reasons.append("Inspect quiet audio near " + ", ".join(f"{s:g}s" for s in quiet) + ".")
    def start_time(stream):
        value = stream.get("start_time")
        return float(value) if value not in (None, "N/A") else 0.0

    offset = start_time(audio) - start_time(video)
    if offset > .75:
        reasons.append("Audio stream starts over 0.75s after picture.")
    audio_duration = audio.get("duration")
    if audio_duration and audio_duration != "N/A" and offset + float(audio_duration) + .75 < duration:
        reasons.append("Audio stream ends over 0.75s before picture.")
    return {"seconds":round(duration, 3), "width":width, "height":height,
            "peak_dbfs":value if math.isfinite(value) else None, "notes":reasons}


def validate(catalog):
    if not isinstance(catalog, dict) or catalog.get("version") != 1:
        raise ValueError("Catalog version must be 1.")
    channels = catalog.get("channels")
    clips = catalog.get("clips")
    if not isinstance(channels, dict) or not channels or not isinstance(clips, list):
        raise ValueError("Supply channels and clips.")
    if any(not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip() for k,v in channels.items()):
        raise ValueError("Each channel key and brand must be nonempty text.")
    ids = set()
    for c in clips:
        if not isinstance(c, dict):
            raise ValueError("Each clip must be an object.")
        for field in ("id", "brand", "channel", "title", "path", "layout", "sha256"):
            if not isinstance(c.get(field), str) or not c[field].strip():
                raise ValueError(f"Missing clip field {field}.")
        if (c["id"],c["channel"]) in ids or not SHA.fullmatch(c["sha256"]) or c["layout"] not in ("portrait","landscape","square"):
            raise ValueError("Invalid or duplicate clip ID/channel, checksum or layout.")
        ids.add((c["id"],c["channel"]))
    placements = catalog.get("receipts", [])
    if not isinstance(placements, list):
        raise ValueError("Receipts must be a list.")
    for p in placements:
        if not isinstance(p, dict):
            raise ValueError("Each receipt must be an object.")
        if (not p.get("asset_id") or not SHA.fullmatch(p.get("sha256","")) or p.get("channel") not in channels
                or p.get("visibility") not in ("public","private","unlisted","scheduled")
                or not is_reference(p.get("url", ""), p["channel"])):
            raise ValueError("Invalid placement receipt.")
    return channels, clips


def is_reference(value, channel):
    if not isinstance(value, str):
        return False
    url = urlparse(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        return False
    if not re.fullmatch(r"UC[\w-]{22}", channel):
        return True
    # A YouTube placement needs an identifiable video, not merely a channel homepage.
    if url.hostname == "youtu.be":
        video_id = url.path.removeprefix("/")
    elif url.hostname in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        if url.path == "/watch":
            video_id = parse_qs(url.query).get("v", [""])[0]
        elif url.path.startswith("/shorts/"):
            video_id = url.path.removeprefix("/shorts/")
        else:
            return False
    else:
        return False
    return re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) is not None


def evaluate(catalog, root, conn, binaries):
    channels, clips = validate(catalog)
    ffmpeg, ffprobe = binaries
    build = [RULE_VERSION]
    for program in binaries:
        build.append(run([program, "-version"], 15).stdout.strip())
    engine = hashlib.sha256("\n".join(build).encode()).hexdigest()
    conn.executescript("CREATE TABLE IF NOT EXISTS files(key TEXT PRIMARY KEY, sha TEXT NOT NULL);"
                       "CREATE TABLE IF NOT EXISTS checks(engine TEXT, sha TEXT, data TEXT, PRIMARY KEY(engine,sha));")
    rows = []
    receipts = catalog.get("receipts", [])
    for clip in clips:
        channel = clip["channel"]
        row = {k:clip[k] for k in ("id","title","brand","channel")}
        row.update(status="review", notes=[], cache="unused")
        rows.append(row)
        if channels.get(channel) != clip["brand"]:
            row["notes"].append("Brand does not match this approved channel.")
            continue
        saved = [r for r in receipts if r["channel"] == channel and
                 (r["asset_id"] == clip["id"] or r["sha256"] == clip["sha256"])]
        if saved:
            row["receipts"] = [{"visibility":r["visibility"], "url":r["url"]} for r in saved]
        try:
            path = (root/clip["path"]).resolve()
            if not path.is_file():
                raise ValueError("Media file is missing.")
            sha, snapshot = fingerprint(path, conn)
            if sha != clip["sha256"]:
                raise ValueError("File differs from its approved SHA-256.")
            match = conn.execute("SELECT data FROM checks WHERE engine=? AND sha=?", (engine,sha)).fetchone()
            if match:
                report = json.loads(match[0])
                row["cache"] = "hit"
            else:
                report = inspect(path, ffmpeg, ffprobe)
                if identity(path) != snapshot:
                    raise ValueError("Media changed during decode; retry.")
                with conn:
                    conn.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?)",(engine,sha,json.dumps(report,allow_nan=False)))
                row["cache"] = "decoded"
            if identity(path) != snapshot:
                raise ValueError("Media changed during the check; retry.")
            row.update({k:v for k,v in report.items() if k!="notes"})
            row["sha256"] = sha
            row["notes"].extend(report["notes"])
            w,h = report["width"],report["height"]
            shape = "square" if w == h else ("portrait" if w < h else "landscape")
            if shape != clip["layout"]:
                row["notes"].append(f"Expected {clip['layout']}, got {shape}.")
            if saved:
                row["status"] = "recorded"
                if any(r["asset_id"] == clip["id"] and r["sha256"] != sha for r in saved):
                    row["notes"].append("Existing receipt uses another master; reconcile revisions before any upload.")
            elif not row["notes"]:
                row["status"] = "ready for destination check"
        except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
            row["notes"].append(str(exc))
    copies = defaultdict(list)
    for row in rows:
        if row.get("sha256"):
            copies[(row["channel"],row["sha256"])].append(row)
    for group in copies.values():
        if len(group) > 1:
            for row in group:
                if row["status"] == "ready for destination check":
                    row["status"] = "review"
                row["notes"].append("The same master appears multiple times on this channel.")
    return rows


def atomic_text(path, text):
    path.parent.mkdir(parents=True,exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=path.parent,delete=False) as out:
            name=out.name
            out.write(text)
        os.replace(name,path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def html_report(summary):
    """Render the operator's private snapshot without remote fonts, scripts or trackers."""
    cards = []
    for row in summary["clips"]:
        esc = lambda key: escape(str(row.get(key, "")))
        detail = ", ".join(escape(n) for n in row["notes"])
        receipts = " ".join(
            '<a href="{}">{}</a>'.format(escape(r["url"], quote=True), escape(r["visibility"]).capitalize())
            for r in row.get("receipts", [])
        )
        media = ""
        if "width" in row:
            media = f'{row["width"]} × {row["height"]} · {row["seconds"]:g} s'
        status = {"recorded":"Placement on record", "ready for destination check":"Check destination before upload",
                  "review":"Review needed"}[row["status"]]
        cards.append(f'<article><small>{esc("brand")}</small><h2>{esc("title")}</h2>'
                     f'<p>{status}</p><div>{media}</div><div>{receipts}</div>'
                     + (f'<p>{detail}</p>' if detail else '') + '</article>')
    css = """*{box-sizing:border-box}body{margin:0;background:#faf7f0;color:#192820;font:16px/1.5 system-ui}
main{max-width:900px;margin:4rem auto;padding:0 1.3rem}h1,h2{font-family:Georgia,serif;font-weight:normal}
h1{font-size:clamp(2.5rem,8vw,4.4rem);letter-spacing:-.06em;margin:0}h2{font-size:1.65rem;line-height:1.1;margin:.25em 0}
header{padding-bottom:1.4rem;border-bottom:2px solid #304937}section{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(270px,100%),1fr));gap:1.5rem}
article{padding:1.1rem .3rem .9rem;border-bottom:1px solid #b7c1af}small{color:#48614f;font-size:.8rem}a{color:#155844}p{margin:.5rem 0}article div{font-size:.86rem}"""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>Media preflight</title><style>' + css
            + '</style></head><body><main><header><h1>Media preflight</h1><p>'
            + escape(summary["checked_at"]) + '</p><p>Placement receipts come from the private catalog. '
            + 'Check the channel for a recent post or draft before uploading a ready master.</p></header><section>'
            + ''.join(cards) + '</section></main></body></html>')



def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog",type=Path)
    parser.add_argument("--cache",type=Path,help="SQLite cache; defaults to the catalog folder")
    parser.add_argument("--report",type=Path,help="Optional JSON results")
    parser.add_argument("--html",type=Path,help="Optional standalone private HTML report")
    parser.add_argument("--ffmpeg")
    parser.add_argument("--ffprobe")
    args=parser.parse_args()
    try:
        root=args.catalog.resolve().parent
        cache=args.cache or (root/".preflight-cache.sqlite3")
        catalog=json.loads(args.catalog.read_text(encoding="utf-8"))
        validate(catalog)
        protected = {args.catalog.resolve()} | {(root / c["path"]).resolve() for c in catalog["clips"]}
        outputs = [x.resolve() for x in (cache, args.report, args.html) if x is not None]
        if len(outputs) != len(set(outputs)) or protected.intersection(outputs):
            raise ValueError("The catalog, media files, report and cache must use distinct paths.")
        bins=tuple(executable(name,getattr(args,name)) for name in ("ffmpeg","ffprobe"))
        with closing(sqlite3.connect(cache,timeout=30)) as conn:
            rows=evaluate(catalog,root,conn,bins)
        summary={"version":VERSION,"checked_at":datetime.now(timezone.utc).isoformat(),
                 "statuses":dict(Counter(r["status"] for r in rows)),"cache":dict(Counter(r["cache"] for r in rows)), "clips":rows}
        if args.report:
            atomic_text(args.report, json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        if args.html:
            atomic_text(args.html, html_report(summary))
        for row in rows:
            print(f"{row['status']:28} {row['title']}  [{row['cache']}]")
            for note in row["notes"]:
                print("  "+note)
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,subprocess.TimeoutExpired) as exc:
        parser.exit(2,f"Preflight error: {exc}\n")
    return int(any(r["status"]=="review" or r["notes"] for r in rows))


if __name__=="__main__":
    sys.exit(main())
