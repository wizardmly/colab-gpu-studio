"""Compute orchestration, independent of the Atelier application."""

from contextlib import closing, nullcontext

TERMINAL_STATES = {"completed", "failed", "cancelled"}


def managed(adapter):
    return closing(adapter) if callable(getattr(adapter, "close", None)) else nullcontext(adapter)
