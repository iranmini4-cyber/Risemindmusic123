import asyncio
from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import main


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_db_path = main.DB_PATH
        main.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        main.saved_queue_locks = {}
        main.init_db()

    def tearDown(self):
        main.DB_PATH = self.previous_db_path
        self.temp_dir.cleanup()

    def test_add_track_is_idempotent_and_updates_metadata(self):
        first_id = main.add_track("file-1", "unique-1", "First title", "Artist", 120, 10)
        second_id = main.add_track("file-2", "unique-1", "Updated title", "New artist", 130, 10)

        self.assertEqual(first_id, second_id)
        saved = main.track(first_id)
        self.assertEqual(saved["title"], "Updated title")
        self.assertEqual(saved["artist"], "New artist")
        self.assertEqual(saved["file_id"], "file-2")

    def test_search_is_case_insensitive(self):
        main.add_track("file-1", "unique-1", "Morning Song", "Example Artist")
        main.add_track("file-2", "unique-2", "Night Music", "Other Artist")

        results = main.find_tracks("morning")
        self.assertEqual([row["title"] for row in results], ["Morning Song"])

    def test_referral_only_accepts_existing_inviter(self):
        inviter = SimpleNamespace(id=101, username="inviter", first_name="Inviter")
        invited = SimpleNamespace(id=202, username="new_user", first_name="New user")
        main.register(inviter)
        main.register(invited, inviter=101)

        with main.db() as conn:
            row = conn.execute(
                "SELECT invited_by FROM users WHERE user_id=?", (202,)
            ).fetchone()
        self.assertEqual(row["invited_by"], 101)

    def test_invalid_referral_is_ignored(self):
        user = SimpleNamespace(id=303, username=None, first_name="Test")
        main.register(user, inviter=999999)
        with main.db() as conn:
            row = conn.execute(
                "SELECT invited_by FROM users WHERE user_id=?", (303,)
            ).fetchone()
        self.assertIsNone(row["invited_by"])

    def test_favorites_playlists_and_queue_persist(self):
        track_id = main.add_track("file-1", "unique-1", "Song")
        with main.db() as conn:
            conn.execute(
                "INSERT INTO favorites(user_id,track_id) VALUES(?,?)",
                (101, track_id),
            )
            cursor = conn.execute(
                "INSERT INTO playlists(user_id,name) VALUES(?,?)",
                (101, "Favorites"),
            )
            playlist_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",
                (playlist_id, track_id, 1),
            )
            conn.execute(
                "INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",
                (-100123, 101, track_id, 1),
            )

        with main.db() as conn:
            favorite_count = conn.execute(
                "SELECT COUNT(*) FROM favorites WHERE user_id=101"
            ).fetchone()[0]
            playlist_count = conn.execute(
                "SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id=?",
                (playlist_id,),
            ).fetchone()[0]
            queue_count = conn.execute(
                "SELECT COUNT(*) FROM group_queue WHERE chat_id=-100123"
            ).fetchone()[0]

        self.assertEqual(favorite_count, 1)
        self.assertEqual(playlist_count, 1)
        self.assertEqual(queue_count, 1)


    def test_group_queue_positions_are_unique_under_concurrent_adds(self):
        track_id = main.add_track("file-queue", "queue-concurrent", "Shared track")

        def enqueue(index):
            return main.enqueue_group_track(-100123, 700 + index, track_id)

        with ThreadPoolExecutor(max_workers=6) as pool:
            positions = list(pool.map(enqueue, range(12)))

        self.assertEqual(sorted(positions), list(range(1, 13)))
        with main.db() as conn:
            saved = conn.execute(
                "SELECT position FROM group_queue WHERE chat_id=? ORDER BY position",
                (-100123,),
            ).fetchall()
        self.assertEqual([row["position"] for row in saved], list(range(1, 13)))


    def test_companion_group_registry_is_idempotent(self):
        with main.db() as conn:
            conn.execute(
                "INSERT INTO voicechat_companion_groups(chat_id) VALUES(?)",
                (-100123,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO voicechat_companion_groups(chat_id) VALUES(?)",
                (-100123,),
            )
            rows = conn.execute(
                "SELECT chat_id FROM voicechat_companion_groups"
            ).fetchall()

        self.assertEqual([row["chat_id"] for row in rows], [-100123])

    def test_foreign_keys_are_enforced(self):
        with self.assertRaises(Exception):
            with main.db() as conn:
                conn.execute(
                    "INSERT INTO favorites(user_id,track_id) VALUES(?,?)",
                    (1, 999999),
                )


    def test_saved_group_queue_dispatches_next_track_and_compacts_positions(self):
        first_id = main.add_track("file-1", "queue-1", "First", "Artist", 100)
        second_id = main.add_track("file-2", "queue-2", "Second", "Artist", 120)
        with main.db() as conn:
            conn.execute(
                "INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",
                (-100123, 501, first_id, 1),
            )
            conn.execute(
                "INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",
                (-100123, 502, second_id, 2),
            )

        class FakeBot:
            def __init__(self):
                self.sent = []

            async def send_audio(self, **kwargs):
                self.sent.append(kwargs)

        bot = FakeBot()
        sent = asyncio.run(main.dispatch_saved_queue_track(bot, -100123))

        self.assertTrue(sent)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0]["audio"], "file-1")
        self.assertTrue(bot.sent[0]["caption"].startswith("#NAVA_PLAY:"))
        with main.db() as conn:
            remaining = conn.execute(
                "SELECT track_id,position FROM group_queue WHERE chat_id=? ORDER BY position",
                (-100123,),
            ).fetchall()
            plays = conn.execute(
                "SELECT plays FROM tracks WHERE id=?",
                (first_id,),
            ).fetchone()["plays"]
            history = conn.execute(
                "SELECT user_id,track_id FROM history ORDER BY id DESC LIMIT 1"
            ).fetchone()

        self.assertEqual([(row["track_id"], row["position"]) for row in remaining], [(second_id, 1)])
        self.assertEqual(plays, 1)
        self.assertEqual((history["user_id"], history["track_id"]), (501, first_id))

    def test_saved_group_queue_keeps_item_when_telegram_send_fails(self):
        track_id = main.add_track("file-1", "queue-fail", "Keep me")
        with main.db() as conn:
            conn.execute(
                "INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",
                (-100123, 501, track_id, 1),
            )

        class FailingBot:
            async def send_audio(self, **kwargs):
                raise RuntimeError("Telegram send failed")

        with self.assertRaises(RuntimeError):
            asyncio.run(main.dispatch_saved_queue_track(FailingBot(), -100123))

        with main.db() as conn:
            queued = conn.execute(
                "SELECT COUNT(*) AS n FROM group_queue WHERE chat_id=? AND track_id=?",
                (-100123, track_id),
            ).fetchone()["n"]
            plays = conn.execute(
                "SELECT plays FROM tracks WHERE id=?",
                (track_id,),
            ).fetchone()["plays"]

        self.assertEqual(queued, 1)
        self.assertEqual(plays, 0)

    def test_saved_group_queue_dispatch_returns_false_when_empty(self):
        class FakeBot:
            async def send_audio(self, **kwargs):
                raise AssertionError("No audio should be sent for an empty queue")

        self.assertFalse(asyncio.run(main.dispatch_saved_queue_track(FakeBot(), -100123)))


if __name__ == "__main__":
    unittest.main()
