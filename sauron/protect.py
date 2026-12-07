"""UniFi Protect Integration API client: REST calls and websocket subscriptions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from . import config as config_mod
from . import event_log, net
from .config import Config

REQUEST_TIMEOUT = 20.0
LIVENESS_TIMEOUT = 3.0
SNAPSHOT_TIMEOUT = 6.0
SNAPSHOT_MAX_BYTES = 8 * 1024 * 1024
SNAPSHOT_MAX_DIM = 4096
SNAPSHOT_MAX_PIXELS = 4096 * 2160
SNAPSHOT_MAX_SCANS = 12
MAX_CAMERAS = 128
MAX_TEXT = 128
MAX_ERROR_TEXT = 200
CONNECT_TIMEOUT = 3.0
SUMMARY_MAX = 120
PIN_HINT = "Pin your console's certificate: open the Sauron panel and set it up again"
_JPEG_SOF = frozenset({0xC0, 0xC1, 0xC2})
_JPEG_STANDALONE = frozenset({0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7})
_JPEG_MAX_MARKERS = 256
_JPEG_ENTROPY = re.compile(rb"(?:[^\xff]++|\xff++[\x00\xd0-\xd7])*+")
_JPEG_FF_RUN = re.compile(rb"\xff+")


class AuthError(Exception):
    def __str__(self) -> str:
        return "API key rejected (401)"


class HttpError(Exception):
    def __init__(self, path: str, status: int, message: str = ""):
        self.path, self.status, self.message = path, status, message
        super().__init__(f"{path}: HTTP {status}{message}")


class BadResponse(Exception):
    """The console answered with something that isn't the expected JSON."""


def validate_jpeg(
    data: bytes,
    max_bytes: int = SNAPSHOT_MAX_BYTES,
    max_dim: int = SNAPSHOT_MAX_DIM,
    max_pixels: int = SNAPSHOT_MAX_PIXELS,
    max_scans: int = SNAPSHOT_MAX_SCANS,
) -> tuple[int, int]:
    """Verifies `data` is a bounded baseline/extended/progressive JPEG before image decoding."""
    if not data:
        raise BadResponse("empty snapshot")
    if len(data) > max_bytes:
        raise BadResponse(f"snapshot exceeds {max_bytes} bytes")
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        raise BadResponse("snapshot is not a JPEG image")
    pos = 2
    size = len(data)
    dims: tuple[int, int] | None = None
    components = 0
    progressive = False
    scans = 0
    for _ in range(_JPEG_MAX_MARKERS):
        ff_run = _JPEG_FF_RUN.match(data, pos)
        if ff_run is None:
            raise BadResponse("invalid JPEG marker stream")
        pos = ff_run.end()
        if pos >= size:
            raise BadResponse("truncated JPEG header")
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            if dims is None or scans == 0:
                raise BadResponse("JPEG missing image data")
            return dims
        if marker in _JPEG_STANDALONE:
            continue
        if marker in (0x00, 0x01, 0xD8, 0xDC, 0xDE):
            raise BadResponse("unexpected JPEG marker")
        if pos + 2 > size:
            raise BadResponse("truncated JPEG segment")
        seg_len = int.from_bytes(data[pos: pos + 2], "big")
        if seg_len < 2 or pos + seg_len > size:
            raise BadResponse("invalid JPEG segment length")
        if marker == 0xDA:
            if dims is None or seg_len < 6:
                raise BadResponse("JPEG missing frame header")
            scan_components = data[pos + 2]
            if not 1 <= scan_components <= components or seg_len != 6 + 2 * scan_components:
                raise BadResponse("invalid JPEG scan header")
            scans += 1
            scan_limit = max_scans if progressive else min(max_scans, components)
            if scans > scan_limit:
                raise BadResponse(f"too many JPEG scans ({scans} > {scan_limit})")
            pos += seg_len
            entropy = _JPEG_ENTROPY.match(data, pos)
            pos = entropy.end() if entropy is not None else pos
            if pos >= size:
                return dims
            ff_run = _JPEG_FF_RUN.match(data, pos)
            if ff_run is None or ff_run.end() >= size:
                return dims
            pos = ff_run.end() - 1
            continue
        if marker in _JPEG_SOF:
            if dims is not None:
                raise BadResponse("multiple JPEG frame headers")
            if seg_len < 8:
                raise BadResponse("invalid JPEG frame header")
            precision = data[pos + 2]
            height = int.from_bytes(data[pos + 3: pos + 5], "big")
            width = int.from_bytes(data[pos + 5: pos + 7], "big")
            components = data[pos + 7]
            if precision not in (8, 12) or components not in (1, 3, 4) or seg_len != 8 + 3 * components:
                raise BadResponse("unsupported JPEG frame format")
            if width <= 0 or height <= 0 or width > max_dim or height > max_dim or width * height > max_pixels:
                raise BadResponse(f"snapshot dimensions {width}x{height} exceed limit")
            dims = (width, height)
            progressive = marker == 0xC2
        elif 0xC0 <= marker <= 0xCF and marker != 0xC4:
            raise BadResponse("unsupported JPEG compression format")
        pos += seg_len
    raise BadResponse("too many JPEG markers")


def clean_text(value, limit: int = MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    chars: list[str] = []
    for ch in value[: max(limit * 8, 1024)]:
        if ch.isprintable():
            if not chars and ch.isspace():
                continue
            chars.append(ch)
            if len(chars) >= limit:
                break
    return "".join(chars).rstrip() or None


@dataclass
class Camera:
    id: str
    name: str | None = None
    state: str | None = None
    model: str | None = None
    feature_flags: dict = field(default_factory=dict)

    @classmethod
    def from_json(cls, item: dict) -> Camera:
        flags = item.get("featureFlags")
        return cls(
            id=str(item.get("id", "")),
            name=clean_text(item.get("name")),
            state=clean_text(item.get("state")),
            model=clean_text(item.get("type")),
            feature_flags=flags if isinstance(flags, dict) else {},
        )

    @property
    def display_name(self) -> str:
        for candidate in (self.name, self.model):
            if candidate and candidate.strip():
                return candidate
        return self.id

    @property
    def online(self) -> bool:
        return self.state == "CONNECTED"

    @property
    def full_hd_snapshot(self) -> bool:
        """Whether `highQuality=true` snapshots work (Protect answers 400 without it)."""
        return self.feature_flags.get("supportFullHdSnapshot") is True

    def kinds(self) -> list[str]:
        """Detection kinds this camera can produce."""
        kinds = event_log.normalize_kinds(self.feature_flags.get("smartDetectTypes"))
        if self.feature_flags.get("smartDetectAudioTypes") and "audio" not in kinds:
            kinds.append("audio")
        if "motion" not in kinds:
            kinds.append("motion")
        if "doorbell" in (self.model or "").lower() and "ring" not in kinds:
            kinds.append("ring")
        return kinds


def sorted_cameras(cameras: list[Camera]) -> list[Camera]:
    return sorted(cameras, key=lambda c: (c.display_name.lower(), c.id))


def resolve(cameras: list[Camera], query: str) -> Camera:
    """A camera by id, case-insensitive name, or unique case-insensitive name prefix."""
    for camera in cameras:
        if camera.id == query:
            return camera
    lowered = query.lower()
    quoted = json.dumps(lowered, ensure_ascii=False)
    for camera in cameras:
        if camera.display_name.lower() == lowered:
            return camera
    matches = [c for c in cameras if c.display_name.lower().startswith(lowered)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise LookupError(f"no camera matches {quoted}")
    names = ", ".join(c.display_name for c in matches)
    raise LookupError(f"{quoted} is ambiguous: {names}")


class Protect:
    """Client for one address of the console. A session's REST calls, websockets and stream URLs
    all go to this address; the console's identity stays the configured `host`."""

    def __init__(self, config: Config, address: str):
        self.config = config
        self.address = address
        self.base = config_mod.base_url(address)
        parts = urlsplit(self.base)
        self.scheme = parts.scheme
        self.hostname = parts.hostname or ""
        self.endpoint = net.Endpoint.of(self.base)
        self.console_id = config_mod.console_id(config.host)
        self.fallback = address != config.host
        if self.scheme != "https":
            raise ValueError("host URL must use https://")
        if self.fallback and config.pin is None:
            raise ValueError("fallback address requires a pinned certificate (`cert_sha256`)")
        self.http = net.HttpClient(self.endpoint, config.pin, CONNECT_TIMEOUT)

    @property
    def via(self) -> str | None:
        return self.address if self.fallback else None

    @property
    def security(self) -> str:
        return "certificate pinned" if self.config.pin else "certificate trusted"

    @property
    def origin(self) -> str:
        """`scheme://host[:port]` for the UniFi OS (non-integration) endpoints."""
        parts = urlsplit(self.base)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    @property
    def api_path(self) -> str:
        return urlsplit(self.base).path

    def _key_header(self) -> list[tuple[str, str]]:
        return [("X-API-KEY", self.config.api_key)] if self.config.api_key else []

    async def probe(self) -> int:
        """Status of an unauthenticated meta/info: 401 means a Protect console answered."""
        response = await self.http.request("GET", self.api_path + "/v1/meta/info",
                                           timeout=LIVENESS_TIMEOUT * 2)
        return response.status

    async def alive(self) -> None:
        await self._request("GET", "/v1/meta/info", timeout=LIVENESS_TIMEOUT)

    async def _request_response(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float = REQUEST_TIMEOUT,
        max_body: int = net.MAX_BODY,
    ) -> net.Response:
        headers = self._key_header()
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers = headers + [("Content-Type", "application/json")]
        response = await self.http.request(
            method, self.api_path + path, headers, data, timeout, max_body=max_body
        )
        if response.status == 401:
            raise AuthError()
        if not 200 <= response.status < 300:
            raise HttpError(path.split("?")[0], response.status, _api_error(response.body))
        return response

    async def _request(self, method: str, path: str, body: dict | None = None,
                       timeout: float = REQUEST_TIMEOUT) -> bytes:
        return (await self._request_response(method, path, body, timeout)).body

    async def _json(self, path: str, body: dict | None = None, method: str = "GET"):
        data = await self._request(method, path, body)
        try:
            return json.loads(data)
        except ValueError:
            raise BadResponse(f"{path}: unexpected response") from None

    async def version(self) -> str:
        """Protect's version; also proves the key."""
        info = await self._json("/v1/meta/info")
        ver = clean_text(info.get("applicationVersion")) if isinstance(info, dict) else None
        if not ver:
            raise BadResponse("/v1/meta/info: unexpected response")
        return ver

    async def cameras(self) -> list[Camera]:
        items = await self._json("/v1/cameras")
        if not isinstance(items, list):
            raise BadResponse("/v1/cameras: unexpected response")
        result: list[Camera] = []
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                result.append(Camera.from_json(item))
                if len(result) >= MAX_CAMERAS:
                    break
        return result

    async def snapshot(self, camera: str, high_quality: bool = False) -> bytes:
        flag = "true" if high_quality else "false"
        response = await self._request_response(
            "GET",
            f"/v1/cameras/{quote(camera, safe='')}/snapshot?highQuality={flag}",
            timeout=SNAPSHOT_TIMEOUT,
            max_body=SNAPSHOT_MAX_BYTES,
        )
        media = (response.header("content-type") or "").split(";", 1)[0].strip().lower()
        if media not in ("image/jpeg", "image/jpg"):
            raise BadResponse(f"unexpected snapshot content type {media or 'missing'!r}")
        validate_jpeg(response.body)
        return response.body

    async def stream_url(self, camera: str, quality: str) -> str:
        """The validated RTSPS URL for `quality`, creating the stream when it doesn't exist yet."""
        path = f"/v1/cameras/{quote(camera, safe='')}/rtsps-stream"
        streams = await self._json(path)
        raw = streams.get(quality) if isinstance(streams, dict) else None
        if not isinstance(raw, str):
            created = await self._json(path, {"qualities": [quality]}, method="POST")
            raw = created.get(quality) if isinstance(created, dict) else None
        if not isinstance(raw, str):
            raise BadResponse(f"console returned no {quality} stream")
        try:
            return fixup_stream_url(raw, self.hostname)
        except ValueError as err:
            raise BadResponse(str(err)) from None

    async def subscribe(self, topic: str) -> net.WebSocket:
        url = f"wss://{self.endpoint.authority}{self.api_path}/v1/subscribe/{topic}"
        try:
            return await net.WebSocket.connect(url, self.config.pin, self._key_header())
        except net.WsHttpError as err:
            if err.status == 401:
                raise AuthError() from None
            raise

    async def close(self) -> None:
        await self.http.close()


def _api_error(body: bytes) -> str:
    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return ""
    cleaned = clean_text(error, MAX_ERROR_TEXT)
    return f": {cleaned}" if cleaned else ""


def fixup_stream_url(url: str, hostname: str) -> str:
    """Drops `enableSrtp` (signaling and media ride inside TLS over TCP) and points the URL at the
    console, keeping its port. The URL goes straight to the player, so only `rtsps://` is accepted."""
    parts = urlsplit(url)
    if parts.scheme != "rtsps" or not parts.hostname:
        raise ValueError("stream URL must be rtsps://")
    host = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host}:{parts.port}" if parts.port else host
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "enableSrtp"]
    return urlunsplit(("rtsps", netloc, parts.path, urlencode(query), ""))


# ------------------------------------------------------------------------------ failures


def outcome(err: BaseException) -> str:
    """What happened at one address, in words short enough for the bar."""
    if isinstance(err, AuthError):
        return "API key rejected"
    if isinstance(err, net.Rejection):
        return "not your console (certificate mismatch)" if err.kind == "mismatch" else "untrusted certificate"
    if isinstance(err, net.TransportError):
        message = str(err)
        return "TLS handshake failed" if message.startswith("TLS handshake failed") else "no answer"
    if isinstance(err, HttpError):
        return f"HTTP {err.status}"
    if isinstance(err, BadResponse):
        return "unexpected response"
    return str(err) or type(err).__name__


def truncate(text: str, limit: int = SUMMARY_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class Attempt:
    address: str
    error: BaseException

    @property
    def outcome(self) -> str:
        return outcome(self.error)


class ConnectError(Exception):
    """Every address failed. `failure` is "auth", "untrusted" or "offline"."""

    def __init__(self, attempts: list[Attempt]):
        self.attempts = attempts
        super().__init__(self.message)

    @property
    def failure(self) -> str:
        if any(isinstance(a.error, AuthError) for a in self.attempts):
            return "auth"
        if any(isinstance(a.error, net.Rejection) and a.error.kind == "untrusted" for a in self.attempts):
            return "untrusted"
        return "offline"

    def summary(self) -> str:
        return truncate(" · ".join(f"{a.address}: {a.outcome}" for a in self.attempts))

    @property
    def message(self) -> str:
        return {"auth": str(AuthError()), "untrusted": PIN_HINT}.get(self.failure) or self.summary()


def failure_message(address: str, err: BaseException) -> str:
    return truncate(f"{address}: {outcome(err)}")


async def connect(config: Config) -> tuple[Protect, str]:
    """Tries `host`, then each fallback; the first that answers meta/info with the key is the
    session's address. A rejected key stops the search."""
    attempts = []
    for address in config.addresses():
        client = None
        try:
            client = Protect(config, address)
            return client, await client.version()
        except (net.TransportError, AuthError, HttpError, BadResponse, ValueError) as err:
            if client:
                await client.close()
            attempts.append(Attempt(address, err))
            if isinstance(err, AuthError):
                break
    raise ConnectError(attempts)
