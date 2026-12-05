"""Post-action wait: return as soon as the screen stops changing, never later than before.

``fixed`` mode is the original ``time.sleep(max_s)``. ``stable`` mode sleeps ``min_s``,
then polls a cheap screen hash every ``interval_s`` and returns once two consecutive
hashes match. A poll is only started if, judging by the previous poll, it can finish
before ``max_s``; otherwise the rest of ``max_s`` is slept. On any probe failure the
rest of ``max_s`` is slept out too, so the worst case equals the fixed wait (a single
probe that hangs can overrun by at most ``PROBE_TIMEOUT_FLOOR_S``).

For app launches, a baseline foreground window is passed in: polls only count once
the focused window differs from that baseline (and is not ``null``), so the launcher
screen before the app appears cannot be mistaken for "stable".
"""
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

from utils.step_timing import now

# A probe that times out kills the persistent shell, so never give it a tiny timeout.
PROBE_TIMEOUT_FLOOR_S = 1.0


@dataclass(frozen=True)
class WaitConfig:
    mode: str = 'stable'
    min_s: float = 0.3
    max_s: float = 2.5
    interval_s: float = 0.25


def parse_wait_config(raw: Optional[Dict[str, Any]]) -> Tuple[WaitConfig, Optional[str]]:
    """Build a config from ``ep_config['post_action_wait']``.

    Invalid values return the fixed 2.5s wait plus an error message, never raise.
    """
    defaults = WaitConfig()
    if raw is None:
        return defaults, None
    try:
        if not isinstance(raw, dict):
            raise ValueError('post_action_wait must be a mapping')
        unknown = set(raw) - {'mode', 'min_s', 'max_s', 'interval_s'}
        if unknown:
            raise ValueError(f'unknown post_action_wait keys: {sorted(unknown)}')
        config = WaitConfig(
            mode=str(raw.get('mode', defaults.mode)),
            min_s=float(raw.get('min_s', defaults.min_s)),
            max_s=float(raw.get('max_s', defaults.max_s)),
            interval_s=float(raw.get('interval_s', defaults.interval_s)),
        )
        if config.mode not in ('stable', 'fixed'):
            raise ValueError(f'post_action_wait.mode must be stable or fixed, got {config.mode!r}')
        if not (0 <= config.min_s <= config.max_s) or config.interval_s <= 0:
            raise ValueError('post_action_wait needs 0 <= min_s <= max_s and interval_s > 0')
        return config, None
    except (TypeError, ValueError) as error:
        return WaitConfig(mode='fixed', max_s=defaults.max_s), str(error)


def wait_after_action(config: WaitConfig, screen_hash: Optional[Callable[..., Optional[str]]],
                      focus: Optional[Callable[..., Optional[str]]] = None,
                      focus_before: Optional[str] = None, launch: bool = False,
                      sleep: Optional[Callable[[float], None]] = None,
                      clock: Callable[[], float] = now) -> Dict[str, Any]:
    """Wait after an action. Returns ``{'reason': ..., 'polls': n}``.

    Reasons: ``fixed``, ``stable``, ``max`` (never settled), ``error`` (a probe failed or
    raised; the rest of ``max_s`` was slept), ``no_baseline`` (launch without a known
    foreground window; full ``max_s`` slept).
    """
    sleep = sleep or time.sleep
    start = clock()
    polls = 0

    def remaining() -> float:
        return config.max_s - (clock() - start)

    def sleep_out(reason: str) -> Dict[str, Any]:
        left = remaining()
        if left > 0:
            sleep(left)
        return {'reason': reason, 'polls': polls}

    if config.mode == 'fixed':
        sleep(config.max_s)
        return {'reason': 'fixed', 'polls': 0}
    try:
        if screen_hash is None:
            return sleep_out('error')
        if launch and (focus is None or not focus_before):
            return sleep_out('no_baseline')
        if config.min_s > 0:
            sleep(config.min_s)
        previous = None
        last_poll_s = 0.0
        last_poll_start = None
        while True:
            if last_poll_start is not None:
                gap = max(0.0, config.interval_s - (clock() - last_poll_start))
                if remaining() < gap + last_poll_s:
                    return sleep_out('max')
                if gap:
                    sleep(gap)
            elif remaining() <= 0:
                return sleep_out('max')
            poll_start = clock()
            window = None
            if launch:
                window = focus(timeout=max(PROBE_TIMEOUT_FLOOR_S, remaining()))
                if not isinstance(window, str) or not window:
                    return sleep_out('error')
            digest = screen_hash(timeout=max(PROBE_TIMEOUT_FLOOR_S, remaining()))
            last_poll_start = poll_start
            last_poll_s = clock() - poll_start
            polls += 1
            if not isinstance(digest, str) or not digest:
                return sleep_out('error')
            if launch and (window == focus_before or 'mCurrentFocus=null' in window):
                previous = None
                continue
            signature = (window, digest)
            if signature == previous:
                return {'reason': 'stable', 'polls': polls}
            previous = signature
    except Exception:
        return sleep_out('error')
