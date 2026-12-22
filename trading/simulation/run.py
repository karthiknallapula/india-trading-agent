"""Stable simulation identities. Preserve raw research digests for audit only."""

from datetime import datetime
from typing import Literal

from pydantic import model_validator

from trading.domain.common import Count, Identifier, Model, PositiveCount, Price, Sha256
from trading.research.identity import logical_key
from trading.research.scanner import ScanConfig
from trading.research.strategy import Candidate, NoSignal, StrategyState, StrategyVersion

from .clock import Clock


def h(tag, *fields):
    return logical_key("sim-v2." + tag, *fields)


class RunSpec(Model):
    scope: Identifier
    strategy: StrategyVersion
    screen: ScanConfig
    clock: Clock
    initial_cash: Price
    seed: Count
    risk_profile: Sha256
    fee_profile: Sha256
    venue_profile: Sha256
    calendar_policy: Identifier
    reference_policy: Identifier
    algorithm: Identifier
    ttl_us: PositiveCount
    reconcile_timeout_us: PositiveCount
    mode: Literal["SYNTHETIC_ONLY"] = "SYNTHETIC_ONLY"

    @model_validator(mode="after")
    def compatible(self):
        if not set(self.strategy.features) <= set(self.screen.specs):
            raise ValueError("Missing strategy feature")
        return self

    @property
    def projected(self):
        return self.strategy.model_dump(exclude={"source_commit"})

    @property
    def experiment(self):
        screen = self.screen.model_dump(exclude={"specs"})
        screen["specs"] = sorted(self.screen.specs, key=lambda f: f.key)
        return h(
            "experiment",
            self.scope,
            self.projected,
            self.algorithm,
            screen,
            self.risk_profile,
            self.calendar_policy,
            self.reference_policy,
            self.seed,
            self.clock,
            self.venue_profile,
            self.fee_profile,
            self.initial_cash,
            self.ttl_us,
            self.reconcile_timeout_us,
        )

    def project(
        self,
        result: Candidate | NoSignal,
        *,
        state: StrategyState,
        screen_key: str,
        session_id: str,
        snapshot_key: str | None,
    ):
        """Supply the actual snapshot consumed by evaluation, None for early vetoes."""
        cfg = self.strategy
        if isinstance(result, Candidate):
            c = Candidate.model_validate(result)
            if (cfg, state, screen_key, session_id, snapshot_key) != (
                c.strategy_version,
                c.state,
                c.screen_key,
                c.session_id,
                c.snapshot_key,
            ):
                raise ValueError("Candidate context mismatch")
            at, action = c.created_at, c.action
            ends = sorted({(f.spec.minutes, f.window_end) for f in c.evidence})
            signal = h(
                "signal",
                c.scope_id,
                c.session_id,
                c.instrument_id,
                self.projected,
                c.algorithm_version,
                action,
                ends,
            )
        else:
            r = NoSignal.model_validate(result)
            at, action = r.as_of, r.reason
            if (
                r.instrument_id != state.instrument_id
                or r.strategy_hash != cfg.digest
                or r.decision_key
                != logical_key(
                    "decision", screen_key, session_id, at, state, cfg, snapshot_key, action
                )
            ):
                raise ValueError("NoSignal context mismatch")
            signal = None
        return Keys(
            strategy_hash=h("strategy", self.projected),
            decision=h(
                "decision", screen_key, session_id, at, state, self.projected, snapshot_key, action
            ),
            signal=signal,
        )


class Keys(Model):
    strategy_hash: Sha256
    decision: Sha256
    signal: Sha256 | None


def fact_key(available_at: datetime, instrument: str, kind: str, start: datetime, revision: int):
    return h("fact", available_at, instrument, kind, start, revision)


def entry_id(experiment, signal):
    if not signal:
        raise ValueError("Missing signal")
    return h("entry", experiment, signal)


def child_id(parent, trade):
    return h("child", parent, trade)


def reduce_id(experiment, instrument, opening_trade, reason, attempt):
    return h("reduce", experiment, instrument, opening_trade, reason, attempt)


def cancel_id(target, attempt):
    return h("cancel", target, attempt)


def order_id(intent):
    return h("order", intent)


def trade_id(order, start):
    return h("trade", order, start)


def external_id(experiment, seq):
    return h("external", experiment, seq)


def client_ref(intent):
    return "S" + intent[:23].upper()
