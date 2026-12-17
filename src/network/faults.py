"""Opt-in network fault injection for MiniVoting peer HTTP transport (Issue #15).

STRICTLY DISABLED BY DEFAULT (`enabled=False`):
- Normal validator runs never drop, delay, duplicate, or partition messages unless
  an explicit FaultInjector with `enabled=True` is configured for tests or experiments.
- Supports deterministic seeded PRNG for reproducible fault scenarios:
  - Packet drop (`drop_rate`)
  - Latency delay + jitter (`delay_ms`, `delay_jitter_ms`)
  - Message duplication (`duplicate_rate`, outbound POST messages)
  - Network partitions (`partitions`, e.g. 2-2 split for T20 or 3-1 split & heal for T21)
  - Directed link blocks (`blocked_links`)
"""

from __future__ import annotations

import json
import math
import os
import random
import threading
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

FaultBlockReason = Literal["FAULT_PARTITIONED", "FAULT_DROPPED"]

FAULT_CONFIG_ENV_VAR = "MINIVOTING_FAULT_CONFIG"

_ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "drop_rate",
        "delay_ms",
        "delay_jitter_ms",
        "duplicate_rate",
        "partitions",
        "blocked_links",
        "actions",
        "seed",
    }
)


def _validate_rate(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"Fault config '{name}' must be a finite number in [0.0, 1.0].")
    val = float(value)
    if not math.isfinite(val) or not (0.0 <= val <= 1.0):
        raise ValueError(f"Fault config '{name}' must be in [0.0, 1.0], got {value!r}.")
    return val


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Fault config '{name}' must be a non-negative integer.")
    if value < 0:
        raise ValueError(f"Fault config '{name}' must be >= 0, got {value!r}.")
    return value


def _normalize_partitions(
    groups: Sequence[Collection[str]],
) -> tuple[frozenset[str], ...]:
    normalized: list[frozenset[str]] = []
    for group in groups:
        if isinstance(group, str) or not isinstance(group, Collection):
            raise ValueError("Each partition group must be a collection of node IDs.")
        members = frozenset(str(member).strip() for member in group if str(member).strip())
        if not members:
            raise ValueError("Partition groups must not be empty.")
        normalized.append(members)
    return tuple(normalized)


def _normalize_blocked_links(
    links: Collection[tuple[str, str]] | Sequence[Sequence[str]],
) -> frozenset[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    for pair in links:
        if isinstance(pair, str) or len(pair) != 2:
            raise ValueError("Each blocked link must be a (src_node_id, dst_node_id) pair.")
        src, dst = str(pair[0]).strip(), str(pair[1]).strip()
        if not src or not dst:
            raise ValueError("Blocked link node IDs must be non-empty strings.")
        result.add((src, dst))
    return frozenset(result)


@dataclass(frozen=True)
class FaultConfig:
    """Validated fault injection configuration (strictly disabled by default)."""

    enabled: bool = False
    drop_rate: float = 0.0
    delay_ms: int = 0
    delay_jitter_ms: int = 0
    duplicate_rate: float = 0.0
    partitions: tuple[frozenset[str], ...] = ()
    blocked_links: frozenset[tuple[str, str]] = frozenset()
    actions: frozenset[str] | None = None
    seed: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("Fault config 'enabled' must be a boolean.")
        object.__setattr__(self, "drop_rate", _validate_rate(self.drop_rate, "drop_rate"))
        object.__setattr__(
            self, "duplicate_rate", _validate_rate(self.duplicate_rate, "duplicate_rate")
        )
        object.__setattr__(self, "delay_ms", _validate_non_negative_int(self.delay_ms, "delay_ms"))
        object.__setattr__(
            self,
            "delay_jitter_ms",
            _validate_non_negative_int(self.delay_jitter_ms, "delay_jitter_ms"),
        )
        if self.seed is not None and (
            isinstance(self.seed, bool) or not isinstance(self.seed, int)
        ):
            raise ValueError("Fault config 'seed' must be an integer or None.")
        if self.actions is not None:
            if isinstance(self.actions, str) or not isinstance(self.actions, Collection):
                raise ValueError("Fault config 'actions' must be a collection of action names.")
            cleaned = frozenset(str(a).strip() for a in self.actions if str(a).strip())
            object.__setattr__(self, "actions", cleaned)
        if self.partitions:
            object.__setattr__(self, "partitions", _normalize_partitions(self.partitions))
        if self.blocked_links:
            object.__setattr__(self, "blocked_links", _normalize_blocked_links(self.blocked_links))


@dataclass(frozen=True)
class FaultDecision:
    """Evaluated transport fault directive for a single outbound peer request."""

    blocked: bool = False
    reason: FaultBlockReason | None = None
    delay_s: float = 0.0
    duplicate: bool = False


@dataclass(frozen=True)
class FaultStats:
    """Thread-safe counters of evaluated and injected transport faults."""

    evaluated: int = 0
    allowed: int = 0
    partitioned: int = 0
    dropped: int = 0
    delayed: int = 0
    duplicated: int = 0


_NO_FAULT_DECISION = FaultDecision(blocked=False, reason=None, delay_s=0.0, duplicate=False)


class FaultInjector:
    """Thread-safe opt-in transport fault injector (OFF by default)."""

    def __init__(self, config: FaultConfig | None = None) -> None:
        self._lock = threading.RLock()
        self._config = config or FaultConfig(enabled=False)
        self._rng = random.Random(self._config.seed)
        self._evaluated = 0
        self._allowed = 0
        self._partitioned = 0
        self._dropped = 0
        self._delayed = 0
        self._duplicated = 0

    @property
    def is_enabled(self) -> bool:
        with self._lock:
            return self._config.enabled

    def snapshot_config(self) -> FaultConfig:
        with self._lock:
            return self._config

    def snapshot_stats(self) -> FaultStats:
        with self._lock:
            return FaultStats(
                evaluated=self._evaluated,
                allowed=self._allowed,
                partitioned=self._partitioned,
                dropped=self._dropped,
                delayed=self._delayed,
                duplicated=self._duplicated,
            )

    def reset_stats(self) -> None:
        with self._lock:
            self._evaluated = 0
            self._allowed = 0
            self._partitioned = 0
            self._dropped = 0
            self._delayed = 0
            self._duplicated = 0

    def set_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")
        with self._lock:
            self._config = replace(self._config, enabled=enabled)

    def set_partitions(
        self,
        groups: Sequence[Collection[str]],
        *,
        enable: bool = True,
    ) -> None:
        """Configure active network partition groups (e.g. 2-2 or 3-1 split)."""
        normalized = _normalize_partitions(groups)
        with self._lock:
            self._config = replace(
                self._config,
                partitions=normalized,
                enabled=True if (enable and normalized) else self._config.enabled,
            )

    def heal_partitions(self) -> None:
        """Remove all network partitions and directed link blocks."""
        with self._lock:
            self._config = replace(self._config, partitions=(), blocked_links=frozenset())

    def set_blocked_links(
        self,
        links: Collection[tuple[str, str]],
        *,
        enable: bool = True,
    ) -> None:
        """Configure directed (src, dst) peer links to block."""
        normalized = _normalize_blocked_links(links)
        with self._lock:
            self._config = replace(
                self._config,
                blocked_links=normalized,
                enabled=True if (enable and normalized) else self._config.enabled,
            )

    def update(
        self,
        *,
        enabled: bool | None = None,
        drop_rate: float | None = None,
        delay_ms: int | None = None,
        delay_jitter_ms: int | None = None,
        duplicate_rate: float | None = None,
        actions: Collection[str] | None = None,
        clear_actions: bool = False,
    ) -> None:
        """Atomically update fault parameters while preserving RNG continuity."""
        with self._lock:
            kwargs: dict[str, Any] = {}
            if enabled is not None:
                kwargs["enabled"] = enabled
            if drop_rate is not None:
                kwargs["drop_rate"] = drop_rate
            if delay_ms is not None:
                kwargs["delay_ms"] = delay_ms
            if delay_jitter_ms is not None:
                kwargs["delay_jitter_ms"] = delay_jitter_ms
            if duplicate_rate is not None:
                kwargs["duplicate_rate"] = duplicate_rate
            if clear_actions:
                kwargs["actions"] = None
            elif actions is not None:
                kwargs["actions"] = frozenset(actions)
            self._config = replace(self._config, **kwargs)

    def clear(self) -> None:
        """Disable fault injection and reset all active fault rules."""
        with self._lock:
            self._config = FaultConfig(enabled=False, seed=self._config.seed)

    def _is_link_partitioned_unlocked(self, src: str, dst: str) -> bool:
        cfg = self._config
        if (src, dst) in cfg.blocked_links:
            return True
        if not cfg.partitions:
            return False
        # When partition groups are configured, communication is allowed only
        # between peers sharing at least one partition group.
        return not any(src in group and dst in group for group in cfg.partitions)

    def is_partitioned(self, src: str, dst: str) -> bool:
        with self._lock:
            if not self._config.enabled:
                return False
            return self._is_link_partitioned_unlocked(src, dst)

    def evaluate(
        self,
        src: str,
        dst: str,
        action: str,
        *,
        allow_duplicate: bool = True,
    ) -> FaultDecision:
        """Evaluate fault rules for one outbound peer transport call."""
        with self._lock:
            cfg = self._config
            if not cfg.enabled:
                return _NO_FAULT_DECISION

            self._evaluated += 1

            # Partitions and blocked links always isolate peers across all actions.
            if self._is_link_partitioned_unlocked(src, dst):
                self._partitioned += 1
                return FaultDecision(blocked=True, reason="FAULT_PARTITIONED")

            # Action filter applies to probabilistic drop / delay / duplicate faults.
            if cfg.actions is not None and action not in cfg.actions:
                self._allowed += 1
                return _NO_FAULT_DECISION

            if cfg.drop_rate > 0.0 and (cfg.drop_rate >= 1.0 or self._rng.random() < cfg.drop_rate):
                self._dropped += 1
                return FaultDecision(blocked=True, reason="FAULT_DROPPED")

            delay_ms = cfg.delay_ms
            if cfg.delay_jitter_ms > 0:
                delay_ms = max(
                    0,
                    delay_ms + self._rng.randint(-cfg.delay_jitter_ms, cfg.delay_jitter_ms),
                )
            delay_s = delay_ms / 1000.0 if delay_ms > 0 else 0.0
            if delay_s > 0.0:
                self._delayed += 1

            duplicate = False
            if (
                allow_duplicate
                and cfg.duplicate_rate > 0.0
                and (cfg.duplicate_rate >= 1.0 or self._rng.random() < cfg.duplicate_rate)
            ):
                duplicate = True
                self._duplicated += 1

            self._allowed += 1
            return FaultDecision(
                blocked=False,
                reason=None,
                delay_s=delay_s,
                duplicate=duplicate,
            )


def load_fault_injector_from_env(
    environ: Mapping[str, str] | None = None,
) -> FaultInjector | None:
    """Load an opt-in FaultInjector from MINIVOTING_FAULT_CONFIG (None when unset/disabled).

    Accepts either an inline JSON object or a path to a JSON file. Default behavior
    is strictly OFF (`None`) whenever the variable is unset, blank, or `"enabled": false`.
    """
    env = os.environ if environ is None else environ
    raw = env.get(FAULT_CONFIG_ENV_VAR, "").strip()
    if not raw:
        return None

    if raw.startswith("{"):
        parsed = json.loads(raw)
    else:
        path = Path(raw).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"{FAULT_CONFIG_ENV_VAR} points to non-existent file: {path}")
        parsed = json.loads(path.read_text(encoding="utf-8"))

    if not isinstance(parsed, Mapping):
        raise ValueError(f"{FAULT_CONFIG_ENV_VAR} must contain a JSON object.")

    unknown = set(parsed.keys()) - _ALLOWED_CONFIG_KEYS
    if unknown:
        unknown_str = ", ".join(sorted(unknown))
        raise ValueError(f"Unknown key(s) in {FAULT_CONFIG_ENV_VAR}: {unknown_str}")

    enabled = parsed.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"{FAULT_CONFIG_ENV_VAR} 'enabled' must be a boolean.")
    if not enabled:
        return None

    partitions_raw = parsed.get("partitions", ())
    if isinstance(partitions_raw, str) or not isinstance(partitions_raw, Sequence):
        raise ValueError(f"{FAULT_CONFIG_ENV_VAR} 'partitions' must be a list of node-ID lists.")
    blocked_raw = parsed.get("blocked_links", ())
    if isinstance(blocked_raw, str) or not isinstance(blocked_raw, Sequence):
        raise ValueError(
            f"{FAULT_CONFIG_ENV_VAR} 'blocked_links' must be a list of [src, dst] pairs."
        )
    actions_raw = parsed.get("actions")
    actions = None
    if actions_raw is not None:
        if isinstance(actions_raw, str) or not isinstance(actions_raw, Sequence):
            raise ValueError(f"{FAULT_CONFIG_ENV_VAR} 'actions' must be a list of action names.")
        actions = frozenset(str(a) for a in actions_raw)

    cfg = FaultConfig(
        enabled=True,
        drop_rate=parsed.get("drop_rate", 0.0),
        delay_ms=parsed.get("delay_ms", 0),
        delay_jitter_ms=parsed.get("delay_jitter_ms", 0),
        duplicate_rate=parsed.get("duplicate_rate", 0.0),
        partitions=_normalize_partitions(partitions_raw),
        blocked_links=_normalize_blocked_links(blocked_raw),
        actions=actions,
        seed=parsed.get("seed"),
    )
    return FaultInjector(cfg)
