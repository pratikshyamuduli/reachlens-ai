"""Read a separate, immutable view of raw evidence, without the agent's repository or snapshot functions."""

from collections import defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from reachlens.creative_media import inspect_placement, reference, timestamp


def by(rows, key):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    return grouped


def placement(row):
    return row["scope_id"], row["ad_id"]


def latest(rows, fields, cutoff, effective=False):
    winners = {}
    for r in rows:
        if r["reported_on"] > cutoff or effective and r["effective_on"] > cutoff:
            continue
        key = tuple(r[f] for f in fields)
        rank = (r.get("effective_on", "") if effective else "", r["reported_on"])
        if key in winners and rank == winners[key][0] and winners[key][1] != r:
            raise ValueError("Ambiguous evidence versions")
        if key not in winners or rank > winners[key][0]:
            winners[key] = rank, r
    return [r for _, r in winners.values()]


class Sources:
    """Index once per run. Future rows are retained only to diagnose invalid references."""

    def __init__(self, dataset):
        self.root = Path(dataset).resolve()
        self.records = {}
        self.briefs = {}
        for path in (self.root / "campaign_briefs").glob("*.md"):
            body = path.read_text(encoding="utf8")
            match = re.search(r"Campaign ID\*\*\s+\x60(campaign_\d+)\x60", body)
            if match:
                if match[1] in self.briefs:
                    raise ValueError("Duplicate campaign brief")
                self.briefs[match[1]] = dict(campaign_id=match[1], source_id=path.relative_to(self.root).as_posix(), text=body)
        for name, field, key in (
                ("case_scopes", "scope_id", "case_id"), ("ads", "ad_id", "campaign_id"),
                ("delivery_report", "delivery_id", "scope_id"), ("outcome_reports", "report_id", "delivery_id"),
                ("secondary_reports", "report_id", "delivery_id"), ("ad_limits", "limit_id", "scope_id"),
                ("video_segment_metrics", "segment_report_id", "delivery_id"), ("ab_tests", None, "delivery_id")):
            path = self.root / (name + ".sqlite")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]
            if field:
                self.records.update((r[field], r) for r in rows)
            else:
                self.trials = by(rows, "comparison_id")
            setattr(self, name, by(rows, key))
        self.catalog = json.loads((Path(__file__).parents[1] / "reachlens/media_reviews.json").read_text(encoding="utf8"))

    def media(self, ad, segments, expected=()):
        names = [x.strip() for x in (ad.get("media_path") or "").splitlines() if x.strip()]
        cues = []
        for i, name in enumerate(names, 1):
            path = (self.root / name).resolve()
            if name not in self.catalog or not path.is_relative_to(self.root) or not path.is_file():
                raise ValueError("Unreviewed media")
            record = self.catalog[name]
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                    raise ValueError("Media digest mismatch")
            for cue in record["observations"]:
                cues.append(dict(cue, path=name, card=i, card_count=len(names)))
        # Reuse the presentation format, then verify every returned point against
        # original delivery intervals, independently of its printed reference.
        result = inspect_placement(ad, cues, segments, expected)
        for item in result["cues"]:
            if "timestamp_ms" in item and segments:
                s = item["segment"]
                if s not in segments or not s["segment_start_ms"] <= item["timestamp_ms"] < s["segment_end_ms"]:
                    raise ValueError("Frame outside playback")
        return result


class Evidence:
    def __init__(self, db, request):
        self.db, self.request = db, request
        cutoff = request.as_of
        self.brief = db.briefs[request.campaign_id]
        self.ads = {a["ad_id"]: a for a in db.ads[request.campaign_id]}
        self.scopes = {s["scope_id"]: s for s in db.case_scopes[request.case_id]}
        self.deliveries = {d["delivery_id"]: d for s in self.scopes for d in db.delivery_report[s]
                           if d["delivery_date"] <= cutoff}
        self.groups = defaultdict(list)
        for d in self.deliveries.values():
            self.groups[placement(d)].append(d)
        self.limits = {placement(lim): lim for lim in latest(
            (row for s in self.scopes for row in db.ad_limits[s]), ("scope_id", "ad_id"), cutoff, True)}
        self.segments = latest((r for did in self.deliveries for r in db.video_segment_metrics[did]),
                               ("delivery_id", "segment_start_ms", "segment_end_ms"), cutoff)
        active = {r["comparison_id"] for did in self.deliveries for r in db.ab_tests[did] if r["reported_on"] <= cutoff}
        self.tests = {cid: [r for r in db.trials[cid] if r["reported_on"] <= cutoff] for cid in active}
        self.arms = [r for rows in self.tests.values() for r in rows]
        self.outcomes, self.secondary, self.rejections = {}, {}, []
        ids = set(self.deliveries) | {r["delivery_id"] for r in self.arms}
        for did in ids:
            accepted = []
            for row in db.outcome_reports[did]:
                if row["reported_on"] > cutoff or row["event"] != request.success_event or row["stage"] != "outcome":
                    continue
                description = (row.get("measurement_definition") or "").strip().lower()
                if description.startswith(("operational dashboard export.", "dashboard placeholder.",
                                           "provisional browser-session completions.", "session denominator for this dashboard.")):
                    if did in self.deliveries:
                        self.rejections.append(row["report_id"])
                    continue
                accepted.append(row)
            for row in latest(accepted, ("event",), cutoff):
                self.outcomes[did] = row
            for row in latest(db.secondary_reports[did], ("metric",), cutoff):
                self.secondary[did, row["metric"]] = row
        self.media = {}
        for key, deliveries in self.groups.items():
            ids = {d["delivery_id"] for d in deliveries}
            segments = [s for s in self.segments if s["delivery_id"] in ids]
            self.media[key] = db.media(self.ads[key[1]], sorted(segments, key=lambda x: (
                x["delivery_id"], x["segment_start_ms"], x["segment_end_ms"])), ids)

    def secondary_ids(self):
        metrics = {self.request.secondary_metric}
        if "require zero live-mode misroutes" in self.request.question.lower():
            metrics.add("live_mode_misrouting_rate")
        return {r["report_id"] for (d, m), r in self.secondary.items() if d in self.deliveries and m in metrics}

    def peer(self, info, check):
        """Resolve the named extract separately from a named peer's actual creative."""
        q = self.request.question
        named = re.search(r"\bdelivery_\d+\b", q)
        peers = [a for a in self.ads.values() if a["ad_source"] == "peer" and a["brand"].lower() in q.lower()]
        if not named and not peers:
            check(not info, "unexpected_reference")
            return set()
        if not info:
            check(False, "missing_reference")
            return set()
        did = info["reference_delivery_id"]
        row = self.db.records[did]
        scope = self.db.records[row["scope_id"]]
        ad = self.ads[info["creative_ad_id"]]
        check((not named or named[0] == did) and row["delivery_date"] <= self.request.as_of
              and scope["case_id"] in (None, self.request.case_id) and row["ad_id"] in self.ads
              and (not peers or ad in peers), "wrong_reference")
        allowed = {did, row["scope_id"], ad["ad_id"]}
        from reachlens.creative_media import reference
        media = self.db.media(ad, [])
        check(reference(media) == info["creative_reference"], "peer_creative")
        allowed.update(c["path"] for c in media["cues"])
        reports = [r for r in self.db.outcome_reports[did] if r["reported_on"] <= self.request.as_of]
        allowed.update(r["report_id"] for r in reports if r["stage"] == "outcome")
        for field in ("client_rates", "reference_rates"):
            for rate in info[field]:
                r = self.db.records[rate["report_id"]]
                delivery = self.db.records[rate["delivery_id"]]
                count, imps = r["count"], delivery["impressions"]
                pct = (round(count * 100 / imps, 4) if r["event"] in ("outbound_click", "engagement_interaction")
                       and count is not None and imps else None)
                client = field == "client_rates"
                check((delivery["delivery_id"] in self.deliveries and self.scopes[delivery["scope_id"]]["eligible"] == 1
                       if client else delivery["delivery_id"] == did) and r["delivery_id"] == delivery["delivery_id"]
                      and r["reported_on"] <= self.request.as_of and rate["event"] == r["event"]
                      and rate["definition"] == r["measurement_definition"] and rate["count"] == count
                      and rate["impressions"] == imps and rate["per_100_impressions"] == pct, "benchmark_counts")
                allowed.add(r["report_id"])
        if info["usable"]:
            a, b = info["client_rates"][0], info["reference_rates"][0]
            own = self.scopes[self.deliveries[a["delivery_id"]]["scope_id"]]
            check(row["ad_id"] == ad["ad_id"] and a["event"] == b["event"]
                  and a["definition"] == b["definition"] and all(
                      x["per_100_impressions"] is not None and x["status"] == "confirmed"
                      and (self.db.records[x["report_id"]].get("settles_on") or "") <= self.request.as_of
                      for x in (a, b))
                  and "partial" not in a["definition"].lower() and all(scope[k] == own[k] for k in (
                      "country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band")),
                  "incompatible_benchmark")
        return allowed

    def citation_details(self, result, peer):
        """Rebuild expected descriptions from source rows and checked report statuses."""
        req = self.request
        metrics = result["decision_metrics_json"]
        description = "Request objective, remaining budget, success event, secondary rule, and evidence cutoff."
        for field, note in (("economic_terms", "Signed contribution schedule including offer credits"),
                            ("uncertainty", "Fixed cohort, adjudicated count and worst-case authorization"),
                            ("forecast", "Signed booking and projection rules")):
            if any(field in m for m in metrics):
                description += f" {note}."
        details = {req.case_id: description, self.brief["source_id"]:
                   f"Shared qualifying outcome definition for {req.campaign_id}; request budget controls this decision."}
        for metric in metrics:
            key = metric["scope"]["scope_id"], metric["ad_variant_id"]
            media = self.media[key]
            details[key[0]] = "Exact case audience, market, channel, device, eligibility and shared scope cap."
            details[key[1]] = f"{media['language']} body copy “{media['copy']}”. CTA {media['cta'] or 'none'}."
            if key in self.limits:
                record = self.limits[key]
                details[record["limit_id"]] = record["reason"]
            for d in metric["delivery_metrics"]:
                did = d["delivery_id"]
                details[did] = "Historical spend and delivery cohort used in the metric denominator."
                audit = self.secondary.get((did, "live_mode_misrouting_rate"))
                if audit and "live_mode_audit" in metric:
                    details[audit["report_id"]] = "Separate zero-misroute check for this delivery."
                if did in self.outcomes:
                    details[self.outcomes[did]["report_id"]] = (
                        f"Selected {req.success_event} snapshot; status={d['outcome_status']}.")
                secondary = self.secondary.get((did, req.secondary_metric))
                if secondary:
                    details[secondary["report_id"]] = (
                        f"Selected {req.secondary_metric} counts/window; status={d['secondary_status']}.")
            for c in media["cues"]:
                point = c["reference"]
                self._append(details, c["path"], "Locally inspected original. " + point)
                if "segment" in c:
                    seg = c["segment"]
                    self._append(details, seg["segment_report_id"],
                                 f"{point}. Segment {timestamp(seg['segment_start_ms'])}–{timestamp(seg['segment_end_ms'])}, "
                                 f"{seg['cta_clicks']} CTA clicks from {seg['playbacks_at_start']} playbacks at segment start.")
        for cid in self.tests:
            details[cid] = "Recorded arm assignments, varied elements, and held-fixed design; findings use both visible arms."
        if peer:
            did = peer["reference_delivery_id"]
            delivery = self.db.records[did]
            owner = self.ads[delivery["ad_id"]]
            scope = self.db.records[delivery["scope_id"]]
            ad = self.ads[peer["creative_ad_id"]]
            media = self.db.media(ad, [])
            details[ad["ad_id"]] = f"{ad['brand']} creative. {reference(media)}"
            for cue in media["cues"]:
                self._append(details, cue["path"], cue["reference"])
            details[did] = f"Reference extract for {owner['brand']} {owner['ad_id']}, {delivery['impressions']} impressions."
            details[scope["scope_id"]] = f"Reference population in {scope['region']}, {scope['audience']}."
            for rate in peer["reference_rates"] + peer["client_rates"]:
                row = self.db.records[rate["report_id"]]
                details[row["report_id"]] = f"{row['count']} {row['event']}. {row['measurement_definition']}"
            for row in self.db.outcome_reports[did]:
                if row["reported_on"] <= req.as_of and row["stage"] == "outcome":
                    details[row["report_id"]] = f"Reference goal {row['event']}. {row['measurement_definition'] or ''}"
        return details

    @staticmethod
    def _append(details, key, part):
        previous = details.get(key, "")
        if part not in previous:
            details[key] = (previous + " " + part).strip()

    def verify(self, result, check):
        trace = result["retrieval_trace"]
        req = self.request
        check(bool(self.scopes and self.groups), "no_scope_evidence")
        check(trace["brief"] == self.brief, "wrong_brief")
        for name, expected, field in (
                ("scopes", self.scopes.values(), "scope_id"), ("creative_catalog", self.ads.values(), "ad_id"),
                ("active_ad_limits", self.limits.values(), "limit_id"), ("deliveries", self.deliveries.values(), "delivery_id"),
                ("video_segments", self.segments, "segment_report_id")):
            check(sorted(trace[name], key=lambda r: r[field]) == sorted(expected, key=lambda r: r[field]), name)
        check(sorted(trace["comparison_records"], key=str_key) == sorted(self.arms, key=str_key), "comparison_records")
        outcomes = {r["report_id"] for d, r in self.outcomes.items() if d in self.deliveries}
        secondary = self.secondary_ids()
        for name, expected in (("selected_outcome_report_ids", outcomes), ("selected_secondary_report_ids", secondary)):
            check(sorted(trace[name]) == sorted(expected), name)
        check(sorted(r["source_id"] for r in trace["rejected_outcome_reports"]) == sorted(self.rejections),
              "rejected_series")
        review = trace["creative_review"]
        observed = {placement(m): m for m in review["placements"]}
        check(len(observed) == len(review["placements"]) and observed == {
            k: dict(m, scope_id=k[0], ad_id=k[1]) for k, m in self.media.items()}, "creative_trace")
        required = {req.case_id, self.brief["source_id"], *self.deliveries, *outcomes, *secondary, *self.tests}
        for key, media in self.media.items():
            required.update(key)
            if key in self.limits:
                required.add(self.limits[key]["limit_id"])
            required.update(c["path"] for c in media["cues"])
            required.update(c["segment"]["segment_report_id"] for c in media["cues"] if "segment" in c)
        required.update(self.peer(review.get("benchmark"), check))
        refs = {r["source_id"]: r["detail"] for r in result["evidence_refs_json"]}
        check(len(refs) == len(result["evidence_refs_json"]) and all(v.strip() for v in refs.values()), "empty_duplicate_ref")
        expected = self.citation_details(result, review.get("benchmark"))
        for ref in required & refs.keys():
            check(refs[ref] == expected.get(ref), "citation_detail " + ref)
        for ref in sorted(required - refs.keys()):
            check(False, "missing_citation " + ref)
        for ref in refs:
            record = self.db.records.get(ref, {})
            if any(record.get(k, "") > req.as_of for k in ("reported_on", "effective_on", "delivery_date")):
                check(False, "future_evidence " + ref)
            elif ref not in required:
                check(False, "unrelated_citation " + ref)
        for key, media in self.media.items():
            detail = refs.get(key[1], "")
            check(media["copy"] in detail and (not media["cta"] or media["cta"] in detail),
                  "unsupported_copy_citation " + key[1])
            for cue in media["cues"]:
                if "segment" in cue:
                    sid = cue["segment"]["segment_report_id"]
                    check(cue["reference"] in refs.get(sid, "") or any(
                        c.get("segment") == cue["segment"] and c["reference"] in refs.get(sid, "")
                        for c in media["cues"]), "segment_citation " + sid)
        return refs


def str_key(row):
    return row["comparison_id"], row["arm_id"], row["delivery_id"]
