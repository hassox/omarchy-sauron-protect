"""Desktop notifications through `notify-send`, which talks to Omarchy's notification server."""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from pathlib import Path

from . import event_log

# Notification ids remembered for in-place replacement.
REMEMBERED_IDS = 64
NOTIFY_TIMEOUT = 5.0
# Nerd Font glyph shown by the Omarchy notification daemon.
GLYPH = "\U000f0208"

LABELS = {
    "person": "Person", "vehicle": "Vehicle", "animal": "Animal", "package": "Package",
    "face": "Face", "licensePlate": "License plate", "audio": "Sound", "ring": "Doorbell",
    "motion": "Motion",
}


def label(kind: str) -> str:
    return LABELS.get(kind) or kind[:1].upper() + kind[1:]


def summary(kinds: list[str], camera: str) -> str:
    """`Person, Vehicle · Driveway`."""
    return ", ".join(label(k) for k in kinds) + " · " + camera


def local_hms(ms: int) -> str:
    if not event_log.valid_timestamp_ms(ms):
        raise ValueError(f"timestamp out of range: {ms!r}")
    return time.strftime("%H:%M:%S", time.localtime(ms // 1000))


class Notifier:
    def __init__(self, live_argv: list[str], image_dir: Path | None = None):
        # Clicking a notification runs `<live_argv> <camera id>` (Omarchy's exec-argv hint).
        self.live_argv = live_argv
        self.image_dir = image_dir
        self._ids: OrderedDict[str, int] = OrderedDict()
        self._lock = asyncio.Lock()

    def _validated_image(self, image: str) -> str:
        if any(ch in image for ch in ("\x00", "\n", "\r")):
            raise ValueError("invalid notification image path")
        raw = Path(image)
        if not raw.is_absolute() or ".." in raw.parts or raw.is_symlink():
            raise ValueError("notification image path is not allowed")
        resolved = raw.resolve(strict=False)
        if self.image_dir is not None:
            root = self.image_dir.resolve()
            if resolved.parent != root or resolved.suffix != ".jpg":
                raise ValueError("notification image must be inside the event cache")
            if resolved.exists() and not resolved.is_file():
                raise ValueError("notification image must be a regular file")
        return str(resolved)

    def command(self, event_id: str, camera_id: str, camera_name: str, kinds: list[str],
                start_ms: int, image: str | None) -> list[str]:
        argv = [
            "notify-send", "--print-id", "--app-name=Sauron", "--urgency=normal",
            f"--hint=string:omarchy-glyph:{GLYPH}",
            f"--hint=string:omarchy-exec-argv:{json.dumps([*self.live_argv, camera_id])}",
        ]
        if image:
            argv.append(f"--hint=string:image-path:{self._validated_image(image)}")
        if replaces := self._ids.get(event_id):
            argv.append(f"--replace-id={replaces}")
        # `--` keeps a camera name that starts with a dash from reading as an option.
        return argv + ["--", summary(kinds, camera_name), local_hms(start_ms)]

    async def notify(self, event_id: str, camera_id: str, camera_name: str, kinds: list[str],
                     start_ms: int, image: str | None = None) -> None:
        """Shows the notification for an event, or updates the one already shown."""
        async with self._lock:
            argv = self.command(event_id, camera_id, camera_name, kinds, start_ms, image)
            try:
                process = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
            except OSError as err:
                raise RuntimeError(f"cannot run notify-send: {err.strerror or err}") from None
            try:
                async with asyncio.timeout(NOTIFY_TIMEOUT):
                    stdout, stderr = await process.communicate()
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
                raise RuntimeError(f"notify-send timed out after {NOTIFY_TIMEOUT:g}s") from None
            if process.returncode != 0:
                raise RuntimeError(f"notify-send failed: {stderr.decode(errors='replace').strip()}")
            try:
                notification_id = int(stdout.split()[0])
            except (IndexError, ValueError):
                return
            self._ids.pop(event_id, None)
            self._ids[event_id] = notification_id
            while len(self._ids) > REMEMBERED_IDS:
                self._ids.popitem(last=False)
