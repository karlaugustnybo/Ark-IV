"""Route an entire request to one validated coverage dataset."""

from __future__ import annotations

import json
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import parse_qs

from backend.config import Settings, get_settings

# One profile per served dataset. `resident` and `with-passage` are IUCN range
# matrices with different seasonal semantics; `gbif` and `combined` are the
# occurrence membership views (`ark_pipeline.occurrences.membership`) built
# over the resident species dimension.
ProfileId = Literal["resident", "with-passage", "gbif", "combined"]
PROFILE_IDS: tuple[ProfileId, ...] = get_args(ProfileId)
LABELS = {"resident": "Default seasons", "with-passage": "Include passage",
          "gbif": "GBIF records", "combined": "IUCN + GBIF"}
MEMBERSHIP_SOURCES = {"resident": "iucn", "with-passage": "iucn", "gbif": "gbif", "combined": "combined"}
current_profile: ContextVar[str] = ContextVar("coverage_profile", default="resident")
current_settings: ContextVar[Settings | None] = ContextVar("coverage_settings", default=None)


class RequestSettings:
    """Keep existing handlers and their test seams while scoping paths per request."""

    def __getattr__(self, name):
        return getattr(current_settings.get() or get_settings(), name)


def load_profiles(default: Settings) -> dict[str, Settings]:
    path = default.coverage_profiles_path
    if path is None:
        return {"resident": default}
    from ark_pipeline.cli.map_serving import reject_benchmark_bundle, validate_config

    manifest = json.loads(path.read_text())
    if manifest.get("schema_version") != 1:
        raise ValueError("Unsupported coverage profile manifest")
    result = {}
    for key, record in manifest["profiles"].items():
        if key not in PROFILE_IDS:
            raise ValueError(f"Unknown coverage profile: {key}")
        config_path = Path(record["serving_config"])
        if not config_path.is_absolute():
            config_path = path.parent / config_path
        config = validate_config(config_path)
        if "EXPORT_DIR" not in config["environment"]:
            raise ValueError("Coverage profile requires matching serving exports")
        metadata = json.loads(Path(config["environment"]["MAP_METADATA_PATH"]).read_text())
        seasons = metadata.get("spatial_semantics", {}).get("seasonality")
        if key == "with-passage" and (not seasons or set(seasons) != {1, 2, 3, 4, 5}):
            raise ValueError(
                "Passage profile must be built with migration-inclusive spatial semantics"
            )
        if key != "with-passage" and set(seasons or []) != {1, 2, 3, 5}:
            raise ValueError(f"{key} profile must declare default seasonal semantics")
        if metadata.get("membership_source", "iucn") != MEMBERSHIP_SOURCES[key]:
            raise ValueError(f"{key} profile must serve {MEMBERSHIP_SOURCES[key]} membership")
        reject_benchmark_bundle(config_path, config)
        # Profile selection must encompass membership and score calculation,
        # not just the visible tile archive: each profile loads its own exports.
        values = default.model_dump()
        # Spatial analytics and source support must be configured for each
        # profile; inheriting the resident paths would mix seasonal populations.
        values.update(spatial_analysis_generation_path=None, membership_generation_path=None,
                      gap_metrics_generation_path=None)
        values.update({name.lower(): value for name, value in config["environment"].items()})
        result[key] = Settings(_env_file=None, **values)
    if "resident" not in result:
        raise ValueError("A resident coverage profile is required")
    if len({profile.export_dir for profile in result.values()}) != len(result):
        raise ValueError("Coverage profiles must use separate serving exports")
    return result


class CoverageProfileMiddleware:
    """Plain ASGI middleware; Litestar calls the class with the next app."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        query = parse_qs(
            scope.get("query_string", b"").decode("ascii", errors="replace"), keep_blank_values=True
        )
        selections = query.get("coverage_profile", ["resident"])
        key = selections[0]
        registry = getattr(scope["app"].state, "coverage_settings", {"resident": get_settings()})
        if len(selections) != 1 or key not in PROFILE_IDS or key not in registry:
            status = 409 if len(selections) == 1 and key in PROFILE_IDS else 400
            body = json.dumps(
                {
                    "detail": "This coverage profile has not been built and configured"
                    if status == 409
                    else "Unknown coverage profile"
                }
            ).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        profile_token = current_profile.set(key)
        settings_token = current_settings.set(registry[key])
        try:
            await self.app(scope, receive, send)
        finally:
            current_settings.reset(settings_token)
            current_profile.reset(profile_token)
