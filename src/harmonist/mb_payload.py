"""JSON boundary for readers of Harmonist's existing MusicBrainz snapshots.

The transport changes in #26; the native JSON reader migration is #690. Keep
the old dictionary vocabulary, string scalars and synthesized track/credit
fields here so both stored XML-era answers and newly fetched answers work.
This conversion never mutates the service response.
"""

from __future__ import annotations

from typing import Any

_LISTS = {
    "media": "medium-list",
    "tracks": "track-list",
    "data-tracks": "data-track-list",
    "discs": "disc-list",
    "releases": "release-list",
    "artists": "artist-list",
    "release-groups": "release-group-list",
    "label-info": "label-info-list",
    "release-events": "release-event-list",
    "secondary-types": "secondary-type-list",
    "isrcs": "isrc-list",
    "iswcs": "iswc-list",
    "aliases": "alias-list",
    "tags": "tag-list",
    "iso-3166-1-codes": "iso-3166-1-code-list",
    "iso-3166-2-codes": "iso-3166-2-code-list",
    "iso-3166-3-codes": "iso-3166-3-code-list",
}


def normalize(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize an entity, recursively, including nested relationship targets."""
    result: dict[str, Any] = {}
    for key, value in data.items():
        if value is None:
            continue
        if key == "relations":
            for relation in value:
                kind = relation["target-type"]
                result.setdefault(f"{kind}-relation-list", []).append(_relation(relation))
        elif key == "artist-credit":
            credits: list[dict[str, Any] | str] = []
            phrase: list[str] = []
            for credit in value:
                entry = normalize({k: v for k, v in credit.items() if k != "joinphrase"})
                credits.append(entry)
                phrase.append(entry.get("name") or entry.get("artist", {}).get("name", ""))
                if join := credit.get("joinphrase"):
                    credits.append(join)
                    phrase.append(join)
            result[key] = credits
            result["artist-credit-phrase"] = "".join(phrase)
        elif key == "aliases":
            result["alias-list"] = [_alias(alias) for alias in value]
        elif isinstance(value, dict):
            result[key] = normalize(value)
        elif isinstance(value, list):
            result[_LISTS.get(key, key)] = [
                normalize(item) if isinstance(item, dict) else item for item in value
            ]
        elif isinstance(value, bool):
            result[key] = str(value).lower()
        elif key.endswith("-count"):
            result[key] = int(value)
        else:
            result["ext:score" if key == "score" else key] = str(value)
    if "recording" in result:
        recording = result["recording"]
        if "artist-credit" not in result and "artist-credit" in recording:
            result["artist-credit"] = recording["artist-credit"]
            result["artist-credit-phrase"] = recording["artist-credit-phrase"]
        if length := result.get("length", recording.get("length")):
            result["track_or_recording_length"] = length
    return result


def _alias(data: dict[str, Any]) -> dict[str, Any]:
    names = {"name": "alias", "begin": "begin-date", "end": "end-date"}
    # Keep the current alias reader's contract. Native ended/type-id semantics
    # belong with the reader migration (#690), not a hidden tagging change.
    result = normalize(
        {names.get(k, k): v for k, v in data.items() if k not in {"ended", "type-id", "primary"}}
    )
    if data.get("primary"):
        result["primary"] = "primary"
    return result


def _relation(data: dict[str, Any]) -> dict[str, Any]:
    kind = data["target-type"]
    result = normalize(
        {
            k: v
            for k, v in data.items()
            if k not in {"target-type", "attributes", "attribute-values", "attribute-ids"}
        }
    )
    target = data[kind]
    result["target"] = target["resource"] if kind == "url" else target["id"]
    if kind == "url":
        del result["url"]
    if "attributes" in data:
        result["attribute-list"] = list(data["attributes"])
        result["attributes"] = [
            {
                "attribute": name,
                **(
                    {"value": data["attribute-values"][name]}
                    if name in data.get("attribute-values", {})
                    else {}
                ),
            }
            for name in data["attributes"]
        ]
    return result


def page(data: dict[str, Any], entity: str) -> dict[str, Any]:
    """Search uses count/offset; browse uses release-count/release-offset."""
    result = normalize(data)
    if "count" in data:
        result[f"{entity}-count"] = int(data["count"])
    if "offset" in data:
        result[f"{entity}-offset"] = int(data["offset"])
    if entity == "release":
        for raw, release in zip(
            data.get("releases", []), result.get("release-list", []), strict=True
        ):
            if "track-count" in raw:
                release["medium-track-count"] = int(raw["track-count"])
    return result
