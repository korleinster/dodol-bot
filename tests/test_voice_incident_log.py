import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from discord.errors import ConnectionClosed
from discord.voice_state import VoiceConnectionState

from src.cogs.tts import TTS, _ObservedVoiceState
from src.voice_incident_log import VoiceIncidentLog
from src import voice_incident_log as log_module


class VoiceIncidentFileTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = VoiceIncidentLog(3, self.temp.name)

    def events(self):
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]

    def test_schema_discards_arbitrary_input_and_records_unknown_close_code(self):
        self.log.record("boundary", guild_id=10, trigger="websocket_closed", close_code=555, status="disconnected", outcome="secret-message")
        event = self.events()[0]
        self.assertEqual(event["close_code"], None)
        self.assertNotIn("outcome", event)
        self.assertEqual(event["process_id"], log_module.PROCESS_ID)
        self.assertEqual(self.log.path.stat().st_mode & 0o777, 0o600)

    def test_age_size_and_repeated_events_prune(self):
        old = {"at_ms": int((time.time() - 15 * 86400) * 1000), "kind": "boundary"}
        self.log.path.write_text(json.dumps(old) + "\n")
        self.log.path.chmod(0o600)
        with patch.object(log_module, "MAX_BYTES", 1600):
            for _ in range(100):
                self.log.record("boundary", guild_id=10, trigger="websocket_timeout")
            self.assertLessEqual(self.log.path.stat().st_size, 1600)
        self.assertNotIn(old, self.events())

    def test_symlink_is_rejected_without_changing_target(self):
        destination = Path(self.temp.name) / "other"
        destination.write_text("untouched")
        self.log.path.symlink_to(destination)
        self.log.record("boundary", guild_id=10, trigger="websocket_timeout")
        self.assertEqual(destination.read_text(), "untouched")

    def test_existing_public_file_is_rejected(self):
        self.log.path.write_text("unchanged")
        self.log.path.chmod(0o644)
        self.log.record("boundary", guild_id=10)
        self.assertEqual(self.log.path.read_text(), "unchanged")

    def test_failure_does_not_raise(self):
        with patch("src.voice_incident_log.os.open", side_effect=PermissionError):
            self.log.record("boundary", guild_id=10)
            self.log.prune()


class VoiceBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_poll_captures_numeric_close_before_library_cleanup(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.dict(os.environ, {"BOT_RUNTIME_HEALTH_DIR": temp.name}):
            cog = TTS(SimpleNamespace(bot_number=3))
        client = SimpleNamespace(_intentional_disconnect=False, _note_voice_boundary=Mock())
        state = _ObservedVoiceState.__new__(_ObservedVoiceState)
        state.voice_client = client
        state._expecting_disconnect = False
        socket = SimpleNamespace(close_code=4014)
        ws = SimpleNamespace(poll_event=AsyncMock(side_effect=ConnectionClosed(socket, shard_id=None)))
        with patch.object(VoiceConnectionState, "_connect_websocket", new=AsyncMock(return_value=ws)):
            await state._connect_websocket(False)
        with self.assertRaises(ConnectionClosed):
            await ws.poll_event()
        client._note_voice_boundary.assert_called_once_with("websocket_closed", 4014)

        observed_client = object()
        cog._note_voice_boundary(10, "websocket_closed", 4014, observed_client)
        cog._note_voice_boundary(10, "external_voice_state", None, observed_client)
        incident_id = cog._begin_recorded_incident(10, "liveness_lost", "missing", None)
        events = [json.loads(line) for line in cog._incident_log.path.read_text().splitlines()]
        boundary = next(e for e in events if e["kind"] == "boundary")
        start = next(e for e in events if e["kind"] == "incident_start")
        self.assertEqual(start["boundary_id"], boundary["boundary_id"])
        self.assertEqual(start["close_code"], 4014)
        self.assertEqual(start["incident_id"], incident_id)
        self.assertLess(events.index(boundary), events.index(start))

    async def test_timeout_and_intentional_disconnect(self):
        client = SimpleNamespace(_intentional_disconnect=False, _note_voice_boundary=Mock())
        state = _ObservedVoiceState.__new__(_ObservedVoiceState)
        state.voice_client = client
        state._expecting_disconnect = False
        ws = SimpleNamespace(poll_event=AsyncMock(side_effect=asyncio.TimeoutError))
        with patch.object(VoiceConnectionState, "_connect_websocket", new=AsyncMock(return_value=ws)):
            await state._connect_websocket(False)
        with self.assertRaises(asyncio.TimeoutError):
            await ws.poll_event()
        client._note_voice_boundary.assert_called_once_with("websocket_timeout", None)
        client._intentional_disconnect = True
        with self.assertRaises(asyncio.TimeoutError):
            await ws.poll_event()
        client._note_voice_boundary.assert_called_once()


if __name__ == "__main__":
    unittest.main()
