import os
import unittest
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

import catalog_search


class CatalogSearchTests(unittest.TestCase):
    def test_spotify_search_url_encodes_query(self):
        url = catalog_search.spotify_search_url("همایون شجریان")
        self.assertIn("open.spotify.com/search/", url)
        self.assertIn("%", url)

    def test_beeptunes_search_targets_only_beeptunes_domains(self):
        url = catalog_search.beeptunes_search_url("آهنگ نمونه")
        query = parse_qs(urlparse(url).query)["q"][0]
        self.assertIn("site:beeptunes.ca", query)
        self.assertIn("site:beeptunes.com", query)
        self.assertIn("آهنگ نمونه", query)

    def test_personal_tier_is_not_enabled_for_public_bot_search(self):
        with patch.dict(os.environ, {
            "SPOTIFY_API_TIER": "personal",
            "SPOTIFY_CLIENT_ID": "id",
            "SPOTIFY_CLIENT_SECRET": "secret",
        }, clear=False):
            self.assertFalse(catalog_search.spotify_api_enabled())

    def test_business_tier_requires_both_credentials(self):
        with patch.dict(os.environ, {
            "SPOTIFY_API_TIER": "business",
            "SPOTIFY_CLIENT_ID": "id",
            "SPOTIFY_CLIENT_SECRET": "",
        }, clear=False):
            self.assertFalse(catalog_search.spotify_api_enabled())

    def test_parse_spotify_tracks_keeps_title_artist_album_and_link(self):
        payload = {
            "tracks": {
                "items": [{
                    "name": "Song",
                    "artists": [{"name": "Singer"}],
                    "album": {"name": "Album"},
                    "external_urls": {"spotify": "https://open.spotify.com/track/example"},
                }]
            }
        }
        result = catalog_search.parse_spotify_tracks(payload)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "Song")
        self.assertEqual(result[0]["artists"], "Singer")
        self.assertEqual(result[0]["album"], "Album")
        self.assertTrue(result[0]["url"].startswith("https://open.spotify.com/track/"))


if __name__ == "__main__":
    unittest.main()
