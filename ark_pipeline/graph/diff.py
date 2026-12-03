"""Staleness explanations and build diffs (identity note §1.8, §3 point 8).

Both are structural comparisons of stored key preimages, so "why did this
rerun" names the setting, module, dependency version or input responsible.
"""

from __future__ import annotations

from typing import Any


def _changed(wanted: dict[str, Any], recorded: dict[str, Any], label: str) -> list[str]:
    reasons = []
    for name in sorted(set(wanted) | set(recorded)):
        if name not in recorded:
            reasons.append(f"{label} added: {name}")
        elif name not in wanted:
            reasons.append(f"{label} removed: {name}")
        elif wanted[name] != recorded[name]:
            reasons.append(f"{label} changed: {name}")
    return reasons


def explain(wanted: dict[str, Any], recorded: dict[str, Any]) -> list[str]:
    """Why `wanted` misses a record made from `recorded`."""
    reasons = []
    if wanted["identity_schema"] != recorded["identity_schema"]:
        reasons.append(f"identity schema {recorded['identity_schema']} → {wanted['identity_schema']}")
    reasons += _changed(wanted["code"], recorded["code"], "module")
    for field in ("python", "machine"):
        if wanted["env"][field] != recorded["env"][field]:
            reasons.append(f"{field}: {recorded['env'][field]} → {wanted['env'][field]}")
    for name in sorted(set(wanted["env"]["dists"]) | set(recorded["env"]["dists"])):
        before, after = recorded["env"]["dists"].get(name), wanted["env"]["dists"].get(name)
        if before != after:
            reasons.append(f"dependency {name}: {before} → {after}")
    for name in sorted(set(wanted["params"]) | set(recorded["params"])):
        before, after = recorded["params"].get(name), wanted["params"].get(name)
        if before != after:
            # Whole-file settings of wrapped stages are large; name them only.
            short = all(isinstance(value, (str, int, float, bool, type(None))) for value in (before, after))
            reasons.append(f"setting {name}: {before!r} → {after!r}" if short else f"setting changed: {name}")
    reasons += _changed(wanted["inputs"], recorded["inputs"], "input")
    if wanted.get("unit") != recorded.get("unit"):
        reasons.append("unit differs")
    return reasons


def _profile_seconds(record: dict[str, Any]) -> float | None:
    children = record.get("profile", {}).get("children", [])
    return children[0].get("wall_seconds") if children else None


def diff_manifests(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two builds: which stages changed key and why, and which bytes moved.

    A changed key with an unchanged content hash is early cutoff working: the
    request differed and the bytes did not, so nothing downstream moved.
    """
    old = {record["stage"]: record for record in before.get("records", [])}
    new = {record["stage"]: record for record in after.get("records", [])}
    stages = []
    for name in [*new, *[name for name in old if name not in new]]:
        if name not in old or name not in new:
            stages.append({"stage": name, "change": "added" if name in new else "removed"})
            continue
        a, b = old[name], new[name]
        files_before = {path: sha for path, sha, _ in a["files"]}
        files_after = {path: sha for path, sha, _ in b["files"]}
        entry: dict[str, Any] = {
            "stage": name,
            "change": ("unchanged" if a["key"] == b["key"] else
                       "key-only" if a["content_hash"] == b["content_hash"] else "content"),
            "reasons": explain(b["preimage"], a["preimage"]) if a["key"] != b["key"] else [],
            "files_added": sorted(set(files_after) - set(files_before)),
            "files_removed": sorted(set(files_before) - set(files_after)),
            "files_changed": sorted(path for path in set(files_before) & set(files_after)
                                    if files_before[path] != files_after[path]),
            "counts_before": a.get("counts", {}), "counts_after": b.get("counts", {}),
            "seconds_before": _profile_seconds(a), "seconds_after": _profile_seconds(b),
            "licence_class_before": a.get("licence_class"), "licence_class_after": b.get("licence_class"),
        }
        if a["key"] == b["key"] and a["content_hash"] != b["content_hash"]:
            entry["change"] = "determinism-failure"
        stages.append(entry)
    return {"before": before["build"], "after": after["build"],
            "comparable_hosts": before.get("host") == after.get("host"),
            "external_inputs_changed": sorted(
                name for name in set(before.get("external_inputs", {})) | set(after.get("external_inputs", {}))
                if before.get("external_inputs", {}).get(name) != after.get("external_inputs", {}).get(name)),
            "stages": stages,
            "equal": all(stage["change"] in ("unchanged", "key-only") for stage in stages)}


def render(diff: dict[str, Any]) -> str:
    lines = [f"Build diff: {diff['before']} → {diff['after']}",
             "Outputs equal." if diff["equal"] else "Outputs differ."]
    if not diff["comparable_hosts"]:
        lines.append("Hosts differ: timings are not comparable.")
    for stage in diff["stages"]:
        lines.append(f"- {stage['stage']}: {stage['change']}")
        for reason in stage.get("reasons", []):
            lines.append(f"    because {reason}")
        for label in ("files_added", "files_removed", "files_changed"):
            for path in stage.get(label, [])[:20]:
                lines.append(f"    {label.removeprefix('files_')}: {path}")
            if len(stage.get(label, [])) > 20:
                lines.append(f"    … and {len(stage[label]) - 20} more {label.removeprefix('files_')}")
    return "\n".join(lines)
