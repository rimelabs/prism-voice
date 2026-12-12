"""Opens the voice window: a small app window of a Chromium browser, else a browser tab."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser

WINDOW_SIZE = "--window-size=420,640"
LINUX_BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                  "microsoft-edge", "brave-browser")
MAC_BROWSERS = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium")


def open_window(url: str, platform: str = sys.platform) -> str:
    """Opens url and says how: "app window", "browser tab", "no display" or "off"."""
    if os.environ.get("PRISM_VOICE_NO_WINDOW"):
        return "off"
    if platform.startswith("linux") and not (os.environ.get("DISPLAY")
                                             or os.environ.get("WAYLAND_DISPLAY")):
        return "no display"  # A remote box: the user opens the URL where their browser is.
    if platform == "darwin":
        for app in MAC_BROWSERS:
            if os.path.isdir(f"/Applications/{app}.app"):
                _detach(["open", "-na", app, "--args", f"--app={url}", WINDOW_SIZE])
                return "app window"
    else:
        for name in LINUX_BROWSERS:
            path = shutil.which(name)
            if path:
                _detach([path, f"--app={url}", WINDOW_SIZE])
                return "app window"
    return "browser tab" if webbrowser.open(url) else "no browser"


def _detach(argv: list[str]) -> None:
    # The browser outlives the bridge, and its output must never reach the bridge's stdout,
    # which carries only protocol lines.
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
