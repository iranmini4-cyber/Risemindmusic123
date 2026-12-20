import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
os.environ["API_ID"] = os.environ.get("API_ID", "123456")
os.environ["API_HASH"] = os.environ.get("API_HASH", "a" * 32)
os.environ["BOT_USERNAME"] = "NavaMusicOfficialBot"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SPEC = importlib.util.spec_from_file_location(
    "nava_voicechat_companion_under_test",
    ROOT / "voicechat-bridge" / "main.py",
)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("Could not load the voice-chat companion module.")

companion = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = companion
SPEC.loader.exec_module(companion)


class PrivateQueueProtocolTests(unittest.TestCase):
    def setUp(self):
        companion.playback_queues.clear()
        companion.current_tracks.clear()
        companion.queue_locks.clear()

    def tearDown(self):
        companion.playback_queues.clear()
        companion.current_tracks.clear()
        companion.queue_locks.clear()

    def test_real_pytgcalls_client_is_constructed_with_kurigram(self):
        self.assertTrue(
            hasattr(companion.pyrogram_errors, "GroupcallForbidden")
        )
        self.assertTrue(
            hasattr(companion.pyrogram_errors, "GroupcallInvalid")
        )
        self.assertIsInstance(companion.calls, companion.PyTgCalls)

    def test_private_queue_marker_parses_group_and_queue_ids(self):
        self.assertEqual(
            companion.parse_private_queue_marker(
                "#NAVA_PLAY:-1001234567890:42\n🎵 Test track"
            ),
            (-1001234567890, 42),
        )

    def test_private_queue_marker_rejects_malformed_values(self):
        for caption in (
            "",
            "#NAVA_PLAY:group:42",
            "#NAVA_PLAY:-100123:zero",
            "#NAVA_PLAY:100123",
            "#NAVA_PLAY:-100123:-42",
        ):
            with self.subTest(caption=caption):
                self.assertIsNone(companion.parse_private_queue_marker(caption))

    def test_acknowledgement_retries_after_temporary_network_error(self):
        send_message = AsyncMock(side_effect=[OSError("temporary network error"), None])
        sleep = AsyncMock()

        with patch.object(companion.client, "send_message", send_message), patch.object(
            companion.asyncio, "sleep", sleep
        ):
            asyncio.run(
                companion.send_queue_ack_with_retry(
                    chat_id=-100123,
                    queue_id=7,
                    accepted=True,
                )
            )

        self.assertEqual(send_message.await_count, 2)
        send_message.assert_awaited_with(
            "navamusicofficialbot",
            "#NAVA_ACK:-100123:7",
        )
        sleep.assert_awaited_once_with(2)

    def test_announcement_failure_does_not_remove_accepted_audio_file(self):
        chat_id = -100123
        with tempfile.NamedTemporaryFile(prefix="nava-queue-", suffix=".mp3", delete=False) as handle:
            media_path = Path(handle.name)
            handle.write(b"test media bytes")

        item = {
            "kind": "file",
            "path": str(media_path),
            "title": "Test track",
            "artist": "Test artist",
        }
        send_message = AsyncMock(side_effect=RuntimeError("Telegram announcement failed"))
        start_next = AsyncMock(return_value=True)

        try:
            with patch.object(companion.client, "send_message", send_message), patch.object(
                companion, "start_next_track", start_next
            ):
                accepted = asyncio.run(companion.enqueue_item(chat_id, item))

            self.assertTrue(accepted)
            self.assertTrue(media_path.exists())
            self.assertIs(companion.playback_queues[chat_id][0], item)
            start_next.assert_awaited_once_with(chat_id)
        finally:
            media_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
