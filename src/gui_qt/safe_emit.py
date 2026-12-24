"""safe_emit — emit a Signal that may have lost its C++ owner.

Wizard views hand their bound Signals to daemon workers (and to portal
file-picker callbacks, which fire on a worker thread).  If the user closes
the tab while the worker is still running, the view is deleteLater()'d and a
later ``sig.emit(...)`` raises ``RuntimeError: Signal source has been
deleted`` — which, raised inside a worker's except handler, kills the whole
thread.  The views' ``_closing`` guards only protect the slot side; this
protects the emit side.  Late emits are simply dropped: the object they
would update no longer exists.

An emit that lands *while* Qt is destroying the view raises ``TypeError``
instead.  By then the view answers as its plain Qt base class, which doesn't
have the signal, so PySide looks up a method that isn't there and reports it
without a name ("`` only accepts 0 argument(s), 4 given!``").
"""

from __future__ import annotations

# How PySide words an emit on a half-destroyed object, for a signal with and
# without arguments. The signal's name is missing from both; an emit with the
# wrong arguments always names it, so that mistake is still raised.
_MID_DESTRUCTION = (
    " only accepts 0 argument(s)",
    "Unknown return type  used in call of meta function",
)


def safe_emit(sig, *args) -> None:
    """Emit *sig* with *args*, dropping the emit if the owning QObject has
    been deleted or is being deleted. Use for every emit that can fire after
    the view might have closed (worker threads, picker callbacks)."""
    try:
        sig.emit(*args)
    except RuntimeError:
        pass
    except TypeError as exc:
        if not str(exc).startswith(_MID_DESTRUCTION):
            raise
