"""Opening the voice page: an app window of a Chromium browser, on the user's own computer only."""

import stat
import time

import pytest

from prism_voice.window import open_window

URL = "http://localhost:8790/t0ken/"
REMOTE_MARKS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "REMOTE_CONTAINERS", "CODESPACES")


def fake_browser(folder, name: str):
    record = folder / f"{name}.argv"
    script = folder / name
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {record}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return record


def wait_for(path, timeout_s: float = 3.0):
    deadline = time.monotonic() + timeout_s
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.read_text().split("\n") if path.exists() else None


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    """A Linux desktop session on the user's own computer, with a Chromium on the PATH."""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DISPLAY", ":0")
    for name in (*REMOTE_MARKS, "PRISM_VOICE_NO_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    return fake_browser(tmp_path, "chromium")


def test_a_chromium_browser_opens_the_page_as_a_small_app_window(desktop, tmp_path):
    profile = tmp_path / "browser"
    assert open_window(URL, profile, platform="linux") == "app window"
    argv = wait_for(desktop)
    assert f"--app={URL}" in argv and "--window-size=420,640" in argv
    # Its own profile: audio may play without a click, and the mic permission is kept.
    assert f"--user-data-dir={profile}" in argv
    assert "--autoplay-policy=no-user-gesture-required" in argv


@pytest.mark.parametrize("mark", REMOTE_MARKS)
def test_a_session_on_another_machine_opens_nothing(desktop, tmp_path, monkeypatch, mark):
    monkeypatch.setenv(mark, "1")
    assert open_window(URL, tmp_path / "browser", platform="linux") == "remote"
    assert wait_for(desktop, timeout_s=0.3) is None


def test_no_display_opens_nothing_and_says_so(desktop, tmp_path, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert open_window(URL, tmp_path / "browser", platform="linux") == "no display"
    assert wait_for(desktop, timeout_s=0.3) is None


def test_the_switch_turns_it_off(desktop, tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_VOICE_NO_WINDOW", "1")
    assert open_window(URL, tmp_path / "browser", platform="linux") == "off"
    assert wait_for(desktop, timeout_s=0.3) is None
