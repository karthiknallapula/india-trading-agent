"""Compare complete synthetic stress reports from separate Python processes."""

import json
import os
import subprocess
import sys
from decimal import Decimal
from hashlib import sha256
from pathlib import Path


def test_repeat_fee_stress(capsys):
    command = [sys.executable, "-m", "tools.check_syn5", "--commit", "a" * 40]
    first, second = [
        subprocess.check_output(
            command,
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        for seed in ("17", "991")
    ]
    assert first == second
    result = json.loads(first)
    assert result["identical_daily_exports"] == 30
    assert result["controls"]["controls"] == "PASS"
    totals = result["net_by_variable_fee_multiplier"]
    assert set(totals) == {"W0", "W1", "W2"}
    assert Decimal(totals["W0"]["0"]) == 0 > Decimal(totals["W0"]["1"])
    assert Decimal(totals["W1"]["1"]) > 0 > Decimal(totals["W1"]["1.5"])
    assert Decimal(totals["W2"]["0"]) > 0 > Decimal(totals["W2"]["1"])
    with capsys.disabled():
        print("SYN-5 synthetic fee stress", json.dumps(totals, sort_keys=True))
        print("SYN-10 canonical report", sha256(first.replace(b"\r\n", b"\n")).hexdigest())
