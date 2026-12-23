"""Exercise native Windows directory junctions and POSIX directory symlinks."""

import os
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading.data.storage import (
    DATASET_ID,
    FrozenFeed,
    _safe_path,
    load_dataset,
    manifest_digest,
    publish_dataset,
    query_as_of,
)
from trading.data.synthetic import generate_synthetic


@contextmanager
def directory_link(link: Path, target: Path):
    # Windows junction creation is mandatory on Windows, independent of symlink privileges.
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
        assert link.is_junction()
    else:
        link.symlink_to(target, target_is_directory=True)
        assert link.is_symlink()
    try:
        yield
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize("internal", [False, True])
def test_redirected_partition(tmp_path, internal):
    path = publish_dataset(tmp_path / "data files", generate_synthetic())
    partition = path / "normalized" / "interval_sec=60"
    target = (path if internal else tmp_path) / "real partitions"
    partition.rename(target)
    with directory_link(partition, target):
        for read in (
            load_dataset,
            FrozenFeed,
            lambda p: query_as_of(p, datetime(2026, 1, 9, tzinfo=UTC)),
        ):
            with pytest.raises(ValueError, match="Symlinks|junctions"):
                read(path)
    target.rename(partition)
    assert load_dataset(path)[0].candles


def test_redirected_dataset_root(tmp_path):
    path = publish_dataset(tmp_path, generate_synthetic())
    link = tmp_path / "dataset alias"
    with directory_link(link, path):
        for read in (manifest_digest, load_dataset, FrozenFeed):
            with pytest.raises(ValueError, match="Symlinks|junctions"):
                read(link)


@pytest.mark.parametrize("part", ["root", "parent", "version"])
def test_publish_refuses_directory_redirect(tmp_path, part):
    root = tmp_path / "publish"
    parent = root / DATASET_ID
    link = {"root": root, "parent": parent, "version": parent / "seed-42"}[part]
    link.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside"
    target.mkdir()
    with directory_link(link, target):
        with pytest.raises(ValueError, match="Symlinks|junctions"):
            publish_dataset(root, generate_synthetic())
    assert not list(target.iterdir())


def test_manifest_file_redirect(tmp_path):
    path = publish_dataset(tmp_path, generate_synthetic())
    manifest = path / "manifest.json"
    target = tmp_path / "manifest-copy.json"
    manifest.rename(target)
    try:
        manifest.symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("File symlink privilege unavailable")
        raise
    for read in (manifest_digest, load_dataset):
        with pytest.raises(ValueError, match="Symlinks"):
            read(path)


def test_strict_missing_and_escape(tmp_path):
    path = tmp_path / "dataset"
    path.mkdir()
    (tmp_path / "outside").write_bytes(b"fixture")
    for relative in ("missing/subfile", "../outside", "../dataset/../outside"):
        with pytest.raises(ValueError, match="missing|outside"):
            _safe_path(path, relative)
