"""Offline review of the supplied media. No network, inference or filename classification."""

from collections import defaultdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from .models import DatasetError


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name("media_reviews.json").read_text(encoding="utf-8"))


def timestamp(ms):
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def language(copy):
    if re.search("[\u0c00-\u0c7f]", copy) and re.search("[\u0900-\u097f]", copy):
        return "mixed"
    if re.search("[\u0c00-\u0c7f]", copy):
        return "Telugu"
    if re.search("[\u0900-\u097f]", copy):
        return "Marathi" if "नाशिक" in copy else "Devanagari"
    if re.search(r"[¿¡]|(?:\bpara\b|\belige\b|\btu\b|\bprimera\b)", copy, re.I):
        return "Spanish"
    return "English" if re.search("[a-zA-Z]", copy) else "unknown"


def review_asset(repository, ad):
    """Verify the bytes of every card before reusing a human-readable visual note."""
    try:
        paths = repository.media_paths(ad)
        frames = []
        for index, path in enumerate(paths, start=1):
            name = path.relative_to(repository.dataset).as_posix()
            record = catalog().get(name)
            if not record:
                return None
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                    return None
            for observation in record["observations"]:
                frames.append({**observation, "path": name, "card": index, "card_count": len(paths)})
        return frames
    except (DatasetError, OSError):
        return None


def inspect_placement(ad, frames, segments, expected_delivery_ids=()):
    """Use half-open original-file intervals, never infer an exposure across a gap."""
    windows = defaultdict(list)
    for s in sorted(segments, key=lambda s: s["segment_start_ms"]):
        windows[s["delivery_id"]].append(s)
    intervals = {}
    for did, rows in windows.items():
        merged = []
        for row in rows:
            lo, hi = row["segment_start_ms"], row["segment_end_ms"]
            if merged and lo <= merged[-1][1]:
                merged[-1][1] = max(hi, merged[-1][1])
            else:
                merged.append([lo, hi])
        intervals[did] = merged
    cues = []
    for frame in frames or []:
        ms = frame.get("timestamp_ms")
        if ms is None:
            prefix = f"Card {frame['card']} of {frame['card_count']}" if frame["card_count"] > 1 else "Still"
            cues.append({**frame, "reference": f"{prefix} — {frame['description']}"})
            continue
        label = f"{timestamp(ms)} — {frame['description']}"
        if not windows:
            cues.append({**frame, "reference": f"Original asset {label}"})
        for delivery_id, rows in windows.items():
            for s in rows:
                if s["segment_start_ms"] <= ms < s["segment_end_ms"]:
                    start, end = next(pair for pair in intervals[delivery_id] if pair[0] <= ms < pair[1])
                    cues.append({**frame, "segment": s, "window_ms": [start, end],
                                 "reference": f"{delivery_id} {timestamp(start)}–{timestamp(end)}, "
                                              f"frame {label} ({s['segment_report_id']})"})
    copy = ad.get("ad_copy") or ""
    return {"verified": frames is not None, "cues": cues, "language": language(copy),
            "copy": copy, "cta": ad.get("cta"), "has_media": bool(ad.get("media_path")),
            "segments": segments, "expected_delivery_ids": sorted(set(expected_delivery_ids)),
            "playback_intervals": intervals}


def inspect_creatives(repository, evidence):
    by_ad = {a["ad_id"]: a for a in evidence["ads"]}
    cohorts = defaultdict(set)
    for row in evidence["deliveries"]:
        cohorts[row["scope_id"], row["ad_id"]].add(row["delivery_id"])
    frames, result = {}, {}
    for key, ids in cohorts.items():
        ad = by_ad[key[1]]
        if key[1] not in frames:
            frames[key[1]] = review_asset(repository, ad)
        segments = [s for s in evidence["segments"] if s["delivery_id"] in ids]
        result[key] = inspect_placement(ad, frames[key[1]], segments, ids)
    return result


def cue_with(media, tag):
    return next((c for c in media["cues"] if tag in c["tags"]), None)


def reference(media):
    parts = [f"Copy “{media['copy']}”", f"CTA “{media['cta']}”" if media["cta"] else "No CTA label"]
    if not media["has_media"]:
        parts.append("No attachment")
    elif not media["verified"]:
        parts.append("Attachment unverified")
    parts.extend(c["reference"] for c in media["cues"])
    return ". ".join(parts)
