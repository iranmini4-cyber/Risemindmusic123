import os
import unittest
from unittest.mock import patch

import soundcloud_catalog


class SoundCloudCatalogTests(unittest.TestCase):
    def test_requires_both_client_credentials(self):
        with patch.dict(os.environ, {"SOUNDCLOUD_CLIENT_ID": "id", "SOUNDCLOUD_CLIENT_SECRET": ""}, clear=False):
            self.assertFalse(soundcloud_catalog.configured())
        with patch.dict(os.environ, {"SOUNDCLOUD_CLIENT_ID": "id", "SOUNDCLOUD_CLIENT_SECRET": "secret"}, clear=False):
            self.assertTrue(soundcloud_catalog.configured())

    def test_only_playable_tracks_are_normalised_as_streamable(self):
        playable = soundcloud_catalog._normalise({
            "urn": "urn:soundcloud:tracks:123",
            "title": "Example song",
            "user": {"username": "Example artist"},
            "permalink_url": "https://soundcloud.com/artist/example-song",
            "access": "playable",
            "duration": 120000,
        })
        blocked = soundcloud_catalog._normalise({
            "id": 456,
            "title": "Blocked song",
            "user": {"username": "Other artist"},
            "permalink_url": "https://soundcloud.com/artist/blocked-song",
            "access": "blocked",
        })
        self.assertTrue(playable["streamable"])
        self.assertEqual(playable["id"], "urn:soundcloud:tracks:123")
        self.assertFalse(blocked["streamable"])

    def test_urn_is_encoded_for_api_path(self):
        self.assertEqual(
            soundcloud_catalog._resolve_id_path("urn:soundcloud:tracks:123"),
            "urn%3Asoundcloud%3Atracks%3A123",
        )


if __name__ == "__main__":
    unittest.main()
