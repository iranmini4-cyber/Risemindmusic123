import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import radiojavan_catalog


class FakeRadioJavanClient:
    def __init__(self):
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return SimpleNamespace(songs=[SimpleNamespace(id=123), SimpleNamespace(id=123)])

    def get_song_by_id(self, track_id):
        return SimpleNamespace(
            id=track_id,
            name="آهنگ آزمایشی",
            artist="خواننده آزمایشی",
            duration=215,
            share_link="https://play.radiojavan.com/song/test-track",
            hls_link="https://host2.mediacon-rj.app/media/hls/test.m3u8?token=abc",
            thumbnail="https://play.radiojavan.com/images/test.jpg",
        )


class RadioJavanCatalogTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeRadioJavanClient()
        self.module = types.ModuleType("radiojavanapi")
        self.module.Client = lambda: self.client
        self.patch_module = patch.dict(sys.modules, {"radiojavanapi": self.module})
        self.patch_module.start()
        self.addCleanup(self.patch_module.stop)

    def test_search_returns_deduplicated_persian_results(self):
        results = radiojavan_catalog.search_tracks("محسن یگانه", limit=5)
        self.assertEqual(self.client.queries, ["محسن یگانه"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "123")
        self.assertEqual(results[0]["title"], "آهنگ آزمایشی")
        self.assertTrue(results[0]["playback_available"])

    def test_fetch_resolves_hls_stream(self):
        result = radiojavan_catalog.fetch_track("123")
        self.assertEqual(result["stream_url"], "https://host2.mediacon-rj.app/media/hls/test.m3u8?token=abc")

    def test_artist_name_search_expands_to_artist_songs(self):
        class ArtistLookupClient(FakeRadioJavanClient):
            def search(self, query):
                self.queries.append(query)
                return SimpleNamespace(songs=[], artist_names=["محسن یگانه"])

            def get_artist_by_name(self, name):
                self.artist_name = name
                return SimpleNamespace(songs=[SimpleNamespace(id=123)])

        client = ArtistLookupClient()
        self.module.Client = lambda: client
        results = radiojavan_catalog.search_tracks("محسن یگانه", limit=5)
        self.assertEqual(client.queries, ["محسن یگانه"])
        self.assertEqual(client.artist_name, "محسن یگانه")
        self.assertEqual([item["id"] for item in results], ["123"])

    def test_artist_lookup_supplements_direct_song_results(self):
        class MixedSearchClient(FakeRadioJavanClient):
            def search(self, query):
                self.queries.append(query)
                return SimpleNamespace(
                    songs=[SimpleNamespace(id=123)],
                    artist_names=["خواننده دوم"],
                )

            def get_artist_by_name(self, name):
                self.artist_name = name
                return SimpleNamespace(songs=[SimpleNamespace(id=124)])

            def get_song_by_id(self, track_id):
                result = super().get_song_by_id(track_id)
                result.id = track_id
                result.name = "آهنگ " + str(track_id)
                return result

        client = MixedSearchClient()
        self.module.Client = lambda: client
        results = radiojavan_catalog.search_tracks("خواننده", limit=5)
        self.assertEqual(client.artist_name, "خواننده دوم")
        self.assertEqual([item["id"] for item in results], ["123", "124"])

    def test_hq_link_is_used_as_stream_fallback_and_download_url(self):
        song = SimpleNamespace(
            id=123,
            name="آهنگ باکیفیت",
            artist="خواننده آزمایشی",
            duration=180,
            share_link="https://play.radiojavan.com/song/test-track",
            hq_link="https://host2.mediacon-rj.app/media/mp3/aac-256/test.m4a",
        )
        result = radiojavan_catalog._normalise_song(song)
        self.assertIsNotNone(result)
        self.assertTrue(result["playback_available"])
        self.assertTrue(result["download_available"])
        self.assertEqual(
            result["stream_url"],
            "https://host2.mediacon-rj.app/media/mp3/aac-256/test.m4a",
        )
        self.assertEqual(result["download_url"], result["stream_url"])

    def test_download_resolver_accepts_hq_audio_without_hls(self):
        class HQOnlyClient:
            def get_song_by_id(self, track_id):
                return SimpleNamespace(
                    id=track_id,
                    name="آهنگ دانلودی",
                    artist="خواننده آزمایشی",
                    duration=180,
                    share_link="https://play.radiojavan.com/song/test-track",
                    hq_link="https://host2.mediacon-rj.app/media/mp3/aac-256/test.m4a",
                )

        self.module.Client = HQOnlyClient
        result = radiojavan_catalog.fetch_download_track("123")
        self.assertEqual(result["id"], "123")
        self.assertEqual(
            result["download_url"],
            "https://host2.mediacon-rj.app/media/mp3/aac-256/test.m4a",
        )

    def test_standard_link_is_used_when_hq_and_lq_are_missing(self):
        song = SimpleNamespace(
            id=123,
            name="آهنگ با لینک استاندارد",
            artist="خواننده آزمایشی",
            duration=180,
            share_link="https://play.radiojavan.com/song/test-track",
            link="https://host2.mediacon-rj.app/media/mp3/aac-128/test.m4a",
        )
        result = radiojavan_catalog._normalise_song(song)
        self.assertIsNotNone(result)
        self.assertTrue(result["playback_available"])
        self.assertTrue(result["download_available"])
        self.assertEqual(
            result["download_url"],
            "https://host2.mediacon-rj.app/media/mp3/aac-128/test.m4a",
        )

    def test_untrusted_hq_link_is_not_accepted(self):
        song = SimpleNamespace(
            id=123,
            name="Track",
            artist="Artist",
            share_link="https://play.radiojavan.com/song/test-track",
            hq_link="https://evil.example/track.m4a",
        )
        result = radiojavan_catalog._normalise_song(song)
        self.assertIsNotNone(result)
        self.assertEqual(result["download_url"], "")
        self.assertFalse(result["download_available"])
        self.assertFalse(result["playback_available"])

    def test_pydantic_v2_url_objects_are_converted_to_strings(self):
        class URLValue:
            def __init__(self, value):
                self.value = value

            def __str__(self):
                return self.value

        song = SimpleNamespace(
            id=123,
            name="Track",
            artist="Artist",
            share_link=URLValue("https://play.radiojavan.com/song/test-track"),
            hls_link=URLValue("https://host2.mediacon-rj.app/media/hls/test.m3u8"),
        )
        result = radiojavan_catalog._normalise_song(song)
        self.assertIsNotNone(result)
        self.assertEqual(result["shareurl"], "https://play.radiojavan.com/song/test-track")
        self.assertEqual(result["stream_url"], "https://host2.mediacon-rj.app/media/hls/test.m3u8")
        self.assertTrue(result["playback_available"])

    def test_rejects_non_https_or_untrusted_stream_urls(self):
        song = SimpleNamespace(
            id=123,
            name="Track",
            artist="Artist",
            share_link="https://play.radiojavan.com/song/test-track",
            hls_link="https://evil.example/stream.m3u8",
        )
        result = radiojavan_catalog._normalise_song(song)
        self.assertIsNotNone(result)
        self.assertEqual(result["stream_url"], "")
        self.assertFalse(result["playback_available"])
        with self.assertRaises(radiojavan_catalog.RadioJavanError):
            radiojavan_catalog.fetch_track("not-an-id")

    def test_rejects_untrusted_share_links(self):
        song = SimpleNamespace(
            id=123,
            name="Track",
            artist="Artist",
            share_link="https://radiojavan.com.evil.example/song/test",
            permlink="",
            hls_link="https://host2.mediacon-rj.app/media/hls/test.m3u8",
        )
        self.assertIsNone(radiojavan_catalog._normalise_song(song))

    def test_missing_dependency_is_reported_cleanly(self):
        with patch.dict(sys.modules, {"radiojavanapi": None}):
            with self.assertRaises(radiojavan_catalog.RadioJavanError):
                radiojavan_catalog._new_client()


if __name__ == "__main__":
    unittest.main()
