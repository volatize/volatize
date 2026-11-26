#!/usr/bin/env python3
"""Compare native watch time for a preregistered pair, offline (Python 3.9+).

Run: python3 retention.py study.json   (use - for stdin)
API: compare(study: dict) -> dict. A malformed envelope raises ValueError;
unusable measurements are reported in the result. No inputs are fetched.

Input JSON has two required keys:
  enrollment: {id, registered_at, receipt, tolerance_seconds,
               pair: [{media_id, duration_seconds}, {media_id, duration_seconds}]}
  platforms: [{platform, posts: [
    {media_id, post_id, duration_seconds, published_at, release_receipt,
     release_context, measurements: [
       {enrollment_id, post_id, checkpoint_hours, observed_at, elapsed_seconds,
        receipt, exposure, plays, play_definition, average_watch_seconds,
        watch_definition}]}]}]
  Extra metadata is ignored.

Use one stable provider ID per platform. In each platform, release_context
identifies the same documented, comparable posting conditions. exposure
describes traffic over the entire observation window and must be "organic".
Report cumulative plays as of each observation, not plays in a daily slice.
Receipts are nonsecret source locators, e.g. a file and row or timestamp.
Use a distinct metric-row locator for each post/checkpoint, including within a
shared export. Source identity and organic comparability need human verification.

All dates must be actual timezone-aware ISO timestamps. elapsed_seconds must
agree with the two dates. Enrollment declares the permitted absolute deviation
from each post's 24/72-hour anniversary; 0 means exact. The windows must not
overlap. Unavailable evidence stays unavailable. See test_retention.py for a
complete runnable synthetic example.

Output gap_pp is percent of duration for pair[0] minus that for pair[1].
Replay-inclusive percentages may exceed 100. Decisions use unrounded values.
A 72-hour repeat candidate is an exploratory signal, not a causal estimate.
"""

import argparse
import json
import math
import sys
from collections import Counter
from datetime import datetime, timezone
from fractions import Fraction

CHECKPOINTS = (24, 72)


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _number(value):
    if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
        return None
    return Fraction(str(value))


def _timestamp(value):
    value = _text(value)
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _elapsed(a, b):
    delta = b - a
    return Fraction(delta.days * 86400 + delta.seconds) + Fraction(delta.microseconds, 1000000)


def _rounded(value):
    return round(float(value), 6)


def _enrollment(source):
    if not isinstance(source, dict):
        raise ValueError("enrollment must be an object")
    registered = _timestamp(source.get("registered_at"))
    tolerance = _number(source.get("tolerance_seconds"))
    if not (_text(source.get("id")) and _text(source.get("receipt")) and registered):
        raise ValueError("enrollment needs an ID, actual timezone-aware registered_at and receipt")
    if tolerance is None or not 0 <= tolerance < 24 * 3600:
        raise ValueError("explicit tolerance_seconds must be nonnegative and keep the windows disjoint")
    pair = source.get("pair")
    if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, dict) for x in pair):
        raise ValueError("pair must contain two enrolled media records")
    durations = {}
    for clip in pair:
        key, duration = _text(clip.get("media_id")), _number(clip.get("duration_seconds"))
        if not key or key in durations or duration is None or duration <= 0:
            raise ValueError("enroll two distinct media IDs with positive finite durations")
        durations[key] = duration
    return registered, tolerance, durations


def _reading(row, post, duration, enrollment_id, published, hours, tolerance, receipt_counts):
    errors = []
    clip = _text(post.get("media_id"))
    result = {"media_id": clip, "post_id": _text(post.get("post_id")),
              "published_at": post.get("published_at"), "release_receipt": _text(post.get("release_receipt")),
              "observed_at": row.get("observed_at"), "elapsed_seconds": row.get("elapsed_seconds"),
              "receipt": _text(row.get("receipt")), "plays": row.get("plays"),
              "release_context": _text(post.get("release_context")), "exposure": _text(row.get("exposure")),
              "average_watch_seconds": row.get("average_watch_seconds"), "normalized_percent": None}
    if _text(row.get("enrollment_id")) != enrollment_id or _text(row.get("post_id")) != result["post_id"]:
        errors.append("measurement is not bound to the enrolled study and published post")
    if not result["receipt"] or receipt_counts[result["receipt"]] != 1:
        errors.append("missing or reused measurement receipt")
    if _text(row.get("exposure")).casefold() != "organic":
        errors.append("organic exposure unverified")
    observed = _timestamp(row.get("observed_at"))
    elapsed = _number(row.get("elapsed_seconds"))
    if not (published and observed) or elapsed is None or elapsed < 0:
        errors.append("missing or invalid actual timing")
    elif _elapsed(published, observed) != elapsed:
        errors.append("elapsed_seconds contradicts receipt dates")
    elif abs(elapsed - hours * 3600) > tolerance:
        errors.append("outside preregistered post-relative checkpoint")
    plays = row.get("plays")
    average = _number(row.get("average_watch_seconds"))
    if type(plays) is not int or plays <= 0:
        errors.append("plays must be a positive integer")
    if average is None or average < 0:
        errors.append("average watch time unavailable or invalid")
    ratio = None
    if average is not None and average >= 0 and type(plays) is int and plays > 0:
        ratio = average * 100 / duration
        result["normalized_percent"] = _rounded(ratio)
    for key in ("play_definition", "watch_definition"):
        result[key] = _text(row.get(key))
        if not result[key]:
            errors.append("missing " + key)
    return result, ratio, [clip + ": " + msg for msg in errors]


def _platform(platform, duplicate, enrollment, registered, tolerance, durations, receipt_counts, release_counts, enrollment_errors):
    keys = list(durations)
    issues = list(enrollment_errors)
    if duplicate:
        issues.append("duplicate platform ID")
    posts = platform.get("posts")
    if not isinstance(posts, list) or not all(isinstance(p, dict) for p in posts):
        posts = []
        issues.append("posts must be a list of records")
    if Counter(_text(p.get("media_id")) for p in posts) != Counter(keys):
        issues.append("platform needs exactly one release for each enrolled media ID")
    ids = [_text(p.get("post_id")) for p in posts]
    if any(not v for v in ids) or len(set(ids)) != len(ids):
        issues.append("missing or reused native post ID")
    sources = [_text(p.get("release_receipt")) for p in posts]
    if any(not v or release_counts[v] != 1 for v in sources):
        issues.append("missing or reused release receipt; identify each post")
    contexts = [_text(p.get("release_context")) for p in posts]
    if not contexts or any(not v for v in contexts) or len(set(contexts)) != 1:
        issues.append("missing or unmatched release context")
    by_hour = {h: [] for h in CHECKPOINTS}
    for post in posts:
        clip = _text(post.get("media_id"))
        if clip not in durations:
            continue
        if _number(post.get("duration_seconds")) != durations[clip]:
            issues.append(clip + ": posted cut differs from enrolled duration")
        published = _timestamp(post.get("published_at"))
        if not published or published < registered:
            issues.append(clip + ": publication lacks an actual date at or after registration")
        rows = post.get("measurements")
        if not isinstance(rows, list):
            issues.append(clip + ": measurements must be a list")
            continue
        for row in rows:
            if not isinstance(row, dict) or type(row.get("checkpoint_hours")) is not int or row["checkpoint_hours"] not in CHECKPOINTS:
                issues.append(clip + ": malformed or unknown checkpoint")
                continue
            by_hour[row["checkpoint_hours"]].append((clip, post, published, row))

    checks = {}
    prior_readings = {}
    for hour, records in by_hour.items():
        reasons, readings, ratios = list(issues), [], {}
        observation_counts = Counter(r[0] for r in records)
        if observation_counts != Counter(keys):
            reasons.append("missing or duplicate checkpoint observation for the pair")
        for clip, post, published, row in records:
            reading, ratio, errors = _reading(row, post, durations[clip], enrollment["id"].strip(),
                                              published, hour, tolerance, receipt_counts)
            previous = prior_readings.get(clip)
            if hour == 24 and not errors and observation_counts[clip] == 1:
                prior_readings[clip] = reading
            if (hour == 72 and not errors and previous
                    and reading["play_definition"] == previous["play_definition"]
                    and reading["plays"] < previous["plays"]):
                errors.append(clip + ": cumulative plays decreased since 24 hours; verify revised receipts")
            readings.append(reading)
            ratios[clip] = ratio
            reasons.extend(errors)
        for field in ("play_definition", "watch_definition"):
            if len({r[field] for r in readings}) > 1:
                reasons.append("unmatched " + field)
        gap = None if reasons else ratios[keys[0]] - ratios[keys[1]]
        candidate = None
        if hour == 24:
            reasons.append("24-hour checkpoint is descriptive only")
        elif gap is not None:
            if any(r["plays"] < 100 for r in readings):
                reasons.append("fewer than 100 plays on at least one post")
            elif abs(gap) < 10:
                reasons.append("gap below 10 percentage points")
            else:
                candidate = keys[0] if gap > 0 else keys[1]
        checks[str(hour)] = {"observations": readings, "gap_pp": None if gap is None else _rounded(gap),
                             "candidate": candidate, "reasons": list(dict.fromkeys(reasons))}
    return {"platform": platform["platform"].strip().casefold(), "checkpoints": checks}


def compare(study):
    """Return a JSON-compatible per-platform audit and 72-hour repeat-test signal."""
    if not isinstance(study, dict) or not isinstance(study.get("platforms"), list):
        raise ValueError("study requires an enrollment and a platforms list")
    enrollment = study.get("enrollment")
    registered, tolerance, durations = _enrollment(enrollment)
    keys = list(durations)
    errors = []
    if abs(durations[keys[0]] - durations[keys[1]]) > 2:
        errors.append("enrolled durations differ by more than two seconds; exploratory only")
    platforms = study["platforms"]
    if any(not isinstance(p, dict) or not _text(p.get("platform")) for p in platforms):
        raise ValueError("each platform needs a stable nonempty provider ID")
    counts = Counter(p["platform"].strip().casefold() for p in platforms)
    receipts, release_counts = Counter(), Counter()
    for platform in platforms:
        posts = platform.get("posts")
        for post in posts if isinstance(posts, list) else []:
            if not isinstance(post, dict):
                continue
            release_counts[_text(post.get("release_receipt"))] += 1
            rows = post.get("measurements")
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict) and _text(row.get("receipt")):
                    receipts[_text(row["receipt"])] += 1
    audits = [_platform(p, counts[p["platform"].strip().casefold()] > 1, enrollment,
                        registered, tolerance, durations, receipts, release_counts, errors) for p in platforms]
    support = {key: [p["platform"] for p in audits if p["checkpoints"]["72"]["candidate"] == key]
               for key in keys}
    eligible = [key for key in keys if len(support[key]) >= 2]
    candidate = eligible[0] if len(eligible) == 1 else None
    if not candidate:
        errors.append("opposing two-platform signals" if len(eligible) > 1 else
                      "fewer than two qualifying platforms favor the same enrolled clip")
    return {"enrollment_id": enrollment["id"].strip(), "enrollment_receipt": enrollment["receipt"].strip(),
            "registered_at": enrollment["registered_at"], "pair": enrollment["pair"],
            "tolerance_seconds": enrollment["tolerance_seconds"], "platforms": audits,
            "supporting_platforms": support, "status": "repeat_candidate" if candidate else "inconclusive",
            "candidate": candidate, "reasons": errors}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field: " + key)
        result[key] = value
    return result


def _invalid_number(value):
    raise ValueError("invalid JSON number: " + value)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("study", type=argparse.FileType("r", encoding="utf-8"), help="JSON study file or - for stdin")
    args = parser.parse_args()
    try:
        with args.study as stream:
            report = compare(json.load(stream, object_pairs_hook=_unique_object,
                                       parse_constant=_invalid_number))
        print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    except (ValueError, OverflowError, OSError) as exc:
        parser.exit(2, "retention: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
