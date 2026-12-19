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


if __name__ == "__main__":
    unittest.main()
