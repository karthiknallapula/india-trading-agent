"""Local content-addressed files shared by private research tools."""

import hashlib
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

SUFFIXES = frozenset(
    {".ita-history", ".ita-instruments", ".ita-actions", ".ita-five", ".ita-proof"}
)


def directory(folder, *, create=False):
    if folder not in {
        "private-history",
        "private-instruments",
        "private-actions",
        "private-five",
        "private-approvals",
        "private-preparation",
    }:
        raise ValueError("Unknown private store")
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    root = base / "IndiaTradingAgent" / folder
    if not base.is_absolute() or base.drive.startswith("\\\\") or ".." in base.parts:
        raise ValueError("Unsafe archive root")
    for part in (root, *root.parents):
        if (
            part.is_symlink()
            or part.is_junction()
            or part.name.lower().startswith("onedrive")
            or (part / ".git").is_file()
            or (part / ".git" / "HEAD").is_file()
        ):
            raise ValueError("Unsafe archive location")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def publish(data, folder, suffix, limit):
    if suffix not in SUFFIXES:
        raise ValueError("Invalid suffix")
    if len(data) > limit:
        raise ValueError("Oversize capture")
    pin = hashlib.sha256(data).hexdigest()
    root = directory(folder, create=True)
    target = root / f"{pin}{suffix}"
    # Link a complete, flushed file without overwriting any existing version.
    with NamedTemporaryFile(dir=root, suffix=".ita-part", delete_on_close=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.close()
        try:
            os.link(tmp.name, target)
        except FileExistsError:
            if read(pin, folder, suffix, limit) != data:
                raise ValueError("Conflicting capture") from None
    return pin


def read(pin, folder, suffix, limit):
    if suffix not in SUFFIXES:
        raise ValueError("Invalid suffix")
    if not re.fullmatch("[a-f0-9]{64}", pin):
        raise ValueError("Invalid archive pin")
    path = directory(folder) / f"{pin}{suffix}"
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Invalid capture")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("Capture changed")
    return data
