"""A stdout pipe whose reader has gone: printing on a worker thread raised
BrokenPipeError and ended the thread (the conflict build after an install)."""
from __future__ import annotations

import os
import sys
import threading

from Utils.stderr_capture import _QuietStream, install_quiet_stdout


def _dead_pipe():
    read, write = os.pipe()
    os.close(read)
    return os.fdopen(write, "w", buffering=1)


def test_print_to_a_pipe_nobody_reads_does_not_raise(monkeypatch):
    dead = _dead_pipe()
    monkeypatch.setattr(sys, "stdout", dead)
    assert install_quiet_stdout()
    errors = []

    def worker():
        try:
            for _ in range(3):
                print("[plugin-diag] build gen=1", flush=True)
            errors.append(None)
        except Exception as exc:        # the thread must get past its prints
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert errors == [None]
    try:
        dead.close()
    except OSError:
        pass


def test_a_working_stdout_still_gets_everything(capsys):
    quiet = _QuietStream(sys.stdout)
    quiet.write("hello\n")
    quiet.flush()
    assert capsys.readouterr().out == "hello\n"
    assert quiet.encoding == sys.stdout.encoding       # the rest is the real stream's


def test_installed_once(monkeypatch):
    monkeypatch.setattr(sys, "stdout", _QuietStream(sys.__stdout__))
    assert not install_quiet_stdout()


def test_only_the_window_gets_it():
    # cli.py's output is its result: a lost one must still fail there.
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "src"
    assert "install_quiet_stdout()" in (src / "run_qt.py").read_text()
    assert "install_quiet_stdout" not in (src / "app_bootstrap.py").read_text()
    assert "install_quiet_stdout" not in (src / "cli.py").read_text()
