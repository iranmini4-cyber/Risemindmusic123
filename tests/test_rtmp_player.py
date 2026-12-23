import unittest

from rtmp_player import (
    RtmpConfigurationError,
    RtmpPlaybackError,
    RtmpPlayer,
    build_ffmpeg_command,
    build_rtmp_publish_url,
    verify_ffmpeg_rtmp_support,
)


class RtmpPlayerTests(unittest.TestCase):
    def test_build_publish_url_from_telegram_values(self):
        result = build_rtmp_publish_url(
            "rtmps://dc4-1.rtmp.t.me/s/",
            "test-key:abc123456",
        )
        self.assertEqual(
            result,
            "rtmps://dc4-1.rtmp.t.me/s/test-key:abc123456",
        )

    def test_rejects_non_telegram_publish_host(self):
        with self.assertRaises(RtmpConfigurationError):
            build_rtmp_publish_url(
                "rtmp://evil.example/live/",
                "test-key:abc123456",
            )

    def test_rejects_invalid_scheme_and_url_credentials(self):
        for server in (
            "https://dc4-1.rtmp.t.me/s/",
            "rtmp://user:pass@dc4-1.rtmp.t.me/s/",
            "rtmp://dc4-1.rtmp.t.me/s/?token=x",
        ):
            with self.subTest(server=server):
                with self.assertRaises(RtmpConfigurationError):
                    build_rtmp_publish_url(server, "test-key:abc123456")

    def test_rejects_short_or_unsafe_key(self):
        for key in ("short", "bad key:123456", "key;rm -rf /"):
            with self.subTest(key=key):
                with self.assertRaises(RtmpConfigurationError):
                    build_rtmp_publish_url("rtmp://dc4-1.rtmp.t.me/s/", key)

    def test_ffmpeg_command_publishes_realtime_aac_audio_only(self):
        command = build_ffmpeg_command(
            "/usr/bin/ffmpeg",
            "https://cdn.example.test/song.m3u8",
            "rtmp://dc4-1.rtmp.t.me/s/test-key:abc123456",
        )
        self.assertIn("-re", command)
        self.assertIn("-vn", command)
        self.assertIn("aac", command)
        self.assertIn("flv", command)
        self.assertEqual(command[0], "/usr/bin/ffmpeg")

    def test_rejects_non_https_audio_source(self):
        with self.assertRaises(RtmpPlaybackError):
            build_ffmpeg_command(
                "ffmpeg",
                "http://example.test/song.mp3",
                "rtmp://dc4-1.rtmp.t.me/s/test-key:abc123456",
            )

    def test_bundled_ffmpeg_supports_rtmp_output(self):
        import imageio_ffmpeg

        publish_url = build_rtmp_publish_url(
            "rtmp://dc4-1.rtmp.t.me/s/",
            "test-key:abc123456",
        )
        verify_ffmpeg_rtmp_support(imageio_ffmpeg.get_ffmpeg_exe(), publish_url)

    def test_player_is_scoped_to_one_negative_group_id(self):
        player = RtmpPlayer(
            "rtmp://dc4-1.rtmp.t.me/s/",
            "test-key:abc123456",
            -1001234567890,
            ffmpeg_path="/usr/bin/ffmpeg",
            verify_ffmpeg=False,
        )
        self.assertTrue(player.is_configured_for(-1001234567890))
        self.assertFalse(player.is_configured_for(-1009999999999))
        self.assertFalse(player.status(-1009999999999)["configured"])
        self.assertNotIn("key", repr(player.status(-1001234567890)).lower())


if __name__ == "__main__":
    unittest.main()
