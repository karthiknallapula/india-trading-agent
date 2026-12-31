"""Exercise the complete fixed-fill report alongside the Linux export checks."""

import runpy
import sys
from pathlib import Path

import pytest

from trading.simulation.events import canonical


@pytest.mark.skipif(sys.platform != "linux", reason="Full export comparison on Linux")
def test_repeat_fee_stress(capsys):
    module = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "check_syn5.py"))
    result = module["check"]("a" * 40)
    assert result["identical_daily_exports"] == 30
    totals = result["net_by_variable_fee_multiplier"]
    assert set(totals) == {"W0", "W1", "W2"}
    assert totals["W0"]["0"] == 0 > totals["W0"]["1"]
    assert totals["W1"]["1"] > 0 > totals["W1"]["1.5"]
    assert totals["W2"]["0"] > 0 > totals["W2"]["1"]
    with capsys.disabled():
        print("SYN-5 synthetic fee stress", canonical(totals).decode().strip())
