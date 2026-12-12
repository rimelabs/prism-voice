"""Opens the voice page: a small app window of a Chromium browser, on the user's own computer.

When Claude Code runs on another machine (SSH, VS Code Remote, a container, a codespace) a
window opened there would not be where the user is, so nothing opens: the band shows the link,
which the user opens through a forwarded port.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from collections.abc import Mapping
from pathlib import Path

WINDOW_SIZE = "--window-size=420,640"
LINUX_BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                  "microsoft-edge", "brave-browser")
MAC_BROWSERS = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium")
# Set in a session that runs on a machine other than the one the user sits at.
REMOTE_MARKS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "REMOTE_CONTAINERS", "CODESPACES")


def is_remote(environ: Mapping[str, str] = os.environ) -> bool:
    return any(environ.get(name) for name in REMOTE_MARKS)


def open_window(url: str, profile: Path, platform: str = sys.platform,
                environ: Mapping[str, str] = os.environ) -> str:
    """Opens url and says how: "app window", "browser tab", "remote", "no display", "off" or
    "no browser". The app window has a profile of its own (`profile`), so audio may play
    without a click and the mic permission is kept between sessions."""
    if environ.get("PRISM_VOICE_NO_WINDOW"):
        return "off"
    if is_remote(environ):
        return "remote"
    if platform.startswith("linux") and not (environ.get("DISPLAY")
                                             or environ.get("WAYLAND_DISPLAY")):
        return "no display"
    flags = [f"--app={url}", WINDOW_SIZE, f"--user-data-dir={profile}", "--no-first-run",
             "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required"]
    if platform == "darwin":
        for app in MAC_BROWSERS:
            if os.path.isdir(f"/Applications/{app}.app"):
                _detach(["open", "-na", app, "--args", *flags])
                return "app window"
    else:
        for name in LINUX_BROWSERS:
            path = shutil.which(name)
            if path:
                _detach([path, *flags])
                return "app window"
    return "browser tab" if webbrowser.open(url) else "no browser"


def _detach(argv: list[str]) -> None:
    # The browser outlives the bridge, and its output must never reach the bridge's stdout,
    # which carries only protocol lines.
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
