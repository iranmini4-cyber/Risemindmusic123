import json
import os
import tempfile
import unittest
from unittest.mock import patch

import jamendo_catalog


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _size=-1):
        return self.payload


class JamendoCatalogTests(unittest.TestCase):
    def test_allowed_licenses_are_cc_by_cc_by_sa_or_cc0(self):
        values = [
            "https://creativecommons.org/licenses/by/2.0/",
            "https://creativecommons.org/licenses/by/2.5/",
            "https://creativecommons.org/licenses/by/4.0/",
            "http://creativecommons.org/licenses/by-sa/2.0/",
            "http://creativecommons.org/licenses/by-sa/2.5/",
            "http://creativecommons.org/licenses/by-sa/3.0/",
            "https://creativecommons.org/publicdomain/zero/1.0/",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertTrue(jamendo_catalog.license_allows_playback(value))

    def test_noncommercial_nd_unknown_and_lookalike_licenses_are_rejected(self):
        values = [
            "https://creativecommons.org/licenses/by-nc/4.0/",
            "https://creativecommons.org/licenses/by-nd/4.0/",
            "https://creativecommons.org/licenses/by-nc-sa/4.0/",
            "https://creativecommons.org/licenses/by/4.0/extra",
            "https://creativecommons.org.evil/licenses/by/4.0/",
            "https://example.com/licenses/by/4.0/",
            "",
        ]
        for value in values:
            with self.subTest(value=value):
                self.assertFalse(jamendo_catalog.license_allows_playback(value))

    def test_normalise_track_respects_artist_download_flag(self):
        item = jamendo_catalog._normalise_track({
            "id": "123", "name": "Example track", "artist_name": "Example artist",
            "duration": "215", "audio": "https://prod-1.storage.jamendo.com/?trackid=123",
            "audiodownload": "", "audiodownload_allowed": False,
            "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
            "shareurl": "https://www.jamendo.com/track/123",
        })
        self.assertTrue(item["playback_allowed"])
        self.assertFalse(item["audiodownload_allowed"])
        self.assertEqual(item["duration"], 215)
        self.assertEqual(item["shareurl"], "https://www.jamendo.com/track/123")

    def test_invalid_stream_url_is_not_playable(self):
        item = jamendo_catalog._normalise_track({
            "id": "123", "name": "Example track", "artist_name": "Example artist",
            "audio": "http://example.com/audio.mp3",
            "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
        })
        self.assertFalse(item["playback_allowed"])
        self.assertEqual(item["audio"], "")

    def test_stream_url_must_use_jamendo_storage_domain(self):
        allowed = "https://prod-1.storage.jamendo.com/?trackid=123"
        self.assertTrue(jamendo_catalog._https_url(allowed))
        rejected = [
            "https://example.com/audio.mp3",
            "https://storage.jamendo.com.evil.example/audio.mp3",
            "https://prod-1.storage.jamendo.com.evil.example/audio.mp3",
            "https://user@prod-1.storage.jamendo.com/audio.mp3",
            "https://prod-1.storage.jamendo.com:8443/audio.mp3",
        ]
        for value in rejected:
            with self.subTest(value=value):
                self.assertFalse(jamendo_catalog._https_url(value))

    def test_backlink_must_point_to_the_requested_track(self):
        for value in (
            "https://www.jamendo.com/",
            "https://www.jamendo.com/track/999",
            "https://www.jamendo.com/album/123",
            "https://www.jamendo.com/track/123?redirect=https://example.com",
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    jamendo_catalog._track_page_url(value, "123"),
                    "https://www.jamendo.com/track/123",
                )

    def test_malformed_api_metadata_values_are_safely_rejected(self):
        item = jamendo_catalog._normalise_track({
            "id": 123,
            "name": ["not", "text"],
            "artist_name": {"unexpected": "object"},
            "duration": {"unexpected": "object"},
            "audio": {"unexpected": "object"},
            "audiodownload": [],
            "license_ccurl": [],
            "shareurl": {"unexpected": "object"},
        })
        self.assertEqual(item["id"], "123")
        self.assertEqual(item["title"], "")
        self.assertEqual(item["artist"], "")
        self.assertEqual(item["duration"], 0)
        self.assertEqual(item["audio"], "")
        self.assertEqual(item["audiodownload"], "")
        self.assertEqual(item["shareurl"], "https://www.jamendo.com/track/123")
        self.assertFalse(item["playback_allowed"])

        for value in (None, 42, [], {}, True):
            with self.subTest(value=value):
                self.assertFalse(jamendo_catalog._https_url(value))
                self.assertFalse(jamendo_catalog.license_allows_playback(value))


    def test_missing_backlink_gets_canonical_jamendo_page(self):
        item = jamendo_catalog._normalise_track({
            "id": "123", "name": "Example track", "artist_name": "Example artist",
            "audio": "https://prod-1.storage.jamendo.com/?trackid=123",
            "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
            "shareurl": "https://example.com/not-the-track",
        })
        self.assertEqual(item["shareurl"], "https://www.jamendo.com/track/123")

    def test_search_drops_tracks_without_artist_attribution(self):
        api_results = [
            {
                "id": "123", "name": "No artist", "artist_name": "",
                "audio": "https://prod-1.storage.jamendo.com/?trackid=123",
                "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
            },
            {
                "id": "124", "name": "Complete track", "artist_name": "Artist",
                "audio": "https://prod-1.storage.jamendo.com/?trackid=124",
                "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
            },
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=api_results):
            results = jamendo_catalog.search_tracks("complete")
        self.assertEqual([item["id"] for item in results], ["124"])

    def test_fetch_track_rejects_mismatched_api_result(self):
        with patch.object(jamendo_catalog, "_api_get", return_value=[{
            "id": "999", "name": "Other track", "artist_name": "Artist",
            "audio": "https://prod-1.storage.jamendo.com/?trackid=999",
            "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
        }]):
            with self.assertRaises(jamendo_catalog.JamendoError):
                jamendo_catalog.fetch_track("123")

    def test_api_rejects_non_object_response(self):
        with patch.dict(os.environ, {"JAMENDO_CLIENT_ID": "test-client"}, clear=False):
            with patch.object(jamendo_catalog, "urlopen", return_value=FakeResponse(b"[]")):
                with self.assertRaises(jamendo_catalog.JamendoError):
                    jamendo_catalog._api_get("tracks", {})

    def test_search_page_advances_only_through_rows_it_consumed(self):
        rows = [
            {"id": "1", "name": "Allowed one", "artist_name": "Artist",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=1",
             "license_ccurl": "https://creativecommons.org/licenses/by/4.0/"},
            {"id": "2", "name": "Forbidden", "artist_name": "Artist",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=2",
             "license_ccurl": "https://creativecommons.org/licenses/by-nc/4.0/"},
            {"id": "3", "name": "Allowed two", "artist_name": "Artist",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=3",
             "license_ccurl": "https://creativecommons.org/licenses/by/4.0/"},
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=rows):
            tracks, next_offset, has_more = jamendo_catalog.search_tracks_page(
                "Allowed", limit=1, offset=10
            )
        self.assertEqual([item["id"] for item in tracks], ["1"])
        self.assertEqual(next_offset, 11)
        self.assertTrue(has_more)

    def test_search_page_scans_through_unlicensed_rows_and_reports_more(self):
        rows = [
            {"id": str(i), "name": f"Test Forbidden {i}", "artist_name": "Artist",
             "audio": f"https://prod-1.storage.jamendo.com/?trackid={i}",
             "license_ccurl": "https://creativecommons.org/licenses/by-nc/4.0/"}
            for i in range(200)
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=rows):
            tracks, next_offset, has_more = jamendo_catalog.search_tracks_page("test")
        self.assertEqual(tracks, [])
        self.assertEqual(next_offset, 200)
        self.assertTrue(has_more)

    def test_search_page_stops_after_requested_number_of_playable_tracks(self):
        rows = [
            {"id": str(i), "name": f"Allowed {i}", "artist_name": "Artist",
             "audio": f"https://prod-1.storage.jamendo.com/?trackid={i}",
             "license_ccurl": "https://creativecommons.org/licenses/by/4.0/"}
            for i in range(1, 5)
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=rows):
            tracks, next_offset, has_more = jamendo_catalog.search_tracks_page(
                "Allowed", limit=2
            )
        self.assertEqual([item["id"] for item in tracks], ["1", "2"])
        self.assertEqual(next_offset, 2)
        self.assertTrue(has_more)


    def test_search_rejects_unrelated_tracks_returned_by_broad_jamendo_search(self):
        rows = [
            {"id": "1348281", "name": "ROCCO I DO NOT WANT SEX WITHOUT LOVE",
             "artist_name": "ROCCO MANDAGLIO",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=1348281",
             "license_ccurl": "https://creativecommons.org/licenses/by-sa/3.0/"},
            {"id": "1220026", "name": "Seengroet", "artist_name": "Tinus Badenhorst",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=1220026",
             "license_ccurl": "https://creativecommons.org/licenses/by/3.0/"},
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=rows):
            results = jamendo_catalog.search_tracks("Enya")
        self.assertEqual(results, [])

    def test_search_matches_artist_and_title_with_persian_arabic_letter_normalisation(self):
        rows = [
            {"id": "125", "name": "بغض", "artist_name": "محسن يگانه",
             "audio": "https://prod-1.storage.jamendo.com/?trackid=125",
             "license_ccurl": "https://creativecommons.org/licenses/by/4.0/"},
        ]
        with patch.object(jamendo_catalog, "_api_get", return_value=rows):
            results = jamendo_catalog.search_tracks("محسن یگانه")
        self.assertEqual([item["id"] for item in results], ["125"])

    def test_single_word_search_uses_whole_name_tokens(self):
        self.assertTrue(jamendo_catalog._matches_search_query("Enya", "Enya", "Artist"))
        self.assertTrue(jamendo_catalog._matches_search_query("Enya", "Song", "Enya Live"))
        self.assertFalse(jamendo_catalog._matches_search_query("Enya", "Denny", "Other Artist"))
        self.assertFalse(jamendo_catalog._matches_search_query("Enya", "Song", "Other Artist"))

    def test_file_download_requires_explicit_operator_approval(self):
        item = {"playback_allowed": True, "audiodownload_allowed": True}
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "0"}, clear=False):
            self.assertFalse(jamendo_catalog.can_download_track(item))
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "1"}, clear=False):
            self.assertTrue(jamendo_catalog.can_download_track(item))

    def test_invalid_download_content_length_is_handled_and_temp_file_removed(self):
        class BadLengthResponse(FakeResponse):
            def __init__(self):
                super().__init__(b"")
                self.headers = {"Content-Length": "not-a-number"}

        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "track.mp3")
            track = {
                "id": "123",
                "title": "Track",
                "artist": "Artist",
                "duration": 120,
                "playback_allowed": True,
                "audiodownload_allowed": True,
                "license_url": "https://creativecommons.org/licenses/by/4.0/",
                "shareurl": "https://www.jamendo.com/track/123",
            }
            with patch.dict(os.environ, {"JAMENDO_CLIENT_ID": "test-client",
                                         "JAMENDO_FILE_DELIVERY_APPROVED": "1"}, clear=False):
                with patch.object(jamendo_catalog, "fetch_track", return_value=track):
                    with patch.object(jamendo_catalog, "urlopen", return_value=BadLengthResponse()):
                        with self.assertRaises(jamendo_catalog.JamendoError):
                            jamendo_catalog.download_track_file("123", target)
            self.assertFalse(os.path.exists(target))

    def test_download_is_denied_when_artist_flag_is_false(self):
        item = {"playback_allowed": True, "audiodownload_allowed": False}
        with patch.dict(os.environ, {"JAMENDO_FILE_DELIVERY_APPROVED": "1"}, clear=False):
            self.assertFalse(jamendo_catalog.can_download_track(item))


if __name__ == "__main__":
    unittest.main()
