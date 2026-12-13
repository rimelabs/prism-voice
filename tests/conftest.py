import asyncio
import shutil
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from fakes import FakePage, FakePlugin, FakePrism
from rimelabs_sdk import Rime
from rimelabs_sdk.realtime import _client as realtime_client

from prism_voice.call import CallSettings, Desk, VoiceCall
from prism_voice.eventlog import EventLog


@dataclass
class Call:
    connections: list[FakePrism]  # One per Prism conversation the call opened, oldest first.
    page: FakePage
    plugin: FakePlugin
    desk: Desk
    log_path: Path

    @property
    def prism(self) -> FakePrism:
        """The latest conversation."""
        return self.connections[-1]


def call_settings(tmp_path, **overrides) -> CallSettings:
    values = dict(prism_url="ws://localhost/v1/realtime", log_dir=tmp_path / "logs",
                  answer_by_s=20.0, transcript_wait_s=0.5, quiet_s=0.05, follow_on_s=0.2)
    values.update(overrides)
    return CallSettings(**values)


@asynccontextmanager
async def running_call(monkeypatch, tmp_path, clock=None, before_call=(), **overrides):
    """A Desk and one VoiceCall, with Prism, the page and the plugin faked on their wires. Each
    Prism conversation the call opens is a new FakePrism. clock, if given, is the Desk's;
    before_call are plugin events the Desk gets before the page connects."""
    connections: list[FakePrism] = []
    opened = asyncio.Event()

    async def connect(endpoint, **kwargs):
        connections.append(FakePrism())
        opened.set()
        return connections[-1]

    monkeypatch.setattr(realtime_client, "connect", connect)
    settings = call_settings(tmp_path, **overrides)
    plugin = FakePlugin()
    page = FakePage()
    log = EventLog(settings.log_dir, "test")
    desk = Desk(settings, plugin, log, **({"clock": clock} if clock else {}))
    for event in before_call:
        desk.on_plugin_event(event)
    async with Rime(api_key="local") as rime:
        call = VoiceCall(settings, desk, page, rime, log)
        runner = asyncio.create_task(call.run())
        try:
            await opened.wait()
            await connections[0].next_sent("session.update")
            await page.wait_for(lambda m: m.get("type") == "status" and m.get("state") == "listening")
            yield Call(connections, page, plugin, desk, log.path)
        finally:
            page.close()
            async with asyncio.timeout(5):
                await runner
            await desk.close()
            log.close()


@pytest.fixture(autouse=True)
def own_handover_folder(monkeypatch):
    """Each test's bridges meet in a folder of their own, never in the user's runtime folder,
    where a real /prism session may hold the voice. Short: a Unix socket path has a limit."""
    folder = tempfile.mkdtemp(prefix="pv-", dir="/tmp")
    monkeypatch.setenv("PRISM_VOICE_RUNTIME_DIR", folder)
    yield Path(folder)
    shutil.rmtree(folder, ignore_errors=True)
