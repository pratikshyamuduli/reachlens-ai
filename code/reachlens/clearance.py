"""The synthetic newsletter inventory accepts plain copy and one call to action."""
from .creative_media import reference


def check_clearance(request, limit, media):
    if not limit or "text-only" not in limit["reason"].lower():
        return None
    ok = bool(media["verified"] and media["copy"] and media["cta"] and not media["has_media"])
    return {"cleared": ok, "requirement": limit["reason"], "source_id": limit["limit_id"],
            "reference": reference(media), "action": "Keep the approved text and CTA." if ok else "Hold for a text-only edit."}
