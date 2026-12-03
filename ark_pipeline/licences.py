"""Licence classes and the publication check (redesign §12, step 4).

Every registered source declares a `licence_class` and keeps its `licence`
text for attribution (`config/data_sources.toml`). Graph outputs inherit the
most restrictive class among their inputs (`graph.stage.most_restrictive`).

The check is a conservative engineering control for DATA_POLICY.md, not legal
advice. An output may leave the machine only when:

- its class is `open` (keep the sources' attribution);
- its class is `noncommercial` and the target is noncommercial; or
- a permission decision (`ark_pipeline.decisions`) names this exact output
  (stage and content hash) and this target.

An unknown class is never treated as open. Every route that publishes, exports
or copies a derived artifact outside the project must call `check_publication`
first. Private project storage is not publication.
"""

from __future__ import annotations

from typing import Any

# Ordered from least to most restrictive. Records store the name, not the rank.
LICENCE_CLASSES = ("open", "noncommercial", "restricted")


def validate_source_licence(source: dict[str, Any]) -> None:
    """A registered source must state its class and keep its licence text."""
    if source.get("licence_class") not in LICENCE_CLASSES:
        raise ValueError(f"Source {source.get('id')} needs licence_class, one of {', '.join(LICENCE_CLASSES)}")
    if not str(source.get("licence") or "").strip():
        raise ValueError(f"Source {source.get('id')} needs its licence text for attribution")


def check_publication(record: dict[str, Any], target: str, *, commercial: bool,
                      permissions: list[dict[str, Any]]) -> dict[str, Any]:
    """Decide whether one graph record may be published to `target`.

    `permissions` are active decisions of kind "permission". Returns
    {stage, content_hash, licence_class, allowed, basis} where basis names the
    rule or decision that allows it, or why it is refused.
    """
    stage, content, licence = record["stage"], record["content_hash"], record.get("licence_class")
    found = {"stage": stage, "content_hash": content, "licence_class": licence, "allowed": True}
    if licence == "open":
        return {**found, "basis": "open licence; keep attribution"}
    if licence == "noncommercial" and not commercial:
        return {**found, "basis": "noncommercial licence on a noncommercial target; pass the condition on"}
    for decision in permissions:
        scope = decision["scope"]
        if (scope.get("stage") == stage and scope.get("content_hash") == content
                and target in scope.get("targets", ())):
            return {**found, "basis": f"permission {decision['id']}"}
    reason = ("unknown licence class" if licence is None
              else "noncommercial licence on a commercial target" if licence == "noncommercial"
              else "restricted")
    return {**found, "allowed": False, "basis": f"{reason}; no permission covers this output and target"}
