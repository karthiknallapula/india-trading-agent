"""Stable JSON bytes for offline model and dataset identities."""

import json


def canonical_json(value: object) -> bytes:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return (encoded + "\n").encode()
