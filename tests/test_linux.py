"""Linux support: Chrome discovery, the focused-window guard on X11, and the bubblewrap test runner."""

import os
import shutil
import subprocess
import sys
import time

import pytest

from home_agent import config
from home_agent.desktop import SECRET_WINDOW
from home_agent.supervisor import write_test_runner


def test_chrome_path_follows_the_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/chromium" if n == "chromium" else None)
    assert config.default_chrome_path() == "/usr/bin/chromium" and config.keystore_name() == "system keyring"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert config.default_chrome_path().startswith("/Applications/") and config.keystore_name() == "Keychain"


def test_secret_windows_on_linux():
    for front in ("keepassxc|Passwords.kdbx - KeePassXC", "seahorse|Passwords and Keys",
                  "xed|.env (~/.home-agent) - Xed", "Seahorse|Login"):
        assert SECRET_WINDOW.search(front), front
    for front in ("google-chrome|Flights - Google Chrome", "nemo|Home", "Desktop|"):
        assert not SECRET_WINDOW.search(front), front


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("Xvfb"), reason="needs Linux with Xvfb")
def test_focused_window_is_read_over_x11(monkeypatch, tmp_path):
    from Xlib import X, Xatom, display

    from home_agent.desktop import front_window_linux

    xvfb = subprocess.Popen(["Xvfb", ":97", "-screen", "0", "800x600x24"], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        monkeypatch.setenv("DISPLAY", ":97")
        (tmp_path / "xauth").write_bytes(b"")
        monkeypatch.setenv("XAUTHORITY", str(tmp_path / "xauth"))
        for _ in range(50):
            try:
                d = display.Display(":97")
                break
            except Exception:
                time.sleep(0.1)
        assert front_window_linux() == ""  # no window manager information: unknown -> screenshots are refused
        root = d.screen().root
        win = root.create_window(0, 0, 200, 100, 0, X.CopyFromParent)
        win.set_wm_class("keepassxc", "KeePassXC")
        win.change_property(d.intern_atom("_NET_WM_NAME"), d.intern_atom("UTF8_STRING"), 8, "Passwords.kdbx – KeePassXC".encode())
        win.map()
        active = d.intern_atom("_NET_ACTIVE_WINDOW")
        root.change_property(active, Xatom.WINDOW, 32, [win.id])
        d.sync()
        front = front_window_linux()
        assert front == "KeePassXC|Passwords.kdbx – KeePassXC" and SECRET_WINDOW.search(front)
        root.change_property(active, Xatom.WINDOW, 32, [0])
        d.sync()
        assert front_window_linux() == "Desktop|"
        d.close()
    finally:
        xvfb.terminate()


def test_linux_test_runner_uses_bubblewrap(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/bwrap" if n == "bwrap" else None)
    runner = tmp_path / "run-tests"
    assert write_test_runner(runner, "/venv/bin/python") == "bwrap"
    text = runner.read_text()
    assert "bwrap --die-with-parent --ro-bind / /" in text and "--unshare-net" in text and "env -i" in text
    assert f"'{os.path.expanduser('~')}/.home-agent'" in text and "--tmpfs $d" in text
    assert subprocess.run(["sh", "-n", str(runner)]).returncode == 0  # valid shell
    monkeypatch.setattr(shutil, "which", lambda n: None)
    assert write_test_runner(runner, "/venv/bin/python") == "" and "bwrap" not in runner.read_text()
