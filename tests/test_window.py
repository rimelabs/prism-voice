"""Opening the voice window: an app window of a Chromium browser when there is one."""

import os
import stat
import time

from prism_voice.window import open_window

URL = "http://127.0.0.1:5000/t0ken/"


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


def test_a_chromium_browser_opens_the_page_as_a_small_app_window(tmp_path, monkeypatch):
    record = fake_browser(tmp_path, "chromium")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("PRISM_VOICE_NO_WINDOW", raising=False)
    assert open_window(URL, platform="linux") == "app window"
    argv = wait_for(record)
    assert f"--app={URL}" in argv and "--window-size=420,640" in argv


def test_no_display_opens_nothing_and_says_so(tmp_path, monkeypatch):
    fake_browser(tmp_path, "chromium")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert open_window(URL, platform="linux") == "no display"
    assert not (tmp_path / "chromium.argv").exists()


def test_the_switch_turns_it_off(tmp_path, monkeypatch):
    fake_browser(tmp_path, "chromium")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("PRISM_VOICE_NO_WINDOW", "1")
    assert open_window(URL, platform="linux") == "off"
    assert not os.path.exists(tmp_path / "chromium.argv")
