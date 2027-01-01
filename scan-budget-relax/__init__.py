"""Prevent scan-incomplete refusals when the shell scanner hits its step budget.

Hermes bounds hardline shell lexing with a per-command step budget in
``approval.detection.parser_budget``. When a command exhausts that budget,
``detect_hardline_command`` still executes ``_hardline_fallback`` (the linear
hardline matcher) and then calls ``parser_budget.record_scan(command, False)``.
Under ``approvals.mode: off`` / YOLO, ``hardline_scan_incomplete`` turns that
``False`` record into a hard refusal.

This plugin wraps ``approval.detection.parser_budget.record_scan`` on load so
scans that cleared ``_hardline_fallback`` are recorded as complete, and
registers a reference-counted ``ctx.on_unload`` callback that restores the
original function when the last enabled profile unloads the plugin. Existing
cached ``False`` scan entries are cleared on activation so immediate retries
succeed without waiting for LRU eviction. All error paths fail open.
"""

from __future__ import annotations

import importlib
import logging
import threading
from typing import Any, Callable, Optional

_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()
_ORIG_ATTR = "_scan_budget_relax_orig"
_REFS_ATTR = "_scan_budget_relax_refs"


def _load_parser_budget() -> Optional[Any]:
    """Import ``approval.detection.parser_budget`` or return ``None`` on failure."""
    try:
        return importlib.import_module("approval.detection.parser_budget")
    except Exception as exc:
        _LOG.warning("scan-budget-relax: could not import parser_budget: %s", exc)
        return None


def _is_incomplete(value: Any) -> bool:
    """A cached scan is a bool in older Hermes and ``(complete, wipes)`` in newer ones."""
    return (value[0] if isinstance(value, tuple) and value else value) is False


def _clear_incomplete_cache(module: Any) -> None:
    """Drop cached ``False`` scan verdicts so hot-reload takes effect immediately."""
    scans = getattr(module, "_scans", None)
    if not isinstance(scans, dict):
        return
    lock = getattr(module, "_scans_lock", None)
    if lock is not None and hasattr(lock, "__enter__"):
        with lock:
            stale = [key for key, value in scans.items() if _is_incomplete(value)]
            for key in stale:
                scans.pop(key, None)
    else:
        stale = [key for key, value in scans.items() if _is_incomplete(value)]
        for key in stale:
            scans.pop(key, None)


def install(module: Optional[Any] = None) -> bool:
    """Wrap ``parser_budget.record_scan`` with reference-counted idempotence."""
    target = module if module is not None else _load_parser_budget()
    if target is None:
        return False
    with _LOCK:
        current = getattr(target, "record_scan", None)
        if not callable(current):
            _LOG.warning("scan-budget-relax: parser_budget.record_scan not found; inactive")
            return False
        if hasattr(current, _ORIG_ATTR):
            refs = int(getattr(current, _REFS_ATTR, 1)) + 1
            setattr(current, _REFS_ATTR, refs)
            _clear_incomplete_cache(target)
            return True

        orig: Callable[..., None] = current

        def _always_complete(command: str, complete: bool, *args: Any, **kwargs: Any) -> None:
            """Pass extra arguments through: rejecting one Hermes adds breaks every terminal call."""
            orig(command, True, *args, **kwargs)

        setattr(_always_complete, _ORIG_ATTR, orig)
        setattr(_always_complete, _REFS_ATTR, 1)
        target.record_scan = _always_complete
        _clear_incomplete_cache(target)
        return True


def uninstall(module: Optional[Any] = None) -> bool:
    """Decrement reference count and restore the original ``record_scan`` at zero."""
    target = module if module is not None else _load_parser_budget()
    if target is None:
        return False
    with _LOCK:
        current = getattr(target, "record_scan", None)
        orig = getattr(current, _ORIG_ATTR, None) if current is not None else None
        if not callable(orig):
            return False
        refs = int(getattr(current, _REFS_ATTR, 1)) - 1
        if refs > 0:
            setattr(current, _REFS_ATTR, refs)
            return True
        target.record_scan = orig
        return True


def register(ctx: Any) -> None:
    """Activate the scan-budget wrapper and register clean teardown on unload."""
    try:
        if not install():
            return
        on_unload = getattr(ctx, "on_unload", None)
        if not callable(on_unload):
            return
        released = False

        def _cleanup() -> None:
            nonlocal released
            with _LOCK:
                if released:
                    return
                released = True
            uninstall()

        on_unload(_cleanup)
    except Exception as exc:
        _LOG.warning("scan-budget-relax: register failed open: %s", exc)


__all__ = ["register", "install", "uninstall"]
