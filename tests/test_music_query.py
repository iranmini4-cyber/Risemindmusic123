import unittest

from music_query import normalize_music_query


class MusicQueryTests(unittest.TestCase):
    def test_strips_simple_play_prefix(self):
        self.assertEqual(normalize_music_query("پخش مهدی"), "مهدی")

    def test_strips_play_and_song_prefixes(self):
        self.assertEqual(
            normalize_music_query("پخش آهنگ مهدی یراحی"),
            "مهدی یراحی",
        )

    def test_strips_polite_request_and_trailing_command(self):
        self.assertEqual(
            normalize_music_query("لطفاً آهنگ مهدی یراحی را پخش کن"),
            "مهدی یراحی",
        )

    def test_normalises_arabic_yah_and_kaf(self):
        self.assertEqual(normalize_music_query("پخش مهدي كريمي"), "مهدی کریمی")

    def test_preserves_an_existing_artist_title_query(self):
        self.assertEqual(
            normalize_music_query("محسن یگانه خاطره"),
            "محسن یگانه خاطره",
        )

    def test_empty_or_non_text_values_are_safe(self):
        self.assertEqual(normalize_music_query("   "), "")
        self.assertEqual(normalize_music_query(None), "")

    def test_detects_persian_script(self):
        from music_query import is_persian_query

        self.assertTrue(is_persian_query("مهدی جهانی"))
        self.assertFalse(is_persian_query("Taylor Swift"))


if __name__ == "__main__":
    unittest.main()
