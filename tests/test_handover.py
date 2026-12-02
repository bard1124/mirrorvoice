"""Windows, after a patch update: the app starts its own exe, which waits for it to exit before it
opens. 2026-12-02: with a hidden PowerShell doing the waiting and starting, the app closed after
every update and did not come back.

The tests marked windows run real processes on the Windows runner; the others check what is
started and in which order on any system.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mirrorvoice import patches, updater

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows processes")
SLEEP = "import time; time.sleep({})"


@pytest.fixture
def notes(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "UPDATES", tmp_path / "updates")
    return lambda: (tmp_path / "updates" / "update.log").read_text(encoding="utf-8")


def test_the_app_starts_its_own_exe_and_tells_it_whom_to_wait_for(monkeypatch, notes, tmp_path):
    started = []
    monkeypatch.setattr(updater, "IS_MAC", False)
    monkeypatch.setattr(updater, "IS_WIN", True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MirrorVoiceCLI.exe"))
    monkeypatch.setenv(patches.ENV, "0.8.46")
    monkeypatch.setattr(updater.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    updater._relaunch_after_exit()
    (cmd, kw), = started
    assert cmd == [str(tmp_path / "MirrorVoice.exe")]  # the window's exe itself: no PowerShell in between
    env = kw["env"]
    assert env[updater.AFTER_ENV] == str(os.getpid()) and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert patches.ENV not in env  # the new start decides for itself which patch it runs
    assert f"it waits for pid {os.getpid()}" in notes()

    def refuse(cmd, **kw):
        raise OSError("blocked")
    monkeypatch.setattr(updater.subprocess, "Popen", refuse)
    updater._relaunch_after_exit()  # (never an error on the way out: the patch is installed)
    assert "could not start" in notes() and "blocked" in notes()


def test_a_start_without_a_hand_over_waits_for_nothing(monkeypatch):
    monkeypatch.delenv(updater.AFTER_ENV, raising=False)
    monkeypatch.setattr(updater, "wait_for_exit", lambda *a: pytest.fail("nothing to wait for"))
    updater.take_over()
    monkeypatch.setattr(updater, "IS_WIN", False)
    monkeypatch.setenv(updater.AFTER_ENV, "4242")
    updater.take_over()  # (the variable on another system: ignored)
    assert updater.AFTER_ENV not in os.environ


def test_the_new_process_waits_for_the_old_one_then_stops_other_windows(monkeypatch, notes, tmp_path):
    calls = []
    monkeypatch.setattr(updater, "IS_WIN", True)
    monkeypatch.setattr(updater, "FROZEN", True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "MirrorVoice.exe"))
    monkeypatch.setenv(updater.AFTER_ENV, "4242")
    monkeypatch.setenv("PYINSTALLER_RESET_ENVIRONMENT", "1")

    def waited(pid, timeout):
        calls.append((pid, timeout))
        return "gone" if pid == 4242 else "stopped"
    monkeypatch.setattr(updater, "wait_for_exit", waited)
    monkeypatch.setattr(updater, "instances_of", lambda exe: calls.append(exe) or [4242, 77])
    updater.take_over()
    assert calls == [(4242, updater.HANDOVER_WAIT_S), tmp_path / "MirrorVoice.exe", (77, 0)]  # the old one first
    assert updater.AFTER_ENV not in os.environ and "PYINSTALLER_RESET_ENVIRONMENT" not in os.environ
    assert "pid 4242 gone" in notes() and "other windows stopped: [77]" in notes()

    monkeypatch.setenv(updater.AFTER_ENV, "4242")
    monkeypatch.setattr(updater, "wait_for_exit", lambda *a: (_ for _ in ()).throw(OSError("no access")))
    updater.take_over()  # whatever goes wrong: the app still opens
    assert "opening anyway" in notes()


def test_every_start_takes_over_before_it_tidies_up(monkeypatch):
    """The old process still runs out of its patch folder: wait for it before removing folders."""
    from mirrorvoice import __main__ as entry

    order = []
    monkeypatch.setattr(updater, "take_over", lambda: order.append("take_over"))
    monkeypatch.setattr(updater, "cleanup_downloads", lambda: order.append("downloads"))
    monkeypatch.setattr(patches, "cleanup", lambda: order.append("patches"))
    monkeypatch.setattr(sys, "argv", ["mirrorvoice", "devices"])
    monkeypatch.setattr(entry, "_cmd_devices", lambda args: order.append("command"))
    entry.main()
    assert order == ["take_over", "downloads", "patches", "command"]


@windows
def test_waiting_for_a_process_that_exits_and_ending_one_that_does_not():
    short = subprocess.Popen([sys.executable, "-c", SLEEP.format(1.5)])
    t0 = time.time()
    assert updater.wait_for_exit(short.pid, 20) == "gone" and 0.5 < time.time() - t0 < 15
    assert updater.wait_for_exit(short.pid, 1) == "gone"  # (already gone)
    stuck = subprocess.Popen([sys.executable, "-c", SLEEP.format(120)])
    try:
        t0 = time.time()
        assert updater.wait_for_exit(stuck.pid, 0.5) == "stopped" and time.time() - t0 < 15
        assert stuck.wait(timeout=10) is not None  # ended for good
    finally:
        stuck.kill()


@windows
def test_finding_the_other_processes_of_one_executable():
    other = subprocess.Popen([sys.executable, "-c", SLEEP.format(120)])
    try:
        time.sleep(0.5)
        found = updater.instances_of(Path(sys.executable))
        assert other.pid in found and os.getpid() not in found
        assert updater.instances_of(Path(sys.executable).with_name("no-such-app.exe")) == []
    finally:
        other.kill()


@windows
def test_a_successor_started_the_way_the_app_starts_it_opens_only_after_the_old_one_exits(tmp_path):
    """The whole hand-over with Python standing in for the app: the "old" process sleeps, the "new"
    one is started detached with the old one's id and writes down when it got past take_over."""
    marker, home = tmp_path / "opened.txt", tmp_path / "home"
    began = time.time()
    old = subprocess.Popen([sys.executable, "-c", SLEEP.format(3)])
    env = dict(os.environ, MIRRORVOICE_HOME=str(home), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    env[updater.AFTER_ENV] = str(old.pid)
    code = ("import time; from mirrorvoice import updater; updater.take_over(); "
            f"open(r'{marker}', 'w').write(str(time.time()))")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # as _start_successor
    subprocess.Popen([sys.executable, "-c", code], creationflags=flags, env=env, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    old.wait(timeout=30)
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.2)
    assert marker.exists(), "the successor never got past the hand-over"
    assert float(marker.read_text()) >= began + 2.5  # not before the old one (3 s of sleep) was gone
    log = (home / "updates" / "update.log").read_text(encoding="utf-8")
    assert f"handover: pid {old.pid} gone" in log
