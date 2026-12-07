"""`sauron live <camera>`: the viewer process. Focuses an open viewer for the camera, else plays
Protect's private livestream (instant start) or, failing that, the RTSPS stream."""

from __future__ import annotations

import asyncio
import hmac
import os
import shutil
import ssl
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import hypr, keyring, net, private_api, protect
from .config import Config

# Protect sends a fragment every 100 ms; this much silence means the stream is dead.
LIVESTREAM_SILENCE = 10.0
LIVESTREAM_MAX_MESSAGE = 8 * 1024 * 1024
LIVESTREAM_MAX_SEGMENT = 8 * 1024 * 1024
RELAY_CONNECT_TIMEOUT = 10.0

# Livestream frames are `[type u8][length u24 BE][payload]` and may span websocket messages
# (hjdhjd/unifi-protect src/transport/livestream-session.ts).
TIMESTAMP, BEGIN, INIT, MOOF, VIDEO, AUDIO, MDAT, END = 247, 249, 250, 251, 252, 253, 254, 255
_PART = {MOOF: 0, MDAT: 1, VIDEO: 2, AUDIO: 3}


class Demux:
    """Reassembles the livestream into plain fMP4: the init segment (ftyp+moov) once, then each
    media segment as moof, mdat, video, audio (the order the controller uses)."""

    def __init__(self, max_segment: int = LIVESTREAM_MAX_SEGMENT):
        if isinstance(max_segment, bool) or not isinstance(max_segment, int) or max_segment <= 0:
            raise ValueError("max_segment must be a positive integer")
        self.max_segment = max_segment
        self.pending = bytearray()
        self.parts = [bytearray() for _ in range(4)]
        self._segment_bytes = 0
        self.init_sent = False

    def _clear_parts(self) -> None:
        for part in self.parts:
            part.clear()
        self._segment_bytes = 0

    def _reset(self) -> None:
        self.pending.clear()
        self._clear_parts()

    def push(self, message: bytes) -> bytes:
        out = bytearray()
        step = self.max_segment + 4
        for start in range(0, len(message), step):
            self.pending += message[start: start + step]
            offset = 0
            while offset + 4 <= len(self.pending):
                kind = self.pending[offset]
                length = int.from_bytes(self.pending[offset + 1: offset + 4], "big")
                if kind < TIMESTAMP:
                    # Lost frame sync: drop what we have and resynchronise on a later message.
                    self._reset()
                    return bytes(out)
                if length > self.max_segment:
                    self._reset()
                    raise ValueError(f"livestream frame exceeds {self.max_segment} bytes")
                if offset + 4 + length > len(self.pending):
                    break
                payload = self.pending[offset + 4: offset + 4 + length]
                if kind == INIT and not self.init_sent:
                    out += payload
                    self.init_sent = True
                elif kind == BEGIN:
                    self._clear_parts()
                elif kind in _PART:
                    if self._segment_bytes + length > self.max_segment:
                        self._reset()
                        raise ValueError(f"livestream segment exceeds {self.max_segment} bytes")
                    self.parts[_PART[kind]] += payload
                    self._segment_bytes += length
                elif kind == END:
                    for part in self.parts:
                        if self.init_sent:
                            out += part
                    self._clear_parts()
                offset += 4 + length
            del self.pending[:offset]
        return bytes(out)


def player_command(
    player: list[str],
    title: str,
    url: str | None,
    tls_args: list[str] | tuple[str, ...] = (),
) -> tuple[list[str], bool]:
    """The player's argv, and whether the URL goes in on stdin. With `url` None the player reads
    fMP4 from stdin. RTSPS URLs require mpv with pinned mTLS relay arguments and go on stdin so the
    camera's access token never appears on the command line."""
    argv = list(player)
    is_mpv = os.path.basename(argv[0]) == "mpv"
    if is_mpv:
        argv.append(f"--title={title}")
    if url is None:
        return argv + ["-"], False
    if urlsplit(url).scheme != "rtsps":
        raise ValueError("stream URL must be rtsps://")
    if not is_mpv:
        raise ValueError(
            "RTSPS live view requires mpv to enforce certificate pinning "
            "(enable instant live video to use another player)"
        )
    if not tls_args:
        raise ValueError("RTSPS live view requires relay TLS arguments")
    return argv + [*tls_args, "--playlist=-"], True


async def spawn_player(
    player: list[str],
    title: str,
    url: str | None,
    tls_args: list[str] | tuple[str, ...] = (),
):
    argv, url_on_stdin = player_command(player, title, url, tls_args)
    piped = url is None or url_on_stdin
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if piped else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            process_group=0,  # outlives us when we exit
        )
    except OSError as err:
        raise RuntimeError(f"cannot start player `{argv[0]}`: {err.strerror or err}") from None
    if url_on_stdin:
        process.stdin.write(f"{url}\n".encode())
        await process.stdin.drain()
        process.stdin.close()
    return process


async def _loopback_cert(directory: Path, name: str) -> tuple[Path, Path]:
    cert = directory / f"{name}.crt"
    key = directory / f"{name}.key"
    try:
        process = await asyncio.create_subprocess_exec(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", str(key), "-out", str(cert),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(process.communicate(), 10)
    except (OSError, TimeoutError) as err:
        raise RuntimeError(f"cannot start authenticated RTSPS relay: openssl unavailable ({err})") from None
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip()
        raise RuntimeError(f"cannot start authenticated RTSPS relay: openssl failed ({detail})")
    os.chmod(cert, 0o600)
    os.chmod(key, 0o600)
    return cert, key


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(net.READ_SIZE):
            writer.write(chunk)
            await writer.drain()
    except (OSError, ssl.SSLError, asyncio.CancelledError):
        pass
    finally:
        await net.close_stream(writer)


class _PinnedRtspsRelay:
    """Forwards one mTLS loopback connection from mpv directly onto a single verified upstream TLS
    socket opened by `net.open_stream`, keeping console pin enforcement bound to the token-bearing
    connection."""

    def __init__(
        self,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
        temp_dir: Path,
        server_crt: Path,
        client_crt: Path,
        client_key: Path,
        client_digest: bytes,
    ):
        self._upstream_reader = upstream_reader
        self._upstream_writer = upstream_writer
        self._temp_dir = temp_dir
        self.server_crt = server_crt
        self.client_crt = client_crt
        self.client_key = client_key
        self._client_digest = client_digest
        self._server: asyncio.Server | None = None
        self.port = 0
        self._claimed = False
        self._local_writer: asyncio.StreamWriter | None = None
        self._bridge: asyncio.Future | None = None
        self.connected: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    @classmethod
    async def open(cls, host: str, port: int, pin: bytes | None, timeout: float) -> _PinnedRtspsRelay:
        upstream_reader, upstream_writer = await net.open_stream(
            net.Endpoint("https", host, port), pin, timeout, alpn=False
        )
        temp_dir: Path | None = None
        try:
            temp_dir = Path(tempfile.mkdtemp(prefix="sauron-rtsps-"))
            os.chmod(temp_dir, 0o700)
            server_crt, server_key = await _loopback_cert(temp_dir, "server")
            client_crt, client_key = await _loopback_cert(temp_dir, "client")
            client_digest = net.sha256(ssl.PEM_cert_to_DER_cert(client_crt.read_text()))
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            server_ctx.load_cert_chain(server_crt, server_key)
            server_ctx.load_verify_locations(cafile=str(client_crt))
            server_ctx.verify_mode = ssl.CERT_REQUIRED
            relay = cls(
                upstream_reader, upstream_writer, temp_dir,
                server_crt, client_crt, client_key, client_digest,
            )
            server = await asyncio.start_server(
                relay._accept, "127.0.0.1", 0, ssl=server_ctx, limit=net.READ_SIZE
            )
            relay._server = server
            relay.port = server.sockets[0].getsockname()[1]
            return relay
        except BaseException:
            await net.close_stream(upstream_writer)
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    def local_url(self, remote_url: str) -> str:
        parts = urlsplit(remote_url)
        return urlunsplit(("rtsps", f"127.0.0.1:{self.port}", parts.path, parts.query, ""))

    def mpv_tls_args(self) -> list[str]:
        return [
            "--tls-verify=yes",
            f"--tls-ca-file={self.server_crt}",
            f"--tls-cert-file={self.client_crt}",
            f"--tls-key-file={self.client_key}",
            "--rtsp-transport=tcp",
        ]

    def _drop_files(self) -> None:
        shutil.rmtree(self._temp_dir, ignore_errors=True)

    async def _accept(self, local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter) -> None:
        ssl_object = local_writer.get_extra_info("ssl_object")
        peer_der = ssl_object.getpeercert(binary_form=True) if ssl_object else None
        if self._claimed or not peer_der or not hmac.compare_digest(net.sha256(peer_der), self._client_digest):
            await net.close_stream(local_writer)
            return
        self._claimed = True
        if self._server is not None:
            self._server.close()
        self._drop_files()
        self._local_writer = local_writer
        if not self.connected.done():
            self.connected.set_result(None)
        self._bridge = asyncio.gather(
            _pipe(local_reader, self._upstream_writer),
            _pipe(self._upstream_reader, local_writer),
            return_exceptions=True,
        )
        await self._bridge

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._bridge is not None and not self._bridge.done():
            self._bridge.cancel()
            await asyncio.gather(self._bridge, return_exceptions=True)
        if self._local_writer is not None:
            await net.close_stream(self._local_writer)
        await net.close_stream(self._upstream_writer)
        if self._server is not None:
            try:
                async with asyncio.timeout(1):
                    await self._server.wait_closed()
            except TimeoutError:
                pass
        self._drop_files()


async def _focus_open_viewer(title: str) -> bool:
    for window in await hypr.clients():
        if window.get("title") == title:
            address = window.get("address")
            if isinstance(address, str):
                await hypr.focus(f"address:{address}")
                return True
    return False


async def _focus_when_mapped(pid: int) -> None:
    try:
        await hypr.focus_when_mapped(pid)
    except (RuntimeError, OSError) as err:
        print(f"sauron: {err}", file=sys.stderr)


async def instant(config: Config, client: protect.Protect, camera: protect.Camera,
                  title: str) -> bool:
    """Plays the private livestream. False: instant live isn't set up (no password). Raises when
    it failed before any video reached the player, so RTSPS can take over."""
    password = await keyring.lookup(client.console_id, config.username)
    if not password:
        return False
    api = private_api.PrivateApi(client, config.username, password)
    url = await api.livestream_url(camera.id, private_api.channel(config.live_quality))
    socket = await net.WebSocket.connect(url, config.pin, max_size=LIVESTREAM_MAX_MESSAGE)
    player = await spawn_player(list(config.player), title, None)
    focus = asyncio.create_task(_focus_when_mapped(player.pid))
    demux = Demux(LIVESTREAM_MAX_SEGMENT)
    fed = False
    ended: BaseException | None = None
    player_gone = asyncio.create_task(player.wait())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LIVESTREAM_SILENCE
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                ended = RuntimeError(f"livestream silent for {LIVESTREAM_SILENCE:g}s")
                break
            receive = asyncio.create_task(socket.recv())
            done, _ = await asyncio.wait({receive, player_gone}, timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if player_gone in done:
                receive.cancel()
                return True  # the viewer closed its window
            if not done:
                receive.cancel()
                ended = RuntimeError(f"livestream silent for {LIVESTREAM_SILENCE:g}s")
                break
            try:
                message = receive.result()
            except net.WsClosed:
                break
            except net.TransportError as err:
                ended = err
                break
            if isinstance(message, str):
                continue
            try:
                out = demux.push(message)
            except ValueError as err:
                ended = err
                break
            if not out:
                continue
            deadline = loop.time() + LIVESTREAM_SILENCE
            try:
                player.stdin.write(out)
                await player.stdin.drain()
                fed = True
            except (BrokenPipeError, ConnectionResetError):
                return True
    finally:
        await socket.close()
    if not fed:
        focus.cancel()
        player.kill()
        await player.wait()
        raise ended or RuntimeError("livestream closed before any video arrived")
    if ended:
        print(f"sauron: {ended}", file=sys.stderr)
    # End of stream: let the player show the last frames and exit on its own.
    player.stdin.close()
    await player_gone
    return True


async def rtsps(config: Config, client: protect.Protect, camera: protect.Camera, title: str) -> None:
    if os.path.basename(config.player[0]) != "mpv":
        raise RuntimeError(
            "RTSPS live view requires mpv to enforce certificate pinning "
            "(enable instant live video to use another player)"
        )
    try:
        url = await client.stream_url(camera.id, config.live_quality)
    except Exception as err:
        raise RuntimeError(f"cannot get {config.live_quality} stream for {camera.display_name}: {err}") from err
    url = protect.fixup_stream_url(url, client.hostname)
    port = urlsplit(url).port or 322
    try:
        relay = await _PinnedRtspsRelay.open(client.hostname, port, config.pin, protect.CONNECT_TIMEOUT)
    except (net.TransportError, ValueError) as err:
        raise RuntimeError(
            f"cannot verify TLS for {camera.display_name} RTSPS stream: {protect.outcome(err)}"
        ) from None
    player = None
    focus = None
    try:
        player = await spawn_player(
            list(config.player), title, relay.local_url(url), relay.mpv_tls_args()
        )
        focus = asyncio.create_task(_focus_when_mapped(player.pid))
        exited = asyncio.create_task(player.wait())
        done, _ = await asyncio.wait(
            {relay.connected, exited},
            timeout=RELAY_CONNECT_TIMEOUT,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if relay.connected not in done:
            if exited not in done:
                player.kill()
            code = await exited
            raise RuntimeError(
                f"player exited ({code})" if exited in done else "player did not connect to RTSPS relay"
            )
        code = await exited
        if code != 0:
            raise RuntimeError(f"player exited ({code})")
    except BaseException:
        if player is not None and player.returncode is None:
            try:
                player.kill()
            except ProcessLookupError:
                pass
            await player.wait()
        raise
    finally:
        if focus is not None:
            focus.cancel()
        await relay.close()


async def run(config: Config, client: protect.Protect, query: str) -> None:
    cameras = protect.sorted_cameras(await client.cameras())
    camera = protect.resolve(cameras, query)
    title = f"Sauron · {camera.display_name}"
    try:
        if await _focus_open_viewer(title):
            return
    except (RuntimeError, ValueError, OSError) as err:
        print(f"sauron: {err}", file=sys.stderr)
    if config.username:
        try:
            if await instant(config, client, camera, title):
                return
        except Exception as err:  # noqa: BLE001  any failure falls back to RTSPS
            print(f"sauron: instant live failed, using RTSPS: {err}", file=sys.stderr)
    await rtsps(config, client, camera, title)
