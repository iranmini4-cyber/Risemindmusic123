import tempfile
import unittest
from pathlib import Path

import main


class PrivacyDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = main.DB_PATH
        main.DB_PATH = Path(self.temp_dir.name) / "privacy-test.sqlite3"
        main.init_db()

    def tearDown(self):
        main.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def test_delete_user_data_removes_personal_rows_and_anonymises_shared_tracks(self):
        with main.db() as conn:
            conn.execute(
                "INSERT INTO users(user_id, username, first_name, invited_by) VALUES(?,?,?,?)",
                (101, "user101", "Example", None),
            )
            conn.execute(
                "INSERT INTO users(user_id, username, first_name, invited_by) VALUES(?,?,?,?)",
                (202, "user202", "Another", 101),
            )
            conn.execute(
                "INSERT INTO tracks(file_id,file_unique_id,title,artist,added_by) VALUES(?,?,?,?,?)",
                ("telegram-file-id", "unique-file-id", "Shared track", "Artist", 101),
            )
            track_id = conn.execute(
                "SELECT id FROM tracks WHERE file_unique_id=?",
                ("unique-file-id",),
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO playlists(user_id,name) VALUES(?,?)",
                (101, "My list"),
            )
            playlist_id = conn.execute(
                "SELECT id FROM playlists WHERE user_id=?",
                (101,),
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",
                (playlist_id, track_id, 1),
            )
            conn.execute(
                "INSERT INTO favorites(user_id,track_id) VALUES(?,?)",
                (101, track_id),
            )
            conn.execute(
                "INSERT INTO history(user_id,track_id) VALUES(?,?)",
                (101, track_id),
            )
            conn.execute(
                "INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",
                (-100123, 101, track_id, 1),
            )

        main.delete_user_data(101)

        with main.db() as conn:
            self.assertIsNone(
                conn.execute("SELECT user_id FROM users WHERE user_id=?", (101,)).fetchone()
            )
            other_user = conn.execute(
                "SELECT invited_by FROM users WHERE user_id=?", (202,)
            ).fetchone()
            self.assertIsNone(other_user["invited_by"])
            for table, column in (
                ("favorites", "user_id"),
                ("playlists", "user_id"),
                ("history", "user_id"),
                ("group_queue", "user_id"),
            ):
                self.assertEqual(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM {table} WHERE {column}=?",
                        (101,),
                    ).fetchone()["n"],
                    0,
                )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM playlist_tracks WHERE playlist_id=?",
                    (playlist_id,),
                ).fetchone()["n"],
                0,
            )
            shared_track = conn.execute(
                "SELECT added_by,title FROM tracks WHERE id=?", (track_id,)
            ).fetchone()
            self.assertIsNone(shared_track["added_by"])
            self.assertEqual(shared_track["title"], "Shared track")


if __name__ == "__main__":
    unittest.main()
