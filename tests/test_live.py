import asyncio
import shutil
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import support  # noqa: F401
from sauron import live, protect
from sauron.config import Config
from sauron.live import AUDIO, BEGIN, END, INIT, MDAT, MOOF, TIMESTAMP, VIDEO


def frame(kind: int, payload: bytes) -> bytes:
    return bytes([kind]) + len(payload).to_bytes(3, "big") + payload


def segment(tag: str) -> bytes:
    """A media segment whose frames arrive in a different order than they must be written."""
    return b"".join([
        frame(BEGIN, b""),
        frame(TIMESTAMP, b"\x00\x00\x00\x2a"),
        frame(AUDIO, f"audio{tag}".encode()),
        frame(VIDEO, f"video{tag}".encode()),
        frame(MDAT, f"mdat{tag}".encode()),
        frame(MOOF, f"moof{tag}".encode()),
        frame(END, b""),
    ])


def demux(messages: list[bytes]) -> bytes:
    demuxer = live.Demux()
    return b"".join(demuxer.push(message) for message in messages)


STREAM = frame(INIT, b"INIT") + segment("1") + segment("2")


class DemuxTest(unittest.TestCase):
    def test_writes_init_then_each_segment_as_moof_mdat_video_audio(self):
        self.assertEqual(demux([STREAM]), b"INITmoof1mdat1video1audio1moof2mdat2video2audio2")

    def test_frames_may_span_websocket_messages(self):
        whole = demux([STREAM])
        for size in [1, 3, 5, 17]:
            chunks = [STREAM[i:i + size] for i in range(0, len(STREAM), size)]
            self.assertEqual(demux(chunks), whole, f"chunks of {size}")

        # Nothing is written until the segment's end frame is complete.
        demuxer = live.Demux()
        self.assertEqual(demuxer.push(STREAM[:-5]), b"INITmoof1mdat1video1audio1")
        self.assertEqual(demuxer.push(STREAM[-5:]), b"moof2mdat2video2audio2")

    def test_init_is_written_once_and_media_waits_for_it(self):
        stream = (segment("0") + frame(INIT, b"INIT") + segment("1") + frame(INIT, b"AGAIN")
                  + segment("2"))
        self.assertEqual(demux([stream]), b"INITmoof1mdat1video1audio1moof2mdat2video2audio2")

    def test_begin_discards_a_partial_segment_and_unknown_frames_are_skipped(self):
        stream = frame(INIT, b"INIT") + frame(MOOF, b"stale") + frame(248, b"avc1.640028") + segment("1")
        self.assertEqual(demux([stream]), b"INITmoof1mdat1video1audio1")

    def test_lost_sync_drops_the_message_and_recovers_on_the_next(self):
        # Not a frame type: its "length" would otherwise stall the stream waiting for 16 MiB.
        garbage = frame(MOOF, b"half") + bytes([0x01, 0xFF, 0xFF, 0xFF, 0x00])
        out = demux([frame(INIT, b"INIT"), garbage, segment("1")])
        self.assertEqual(out, b"INITmoof1mdat1video1audio1")

    def test_rejects_frame_exceeding_max_segment_on_header(self):
        demuxer = live.Demux(max_segment=16)
        demuxer.push(frame(INIT, b"INIT") + frame(BEGIN, b"") + frame(MOOF, b"head"))
        oversized_header = bytes([VIDEO]) + (17).to_bytes(3, "big") + b"ab"
        with self.assertRaisesRegex(ValueError, "livestream frame exceeds 16 bytes"):
            demuxer.push(oversized_header)
        self.assertEqual(demuxer.pending, bytearray())
        self.assertTrue(all(len(part) == 0 for part in demuxer.parts))

    def test_rejects_assembled_segment_exceeding_max_segment(self):
        demuxer = live.Demux(max_segment=12)
        self.assertEqual(demuxer.push(frame(INIT, b"INIT")), b"INIT")
        ok = frame(BEGIN, b"") + frame(MOOF, b"123456") + frame(VIDEO, b"abcdef") + frame(END, b"")
        self.assertEqual(demuxer.push(ok + ok), b"123456abcdef123456abcdef")
        demuxer.push(frame(BEGIN, b"") + frame(MOOF, b"123456") + frame(MDAT, b"abcdef"))
        with self.assertRaisesRegex(ValueError, "livestream segment exceeds 12 bytes"):
            demuxer.push(frame(VIDEO, b"!"))
        self.assertEqual(demuxer.pending, bytearray())
        self.assertTrue(all(len(part) == 0 for part in demuxer.parts))

    def test_rejects_non_positive_max_segment(self):
        for bad in (0, -1, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                live.Demux(max_segment=bad)


URL = "rtsps://192.0.2.10:7441/aBcToKeN123"
TLS_ARGS = (
    "--tls-verify=yes",
    "--tls-ca-file=/tmp/server.crt",
    "--tls-cert-file=/tmp/client.crt",
    "--tls-key-file=/tmp/client.key",
    "--rtsp-transport=tcp",
)


class PlayerCommandTest(unittest.TestCase):
    def test_mpv_gets_the_stream_url_on_stdin_not_in_its_arguments(self):
        argv, url_on_stdin = live.player_command(["mpv", "--untimed"], "Sauron", URL, TLS_ARGS)
        self.assertTrue(url_on_stdin)
        # Any local user can read a process's argv, and the URL carries the camera's token.
        self.assertFalse(any("aBcToKeN123" in arg for arg in argv), argv)
        self.assertIn("--tls-verify=yes", argv)
        self.assertIn("--rtsp-transport=tcp", argv)
        self.assertIn("--playlist=-", argv)

    def test_player_command_rejects_plaintext_rtsp_and_missing_tls_args(self):
        for bad in ("rtsp://192.0.2.10:7447/tok", "http://192.0.2.10/tok"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "rtsps://"):
                live.player_command(["mpv"], "Sauron", bad, TLS_ARGS)
        with self.assertRaisesRegex(ValueError, "relay TLS arguments"):
            live.player_command(["mpv"], "Sauron", URL)

    def test_other_players_are_rejected_for_rtsps(self):
        with self.assertRaisesRegex(ValueError, "requires mpv"):
            live.player_command(["vlc"], "Sauron", URL, TLS_ARGS)

    def test_livestream_video_is_read_from_stdin(self):
        argv, url_on_stdin = live.player_command(["mpv"], "Sauron", None)
        self.assertFalse(url_on_stdin)
        self.assertEqual(argv, ["mpv", "--title=Sauron", "-"])
        other_argv, other_stdin = live.player_command(["vlc"], "Sauron", None)
        self.assertFalse(other_stdin)
        self.assertEqual(other_argv, ["vlc", "-"])


class RtspsTlsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = bytearray()
        self.connections = 0

        async def serve(reader, writer):
            self.connections += 1
            try:
                while data := await reader.read(4096):
                    self.received.extend(data)
                    writer.write(b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n")
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            writer.close()

        self.server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=support.server_tls())
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def test_rtsps_rejects_mismatched_certificate_before_spawning_player(self):
        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=bytes(32), api_key="mock")
        client = mock.AsyncMock()
        client.hostname = "127.0.0.1"
        client.stream_url.return_value = f"rtsps://127.0.0.1:{self.port}/secret-tok"
        camera = protect.Camera("cam-1", name="Driveway")
        spawn = mock.AsyncMock()
        with mock.patch.object(live, "spawn_player", spawn):
            with self.assertRaisesRegex(RuntimeError, "certificate mismatch"):
                await live.rtsps(cfg, client, camera, "Sauron · Driveway")
        spawn.assert_not_called()
        self.assertEqual(self.connections, 1)
        self.assertEqual(bytes(self.received), b"")

    async def test_rtsps_rejects_non_mpv_player_before_connecting(self):
        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=support.pin(), api_key="mock", player=("vlc",))
        client = mock.AsyncMock()
        camera = protect.Camera("cam-1", name="Driveway")
        with self.assertRaisesRegex(RuntimeError, "requires mpv"):
            await live.rtsps(cfg, client, camera, "Sauron · Driveway")
        client.stream_url.assert_not_called()
        self.assertEqual(self.connections, 0)

    async def test_rtsps_relays_token_over_the_single_pinned_connection_with_mtls(self):
        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=support.pin(), api_key="mock")
        client = mock.AsyncMock()
        client.hostname = "127.0.0.1"
        client.stream_url.return_value = f"rtsps://127.0.0.1:{self.port}/secret-tok"
        camera = protect.Camera("cam-1", name="Driveway")

        captured: dict[str, object] = {}

        async def fake_spawn(player, title, local_url, tls_args):
            opts = dict(arg.split("=", 1) for arg in tls_args if "=" in arg)
            ca_file = Path(opts["--tls-ca-file"])
            cert_file = Path(opts["--tls-cert-file"])
            key_file = Path(opts["--tls-key-file"])
            temp_dir = ca_file.parent
            self.assertEqual(temp_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
            relay_port = int(local_url.split(":")[2].split("/")[0])

            async def assert_rejected(ctx: ssl.SSLContext) -> None:
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", relay_port, ssl=ctx)
                except (ssl.SSLError, ConnectionError, OSError):
                    return
                try:
                    writer.write(f"OPTIONS {local_url} RTSP/1.0\r\nCSeq: 0\r\n\r\n".encode())
                    await writer.drain()
                    data = await asyncio.wait_for(reader.read(16), 2)
                except (ssl.SSLError, ConnectionError, OSError):
                    return
                finally:
                    writer.close()
                self.assertEqual(data, b"")

            await assert_rejected(ssl.create_default_context(cafile=str(ca_file)))

            with tempfile.TemporaryDirectory() as other_dir:
                bad_crt, bad_key = await live._loopback_cert(Path(other_dir), "rogue")
                rogue_ctx = ssl.create_default_context(cafile=str(ca_file))
                rogue_ctx.load_cert_chain(bad_crt, bad_key)
                await assert_rejected(rogue_ctx)

            self.assertEqual(bytes(self.received), b"")
            self.assertTrue(temp_dir.exists())

            auth_ctx = ssl.create_default_context(cafile=str(ca_file))
            auth_ctx.load_cert_chain(cert_file, key_file)
            lr, lw = await asyncio.open_connection("127.0.0.1", relay_port, ssl=auth_ctx)
            lw.write(f"OPTIONS {local_url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            await lw.drain()
            reply = await asyncio.wait_for(lr.read(4096), 2)
            captured["reply"] = reply
            captured["temp_dir"] = temp_dir
            captured["files_dropped_during_session"] = not temp_dir.exists()
            await assert_rejected(auth_ctx)
            lw.close()

            proc = mock.MagicMock(pid=12345)
            proc.wait = mock.AsyncMock(return_value=0)
            return proc

        with mock.patch.object(live, "spawn_player", fake_spawn), mock.patch.object(
            live, "_focus_when_mapped", mock.AsyncMock()
        ):
            await live.rtsps(cfg, client, camera, "Sauron · Driveway")

        self.assertEqual(self.connections, 1)
        self.assertIn(b"/secret-tok", bytes(self.received))
        self.assertEqual(captured["reply"], b"RTSP/1.0 200 OK\r\nCSeq: 1\r\n\r\n")
        self.assertTrue(captured["files_dropped_during_session"])
        self.assertFalse(captured["temp_dir"].exists())

    async def test_real_mpv_connects_through_pinned_relay_to_self_signed_upstream(self):
        if not shutil.which("mpv"):
            self.skipTest("mpv not installed")
        cfg = Config(
            host="127.0.0.1",
            fallback_hosts=(),
            pin=support.pin(),
            api_key="mock",
            player=("mpv", "--no-config", "--vo=null", "--ao=null"),
        )
        client = mock.AsyncMock()
        client.hostname = "127.0.0.1"
        client.stream_url.return_value = f"rtsps://127.0.0.1:{self.port}/real-mpv-tok"
        camera = protect.Camera("cam-1", name="Driveway")
        with mock.patch.object(live, "_focus_when_mapped", mock.AsyncMock()):
            try:
                await asyncio.wait_for(live.rtsps(cfg, client, camera, "Sauron · Driveway"), 5)
            except (RuntimeError, TimeoutError):
                pass
        self.assertEqual(self.connections, 1)
        self.assertIn(b"OPTIONS rtsps://127.0.0.1:", bytes(self.received))
        self.assertIn(b"/real-mpv-tok RTSP/1.0", bytes(self.received))


class InstantLiveLimitTest(unittest.IsolatedAsyncioTestCase):
    async def _run_instant(self, frames: list[bytes], max_message: int, max_segment: int):
        from websockets.http11 import Request as WsRequest
        from websockets.server import ServerProtocol

        hold = asyncio.Event()
        spawned = asyncio.Event()

        async def serve(reader, writer):
            protocol = ServerProtocol()
            try:
                head = await reader.read(4096)
                protocol.receive_data(head)
                request = next(e for e in protocol.events_received() if isinstance(e, WsRequest))
                protocol.send_response(protocol.accept(request))
                for chunk in protocol.data_to_send():
                    if chunk:
                        writer.write(chunk)
                await writer.drain()
                await spawned.wait()
                for raw in frames:
                    writer.write(raw)
                await writer.drain()
                await hold.wait()
            except (ConnectionError, OSError, StopIteration):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=support.server_tls())
        port = server.sockets[0].getsockname()[1]
        url = f"wss://127.0.0.1:{port}/ws/livestream"
        exited = asyncio.Event()
        player = mock.MagicMock(pid=4321)
        player.stdin = mock.MagicMock()
        player.stdin.drain = mock.AsyncMock()
        player.kill.side_effect = exited.set
        player.wait = mock.AsyncMock(side_effect=exited.wait)

        async def fake_spawn(*_args, **_kwargs):
            spawned.set()
            return player

        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=support.pin(), api_key="mock", username="sauron")
        client = mock.MagicMock(console_id="127.0.0.1", scheme="https")
        camera = protect.Camera("cam-1", name="Driveway")
        try:
            with (
                mock.patch.object(live, "LIVESTREAM_MAX_MESSAGE", max_message),
                mock.patch.object(live, "LIVESTREAM_MAX_SEGMENT", max_segment),
                mock.patch.object(live.keyring, "lookup", mock.AsyncMock(return_value="pw")),
                mock.patch.object(live.private_api.PrivateApi, "livestream_url", mock.AsyncMock(return_value=url)),
                mock.patch.object(live, "spawn_player", fake_spawn),
                mock.patch.object(live, "_focus_when_mapped", mock.AsyncMock()),
            ):
                await asyncio.wait_for(live.instant(cfg, client, camera, "Sauron · Driveway"), 3)
        finally:
            self.last_player = player
            spawned.set()
            hold.set()
            server.close()
            await server.wait_closed()

    async def test_instant_fails_and_kills_player_on_oversized_websocket_frame(self):
        from websockets.frames import Frame, Opcode

        raw = Frame(Opcode.BINARY, b"x" * 65, fin=True).serialize(mask=False)
        with self.assertRaisesRegex(live.net.TransportError, "websocket protocol error"):
            await self._run_instant([raw], max_message=64, max_segment=128)
        self.last_player.kill.assert_called_once()

    async def test_instant_fails_and_kills_player_on_oversized_segment(self):
        from websockets.frames import Frame, Opcode

        chunks = [
            Frame(Opcode.BINARY, frame(BEGIN, b"") + frame(VIDEO, b"a" * 16), fin=True).serialize(mask=False),
            Frame(Opcode.BINARY, frame(VIDEO, b"b" * 17), fin=True).serialize(mask=False),
        ]
        with self.assertRaisesRegex(ValueError, "livestream segment exceeds 32 bytes"):
            await self._run_instant(chunks, max_message=1024, max_segment=32)
        self.last_player.kill.assert_called_once()

    async def test_instant_times_out_when_only_non_media_frames_arrive(self):
        from websockets.frames import Frame, Opcode
        from websockets.http11 import Request as WsRequest
        from websockets.server import ServerProtocol

        stop = asyncio.Event()
        spawned = asyncio.Event()

        async def serve(reader, writer):
            protocol = ServerProtocol()
            try:
                head = await reader.read(4096)
                protocol.receive_data(head)
                request = next(e for e in protocol.events_received() if isinstance(e, WsRequest))
                protocol.send_response(protocol.accept(request))
                for chunk in protocol.data_to_send():
                    if chunk:
                        writer.write(chunk)
                await writer.drain()
                await spawned.wait()
                while not stop.is_set():
                    writer.write(Frame(Opcode.TEXT, b"keepalive", fin=True).serialize(mask=False))
                    writer.write(Frame(Opcode.BINARY, frame(BEGIN, b""), fin=True).serialize(mask=False))
                    await writer.drain()
                    await asyncio.sleep(0.03)
            except (ConnectionError, OSError, StopIteration):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=support.server_tls())
        port = server.sockets[0].getsockname()[1]
        url = f"wss://127.0.0.1:{port}/ws/livestream"
        exited = asyncio.Event()
        player = mock.MagicMock(pid=4321)
        player.stdin = mock.MagicMock()
        player.stdin.drain = mock.AsyncMock()
        player.kill.side_effect = exited.set
        player.wait = mock.AsyncMock(side_effect=exited.wait)

        async def fake_spawn(*_args, **_kwargs):
            spawned.set()
            return player

        cfg = Config(host="127.0.0.1", fallback_hosts=(), pin=support.pin(), api_key="mock", username="sauron")
        client = mock.MagicMock(console_id="127.0.0.1", scheme="https")
        camera = protect.Camera("cam-1", name="Driveway")
        try:
            with (
                mock.patch.object(live, "LIVESTREAM_SILENCE", 0.15),
                mock.patch.object(live.keyring, "lookup", mock.AsyncMock(return_value="pw")),
                mock.patch.object(live.private_api.PrivateApi, "livestream_url", mock.AsyncMock(return_value=url)),
                mock.patch.object(live, "spawn_player", fake_spawn),
                mock.patch.object(live, "_focus_when_mapped", mock.AsyncMock()),
            ):
                with self.assertRaisesRegex(RuntimeError, "livestream silent"):
                    await asyncio.wait_for(live.instant(cfg, client, camera, "Sauron · Driveway"), 3)
            player.kill.assert_called_once()
        finally:
            stop.set()
            spawned.set()
            server.close()
            await server.wait_closed()


class HyprTest(unittest.IsolatedAsyncioTestCase):
    async def test_focus_rejects_invalid_selectors_without_calling_hyprctl(self):
        from sauron import hypr

        called = mock.AsyncMock(return_value=(0, "ok"))
        with mock.patch.object(hypr, "_hyprctl", called):
            for bad in ('pid:1"}); os.execute("id")', "address:evil", "address:0x123g", "", "pid:"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    await hypr.focus(bad)
            called.assert_not_awaited()

            await hypr.focus("pid:123")
            await hypr.focus("address:0x1a2B")
            self.assertEqual(called.await_count, 2)

    async def test_hyprctl_timeout_kills_hung_process(self):
        from sauron import hypr

        hang = asyncio.Event()
        proc = mock.MagicMock()
        proc.communicate = mock.AsyncMock(side_effect=hang.wait)
        proc.kill = mock.MagicMock()
        proc.wait = mock.AsyncMock(return_value=-9)
        with (
            mock.patch.object(hypr, "HYPRCTL_TIMEOUT", 0.05),
            mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=proc)),
        ):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await hypr._hyprctl("-j", "clients")
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
