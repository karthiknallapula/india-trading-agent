"""SYN-3. Fixed synthetic walk-forward study with a single local holdout opening."""

import argparse
import json
import os
import re
import subprocess
from datetime import date
from hashlib import sha256
from pathlib import Path

from trading.data.storage import DATASET_ID, FrozenFeed
from trading.data.synthetic import SESSION, generate_session, run_name

from .events import canonical
from .multisession import Plan, _dated_session, _day, _new_root
from .replay import _paired_session
from .worlds import DAILY_GROSS, DAILY_NET_SIGN, RECIPE, WORLDS, _build, _check

STUDY = "studies/syn3.json"
PIN = "2ed74d33f627bc62162e7e9a290bb7d4fe9356b979b3db931129a5f6aafdee2c"
EXPORTS = {"spec.json", "report.json", "bars.json", "economic.jsonl", "recovery.jsonl"}


def _digest(raw):
    return sha256(raw).hexdigest()


def _preflight(repo):
    """Git runs only at the CLI boundary, before generating any study inputs."""

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    commit = git("rev-parse", "HEAD").decode().strip()
    raw = git("show", f"{commit}:{STUDY}")
    if (
        _digest(raw) != PIN
        or raw != (repo / STUDY).read_bytes()
        or git("status", "--porcelain", "--untracked-files=all")
    ):
        raise ValueError("Expected committed registration and clean checkout")
    return commit, raw


def _registration(raw):
    study = json.loads(raw)
    expected = dict(
        mode="SYNTHETIC_ONLY",
        recipe=RECIPE,
        strategy="paired-rsi-v1",
        capital="RESET_DAILY",
        selection="NONE",
        trading_authorized=False,
        daily_gross=DAILY_GROSS,
        daily_net_sign=DAILY_NET_SIGN,
    )
    # JSON comparison distinguishes false from 0 and integers from floats.
    if not isinstance(study, dict) or any(
        json.dumps(study.get(key), sort_keys=True) != json.dumps(value, sort_keys=True)
        for key, value in expected.items()
    ):
        raise ValueError("Registration does not match the synthetic controls")
    return study


def _freeze(commit, raw):
    if _digest(raw) != PIN:
        raise ValueError("Registration changed")
    study = _registration(raw)
    phases = [
        (phase, day) for phase in ("development", "validation", "holdout") for day in study[phase]
    ]
    dates = [day for _, day in phases]
    if dates != sorted(set(dates)) or any(
        not study[k] for k in ("development", "validation", "holdout")
    ):
        raise ValueError("Invalid chronological split")
    plan = Plan(commit=commit, seed=study["seed"], fees=study["fees"], sessions=len(phases))
    # Only calendar metadata is needed to freeze dated fee schedules.
    base = generate_session(plan.seed).sessions[-1]
    folds = []
    specs = {}
    for index, (phase, day) in enumerate(phases):
        session = _dated_session(base, date.fromisoformat(day))
        spec = _paired_session(session, plan.seed, commit, fees=plan.fees).run
        if (
            study["mode"] != plan.mode
            or study["capital"] != plan.capital
            or study["strategy"] != f"{spec.strategy.name}-{spec.strategy.version}"
        ):
            raise ValueError("Registration does not match replay")
        specs[day] = spec
        folds.append(
            dict(
                day=day,
                phase=phase,
                history=dates[:index],
                experiment=spec.experiment,
                spec=spec.model_dump(mode="json"),
            )
        )
    frozen = dict(
        mode=plan.mode, registration_sha256=PIN, commit=commit, folds=folds, worlds=dict(WORLDS)
    )
    return plan, specs, frozen


def _append(path, record):
    """One exclusive, durable file per event. A partial claim also consumes access."""
    raw = canonical(record)
    with path.open("xb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return _digest(raw)


def _require(path, record):
    raw = canonical(record)
    if path.is_symlink() or path.read_bytes() != raw:
        raise ValueError(f"Changed study evidence in {path.name}")
    return _digest(raw)


def _require_frozen(root, frozen):
    path = root / "00-frozen.json"
    if path.is_symlink():
        raise ValueError("Redirected frozen record")
    retained = path.read_bytes()
    if retained == canonical(frozen):
        return _digest(retained)

    # Only suggest switching revisions when the validation receipt binds these bytes.
    record = json.loads(retained)
    previous = record.get("commit") if isinstance(record, dict) else None
    ready_path = root / "01-validated.json"
    if (
        isinstance(previous, str)
        and re.fullmatch("[0-9a-f]{40}", previous)
        and previous != frozen["commit"]
        and not ready_path.is_symlink()
        and ready_path.is_file()
    ):
        ready = json.loads(ready_path.read_bytes())
        if isinstance(ready, dict) and ready.get("previous") == _digest(retained):
            raise ValueError(f"Registry was prepared at {previous}. Verify from that checkout.")
    raise ValueError("Changed study evidence in 00-frozen.json")


def _stage(root, plan, specs, folds, study, *, holdout):
    stop = len(folds) if holdout else sum(f["phase"] != "holdout" for f in folds)
    prefix = plan.model_copy(update={"sessions": stop})
    stage = "holdout" if holdout else "initial"
    records = {}
    for world, edge in WORLDS:
        manifest, datasets = _build(prefix, world, edge)
        folder = root / stage / world
        if holdout:
            prior = json.loads((root / "initial" / world / "world.json").read_bytes())["days"]
            if json.loads(manifest)["days"][: len(prior)] != prior:
                raise ValueError("Earlier observations changed")
        folder.mkdir(parents=True)
        (folder / "world.json").write_bytes(manifest)
        days = []
        for fold, data in zip(folds[:stop], datasets, strict=True):
            day = fold["day"]
            if data.sessions[-1].trade_date.isoformat() != day:
                raise ValueError("Unexpected replay date")
            if (fold["phase"] == "holdout") != holdout:
                continue
            row = _day(folder / day, data, prefix, expected_spec=specs[day])
            row.update(phase=fold["phase"], experiment=fold["experiment"])
            days.append(row)
        _check(
            world,
            dict(sessions=days),
            daily_gross=study["daily_gross"],
            daily_net_sign=study["daily_net_sign"],
        )
        records[world] = dict(world_sha256=_digest(manifest), sessions=days)
    return records


def _verify_input(day, seed, manifest):
    path = day / "input" / DATASET_ID / run_name(seed, SESSION)
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError("Redirected study input")
    if FrozenFeed(path).digest != manifest:
        raise ValueError("Study input manifest mismatch")


def _verify_stage(root, stage, folds, seed):
    raw = (root / stage / "results.json").read_bytes()
    results = json.loads(raw)
    if set(results) != dict(WORLDS).keys():
        raise ValueError("Missing control")
    for world, record in results.items():
        folder = root / stage / world
        if _digest((folder / "world.json").read_bytes()) != record["world_sha256"]:
            raise ValueError("World changed")
        for fold, row in zip(folds, record["sessions"], strict=True):
            if (
                any(row[k] != fold[k] for k in ("day", "phase", "experiment"))
                or set(row["sha256"]) != EXPORTS
            ):
                raise ValueError("Fold changed")
            _verify_input(folder / fold["day"], seed, row.get("manifest"))
            for name, digest in row["sha256"].items():
                if _digest((folder / fold["day"] / name).read_bytes()) != digest:
                    raise ValueError("Export changed")
            if row["sha256"]["spec.json"] != _digest(canonical(fold["spec"])):
                raise ValueError("Unexpected run specification")
    return _digest(raw)


def _run(root, commit, raw, action):
    plan, specs, frozen = _freeze(commit, raw)
    study = json.loads(raw)
    folds = frozen["folds"]
    initial = [f for f in folds if f["phase"] != "holdout"]
    reserved = folds[len(initial) :]
    if action == "prepare":
        _new_root(root)
        _append(root / "00-frozen.json", frozen)
        records = _stage(root, plan, specs, folds, study, holdout=False)
        _append(root / "initial/results.json", records)
    pin = _require_frozen(root, frozen)
    ready = dict(
        event="VALIDATED",
        previous=pin,
        mode=plan.mode,
        results=_verify_stage(root, "initial", initial, plan.seed),
    )
    if action == "prepare":
        _append(root / "01-validated.json", ready)
        return ready
    claim = dict(
        event="OPENED",
        previous=_require(root / "01-validated.json", ready),
        mode=plan.mode,
        registration_sha256=PIN,
        commit=commit,
    )
    if action == "open":
        # Never generate holdout observations until exclusive creation succeeds.
        if (root / "holdout").exists() or (root / "03-complete.json").exists():
            raise FileExistsError("Holdout already consumed")
        _append(root / "02-opened.json", claim)
        records = _stage(root, plan, specs, folds, study, holdout=True)
        _append(root / "holdout/results.json", records)
    elif action != "verify":
        raise ValueError("Unknown action")
    complete = dict(
        event="COMPLETE",
        previous=_require(root / "02-opened.json", claim),
        mode=plan.mode,
        results=_verify_stage(root, "holdout", reserved, plan.seed),
    )
    if action == "open":
        _append(root / "03-complete.json", complete)
    _require(root / "03-complete.json", complete)
    return complete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "open", "verify"))
    action = parser.parse_args().action
    repo = Path(__file__).resolve().parents[2]
    try:
        commit, raw = _preflight(repo)
        root = repo / "runs" / "syn3" / PIN
        if any(p.is_symlink() or p.is_junction() for p in (root, *root.parents)):
            raise ValueError("Redirected registry")
        result = _run(root, commit, raw, action)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"Study blocked. {exc}\n")
    print(canonical(result).decode(), end="")


if __name__ == "__main__":
    main()
