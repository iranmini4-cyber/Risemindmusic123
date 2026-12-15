import os
import unittest
from unittest.mock import patch

import jamendo_catalog


class JamendoCatalogTests(unittest.TestCase):
    def test_allowed_licenses_are_cc_by_cc_by_sa_or_cc0(self):
        values = [
            "https://creativecommons.org/licenses/by/4.0/",
            "http://creativecommons.org/licenses/by-sa/3.0/",
            "https://creativecommons.org/publicdomain/zero/1.0/",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(jamendo_catalog.license_allows_playback(value))

    def test_noncommercial_nd_and_unknown_licenses_are_rejected(self):
        values = [
            "https://creativecommons.org/licenses/by-nc/4.0/",
            "https://creativecommons.org/licenses/by-nd/4.0/",
            "https://creativecommons.org/licenses/by-nc-sa/4.0/",
            "",
            "https://example.com/license",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertFalse(jamendo_catalog.license_allows_playback(value))

    def test_normalise_track_respects_artist_download_flag(self):
        item = jamendo_catalog._normalise_track({
            "id": "123", "name": "Example track", "artist_name": "Example artist",
            "duration": 215, "audio": "https://stream.example/audio.mp3",
            "audiodownload": "", "audiodownload_allowed": False,
            "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
            "shareurl": "https://www.jamendo.com/track/123",
        })
        self.assertTrue(item["playback_allowed"])
        self.assertFalse(item["audiodownload_allowed"])
        self.assertEqual(item["duration"], 215)

    def test_file_download_requires_explicit_operator_approval(self):
        item = {"playback_allowed": True, "audiodownload_allowed": True}
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "0"}, clear=False):
            self.assertFalse(jamendo_catalog.can_download_track(item))
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "1"}, clear=False):
            self.assertTrue(jamendo_catalog.can_download_track(item))

    def test_download_is_denied_when_artist_flag_is_false(self):
        item = {"playback_allowed": True, "audiodownload_allowed": False}
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "1"}, clear=False):
            self.assertFalse(jamendo_catalog.can_download_track(item))


if __name__ == "__main__":
    unittest.main()
