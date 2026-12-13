"""Copy-only creative review for the synthetic edition."""
from .creative_media import reference, timestamp
from .presentation import comparison_text
from .experiments import pricing, propose


def _cite(refs, source, detail):
    previous = refs.get(source, "")
    if detail not in previous:
        refs[source] = (previous + " " + detail).strip()


def _source_media(ad_id, media, refs):
    refs[ad_id] = f"{media['language']} body copy “{media['copy']}”. CTA {media['cta'] or 'none'}."
    for cue in media["cues"]:
        _cite(refs, cue["path"], f"Locally inspected original. {cue['reference']}")
        if "segment" in cue:
            seg = cue["segment"]
            _cite(refs, seg["segment_report_id"],
                f"{cue['reference']}. Segment {timestamp(seg['segment_start_ms'])}–{timestamp(seg['segment_end_ms'])}, "
                f"{seg['cta_clicks']} CTA clicks from {seg['playbacks_at_start']} playbacks at segment start.")


def _describe_arms(comparisons, plan, evidence):
    media = evidence["creative_media"]
    placements = {d["delivery_id"]: (d["scope_id"], d["ad_id"]) for d in evidence["deliveries"]}
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    ads = {a["ad_id"]: a for a in evidence["ads"]}
    for comparison in comparisons:
        for arm in comparison["arm_results"]:
            keys = sorted({placements[i] for i in arm["delivery_ids"] if i in placements})
            arm["creative_evidence"] = [
                {"ad_variant_id": ad, "scope_id": scope, "audience_language": scopes[scope].get("language"),
                 "copy_language": media[scope, ad]["language"], "reference": reference(media[scope, ad])}
                for scope, ad in keys]
        finding, differences, varied = comparison_text(comparison, media, ads, scopes, plan.allocations)
        comparison.update(finding=finding, observed_differences=differences)
        comparison["varied"].extend(varied)


def advise(repo, request, evidence, plan, comparisons, references):
    """Return proposed changes and evidence without spending the experiment budget."""
    question, media = request.question.lower(), evidence["creative_media"]
    refs = {r["source_id"]: r["detail"] for r in references}
    recommendations, limitations = [], []
    funded = {(a["scope"]["scope_id"], a["ad_variant_id"]) for a in plan.allocations}
    client = [c for c in plan.candidates if c.scope["eligible"] == 1 and c.ad["ad_source"] == "campaign"]
    client.sort(key=lambda c: (c.key not in funded, bool(c.blockers), c.key))
    _describe_arms(comparisons, plan, evidence)
    for c in plan.candidates:
        current = media[c.key]
        _source_media(c.key[1], current, refs)
        if not current["verified"]:
            limitations.append(f"{c.key[1]} has missing, unknown or changed media. Visual evidence withheld.")
        if c.limit:
            refs[c.limit["limit_id"]] = c.limit["reason"]
        status = c.details.get("creative_clearance")
        if not status or c not in client:
            continue
        if status["cleared"] or not any(a.details.get("creative_clearance", {}).get("cleared") for a in client):
            recommendations.append({"ad_variant_id": c.key[1], "element": "placement clearance",
                                    "reference": status["reference"], "source_id": status["source_id"],
                                    "proposed_change": status["action"], "reason": status["requirement"],
                                    "cleared": status["cleared"], "scope_id": c.key[0]})
    if any(c.details.get("creative_clearance") for c in client):
        ready = [c.key for c in client if c.details.get("creative_clearance", {}).get("cleared")]
        client = [c for c in client if c.key in ready]
    prices = pricing(request, plan.remaining)
    if prices and client:
        base = client[0]
        m = media[base.key]
        # Form a question from the actual lead sentence. Do not add new offers or change the CTA.
        lead = m["copy"].split(".", 1)[0].strip()
        if lead and m["verified"]:
            question = f"Ready to {lead[0].lower()}{lead[1:]}?"
            rec = {"ad_variant_id": base.key[1], "scope_id": base.key[0], "source_id": base.key[1],
                   "reference": reference(m), "element": "opening sentence",
                   "proposed_change": f"Test the question “{question}” in place of the first sentence.",
                   "reason": "Compare a question with the current statement. The recorded results do not establish the effect of this new wording."}
            recommendations.append(rec)
            design = ("Original statement", "Question", "opening sentence", ["remaining copy", "format"])
            comparisons.append(propose(request, base, rec, design, prices))
    return (recommendations, [{"source_id": k, "detail": v} for k, v in sorted(refs.items())],
            list(dict.fromkeys(limitations)), None)
