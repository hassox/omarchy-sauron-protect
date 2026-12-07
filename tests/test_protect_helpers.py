import unittest

from tests import support  # noqa: F401
from sauron import net, protect
from sauron.protect import Attempt, AuthError, BadResponse, Camera, ConnectError, HttpError

NO_ANSWER = net.TransportError("Connection refused")
MISMATCH = net.Rejection("mismatch", b"leaf")
UNTRUSTED = net.Rejection("untrusted", b"leaf", "unable to get local issuer certificate")


def attempts(*pairs: tuple[str, BaseException]) -> ConnectError:
    return ConnectError([Attempt(address, error) for address, error in pairs])


class StreamUrlTest(unittest.TestCase):
    def test_stream_url_must_be_rtsps(self):
        # The URL goes straight to the player, which would open anything.
        for url in ["rtsp://10.0.0.5:7447/tok", "file:///etc/passwd", "http://10.0.0.5/x", "-i"]:
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "rtsps://"):
                protect.fixup_stream_url(url, "192.0.2.10")

    def test_stream_url_loses_srtp_and_points_at_the_console(self):
        self.assertEqual(protect.fixup_stream_url("rtsps://10.0.0.5:7441/aBcToKeN123?enableSrtp", "192.0.2.10"),
                         "rtsps://192.0.2.10:7441/aBcToKeN123")
        self.assertEqual(protect.fixup_stream_url("rtsps://10.0.0.5:7441/tok?enableSrtp&foo=bar", "unifi.example"),
                         "rtsps://unifi.example:7441/tok?foo=bar")
        self.assertEqual(protect.fixup_stream_url("rtsps://10.0.0.5/tok", "192.0.2.10"),
                         "rtsps://192.0.2.10/tok")


class ConnectErrorTest(unittest.TestCase):
    def test_offline_message_joins_every_address(self):
        err = attempts(("192.0.2.10", NO_ANSWER), ("unifi.example", MISMATCH))
        self.assertEqual(err.failure, "offline")
        self.assertEqual(str(err),
                         "192.0.2.10: no answer · unifi.example: not your console (certificate mismatch)")

    def test_auth_beats_untrusted_which_beats_offline(self):
        auth = attempts(("192.0.2.10", UNTRUSTED), ("198.51.100.7", NO_ANSWER), ("unifi.example", AuthError()))
        self.assertEqual(auth.failure, "auth")
        self.assertEqual(str(auth), "API key rejected (401)")

        untrusted = attempts(("192.0.2.10", NO_ANSWER), ("unifi.example", UNTRUSTED))
        self.assertEqual(untrusted.failure, "untrusted")
        self.assertEqual(str(untrusted), protect.PIN_HINT)

    def test_offline_message_is_cut_to_120_characters(self):
        message = str(attempts(*[("very-long-hostname.unifi.example", NO_ANSWER)] * 6))
        self.assertEqual(len(message), protect.SUMMARY_MAX)
        self.assertTrue(message.startswith("very-long-hostname.unifi.example: no answer · "))
        self.assertTrue(message.endswith("…"))

        self.assertEqual(protect.truncate("é" * 120, 120), "é" * 120)
        self.assertEqual(protect.truncate("é" * 121, 120), "é" * 119 + "…")


class OutcomeTest(unittest.TestCase):
    def test_outcome_classifies_certificate_failures(self):
        self.assertEqual(protect.outcome(MISMATCH), "not your console (certificate mismatch)")
        self.assertEqual(protect.outcome(UNTRUSTED), "untrusted certificate")
        handshake = net.TransportError("TLS handshake failed (bad record)")
        self.assertEqual(protect.outcome(handshake), "TLS handshake failed")

    def test_outcome_classifies_other_failures(self):
        self.assertEqual(protect.outcome(NO_ANSWER), "no answer")
        self.assertEqual(protect.outcome(AuthError()), "API key rejected")
        http = HttpError("/v1/cameras", 404)
        self.assertEqual(protect.outcome(http), "HTTP 404")
        self.assertEqual(protect.failure_message("192.0.2.10", http), "192.0.2.10: HTTP 404")
        self.assertEqual(protect.outcome(BadResponse("/v1/cameras: unexpected response")),
                         "unexpected response")


class CameraTest(unittest.TestCase):
    def test_camera_kinds_follow_feature_flags_and_model(self):
        camera = Camera.from_json({
            "id": "cam", "type": "UVC G4 Doorbell Pro",
            "featureFlags": {"smartDetectTypes": ["person", "package"], "smartDetectAudioTypes": ["alrmSmoke"]},
        })
        self.assertEqual(camera.kinds(), ["person", "package", "audio", "motion", "ring"])
        plain = Camera.from_json({"id": "cam", "type": "UVC G3", "featureFlags": {"smartDetectAudioTypes": []}})
        self.assertEqual(plain.kinds(), ["motion"])

    def test_display_name_falls_back_to_model_then_id(self):
        self.assertEqual(Camera("cam-id", name="Porch", model="G4").display_name, "Porch")
        self.assertEqual(Camera("cam-id", name="  ", model="G4").display_name, "G4")
        self.assertEqual(Camera("cam-id").display_name, "cam-id")


CAMERAS = [Camera("cam-a", name="Garage"), Camera("cam-b", name="Garage Side"), Camera("cam-c", name="Front Door")]


class ResolveTest(unittest.TestCase):
    def test_resolve_by_id_exact_name_then_unique_prefix(self):
        def resolved(query: str) -> str:
            return protect.resolve(CAMERAS, query).id

        self.assertEqual(resolved("cam-c"), "cam-c")
        # An exact name wins although it is also a prefix of another camera's name.
        self.assertEqual(resolved("gARAGE"), "cam-a")
        self.assertEqual(resolved("fro"), "cam-c")
        self.assertEqual(resolved("garage s"), "cam-b")

    def test_resolve_reports_ambiguous_and_unknown_queries(self):
        def error(query: str) -> str:
            with self.assertRaises(LookupError) as caught:
                protect.resolve(CAMERAS, query)
            return caught.exception.args[0]

        self.assertEqual(error("Gar"), '"gar" is ambiguous: Garage, Garage Side')
        self.assertEqual(error("back"), 'no camera matches "back"')


def _make_jpeg(
    width: int,
    height: int,
    sof: int = 0xC0,
    extra_sof: bool = False,
    scans: int = 1,
    components: int = 1,
    entropy: bytes = b"\x00\xff\x00\xff\xd0\x01",
    between_scans: bytes = b"",
) -> bytes:
    comp_bytes = b"".join(bytes([i + 1, 0x11, 0]) for i in range(components))
    sof_body = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([components]) + comp_bytes
    sof_seg = bytes([0xFF, sof]) + (len(sof_body) + 2).to_bytes(2, "big") + sof_body
    sos_seg = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    scan_data = b"".join(
        (between_scans if i else b"") + sos_seg + entropy
        for i in range(scans)
    )
    return b"\xff\xd8" + sof_seg + (sof_seg if extra_sof else b"") + scan_data + b"\xff\xd9"


class JpegValidationTest(unittest.TestCase):
    def test_accepts_valid_baseline_and_progressive_jpegs(self):
        import mock_protect

        self.assertEqual(protect.validate_jpeg(mock_protect.PIXEL), (1, 1))
        self.assertEqual(protect.validate_jpeg(_make_jpeg(3840, 2160)), (3840, 2160))
        self.assertEqual(protect.validate_jpeg(_make_jpeg(1920, 1920, sof=0xC2, scans=10, components=3)), (1920, 1920))
        self.assertEqual(protect.validate_jpeg(_make_jpeg(640, 360, sof=0xC0, scans=3, components=3)), (640, 360))
        self.assertEqual(
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC2, scans=2, entropy=b"\xff\x00\xff\xff\xd1\xaa")),
            (64, 64),
        )

    def test_rejects_excessive_scans_and_post_scan_anomalies(self):
        with self.assertRaisesRegex(protect.BadResponse, "too many JPEG scans"):
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC2, scans=protect.SNAPSHOT_MAX_SCANS + 1, components=3))
        with self.assertRaisesRegex(protect.BadResponse, "too many JPEG scans"):
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC0, scans=2, components=1))
        with self.assertRaisesRegex(protect.BadResponse, "too many JPEG scans"):
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC0, scans=4, components=3))
        with self.assertRaisesRegex(protect.BadResponse, "unexpected JPEG marker"):
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC2, scans=2, between_scans=b"\xff\xdc\x00\x04\x10\x00"))
        with self.assertRaisesRegex(protect.BadResponse, "multiple JPEG frame headers"):
            extra_sof = _make_jpeg(64, 64, sof=0xC2)[2:15]
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC2, scans=2, between_scans=extra_sof))
        with self.assertRaisesRegex(protect.BadResponse, "too many JPEG markers"):
            protect.validate_jpeg(_make_jpeg(64, 64, sof=0xC2, scans=2, between_scans=b"\xff\xfe\x00\x02" * 260))

    def test_validate_jpeg_walks_long_ff_prefixes_linearly(self):
        import time

        stuffed = _make_jpeg(64, 64, sof=0xC2, scans=1, entropy=b"\xff" * 512_000 + b"\x00")
        t0 = time.perf_counter()
        self.assertEqual(protect.validate_jpeg(stuffed), (64, 64))
        self.assertLess(time.perf_counter() - t0, 0.5)

        eoi_fill = _make_jpeg(64, 64, sof=0xC2, scans=1, entropy=b"\xff" * 512_000)
        t0 = time.perf_counter()
        self.assertEqual(protect.validate_jpeg(eoi_fill), (64, 64))
        self.assertLess(time.perf_counter() - t0, 0.5)

        with self.assertRaisesRegex(protect.BadResponse, "unexpected JPEG marker"):
            protect.validate_jpeg(
                _make_jpeg(64, 64, sof=0xC2, scans=1, entropy=b"\xff" * 100_000 + b"\xdc\x00\x04\x10\x00")
            )
        with self.assertRaisesRegex(protect.BadResponse, "too many JPEG scans"):
            protect.validate_jpeg(
                _make_jpeg(64, 64, sof=0xC0, scans=2, components=1, entropy=b"\xff" * 100_000)
            )

    def test_rejects_non_jpeg_corrupt_and_oversized_images(self):
        cases = [
            b"",
            b"<svg xmlns='http://www.w3.org/2000/svg'/>",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
            b"\xff\xd8\xff",
            b"\xff\xd8\xff\xd9",
            b"\xff\xd8\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00",
            _make_jpeg(0, 100),
            _make_jpeg(100, 0),
            _make_jpeg(protect.SNAPSHOT_MAX_DIM + 1, 1),
            _make_jpeg(1, protect.SNAPSHOT_MAX_DIM + 1),
            _make_jpeg(4096, 2161),
            _make_jpeg(64, 64, extra_sof=True),
            _make_jpeg(64, 64, sof=0xC3),
            _make_jpeg(64, 64, sof=0xC9),
            b"\xff\xd8" + b"\xff\xfe\x00\x02" * 260 + _make_jpeg(8, 8)[2:],
        ]
        for raw in cases:
            with self.subTest(size=len(raw), head=raw[:8]):
                with self.assertRaises(protect.BadResponse):
                    protect.validate_jpeg(raw)
        with self.assertRaisesRegex(protect.BadResponse, "exceeds"):
            protect.validate_jpeg(_make_jpeg(8, 8), max_bytes=10)

    def test_snapshot_rejects_non_jpeg_content_type(self):
        import asyncio
        from unittest import mock
        from sauron import net
        from sauron.config import Config

        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=bytes(32), api_key="mock")
        client = protect.Protect(cfg, "127.0.0.1")
        client.http.request = mock.AsyncMock(
            return_value=net.Response(200, [(b"content-type", b"image/svg+xml")], _make_jpeg(8, 8))
        )
        with self.assertRaisesRegex(protect.BadResponse, "content type"):
            asyncio.run(client.snapshot("cam-a"))

    def test_clean_text_strips_control_chars_and_bounds_length(self):
        self.assertEqual(protect.clean_text("  Front\x1b\n\tDoor  "), "FrontDoor")
        self.assertEqual(protect.clean_text("a" * 500), "a" * protect.MAX_TEXT)
        self.assertIsNone(protect.clean_text("\x00\x1b\n   "))
        self.assertIsNone(protect.clean_text(123))
        self.assertIsNone(protect.clean_text("\x00" * 50000 + "tail"))

    def test_cameras_cap_and_text_sanitization(self):
        import asyncio
        import json
        from unittest import mock
        from sauron import net
        from sauron.config import Config

        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=bytes(32), api_key="mock")
        client = protect.Protect(cfg, "127.0.0.1")
        payload = [
            {"id": f"cam-{i}", "name": f"  Cam\x1b{i}\n", "state": "CONNECTED\r\n", "type": "UVC\x07"}
            for i in range(protect.MAX_CAMERAS + 25)
        ]
        client.http.request = mock.AsyncMock(
            return_value=net.Response(200, [], json.dumps(payload).encode())
        )
        cameras = asyncio.run(client.cameras())
        self.assertEqual(len(cameras), protect.MAX_CAMERAS)
        self.assertEqual(cameras[0].name, "Cam0")
        self.assertEqual(cameras[0].state, "CONNECTED")
        self.assertEqual(cameras[0].model, "UVC")

        client.http.request = mock.AsyncMock(
            return_value=net.Response(200, [], json.dumps({"applicationVersion": "6.1.0\n\x1b"}).encode())
        )
        self.assertEqual(asyncio.run(client.version()), "6.1.0")
        client.http.request = mock.AsyncMock(
            return_value=net.Response(200, [], json.dumps({"applicationVersion": "\x1b\n"}).encode())
        )
        with self.assertRaises(protect.BadResponse):
            asyncio.run(client.version())

        err_body = json.dumps({"error": "bad\x1b\n" + ("x" * 400)}).encode()
        err_text = protect._api_error(err_body)
        self.assertTrue(err_text.startswith(": bad"))
        self.assertNotIn("\x1b", err_text)
        self.assertNotIn("\n", err_text)
        self.assertLessEqual(len(err_text), protect.MAX_ERROR_TEXT + 2)


if __name__ == "__main__":
    unittest.main()
