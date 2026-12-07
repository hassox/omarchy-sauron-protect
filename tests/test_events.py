"""The daemon's event state machine: what Protect's frames turn into."""

import asyncio
import unittest
from contextlib import ExitStack
from unittest import mock

from tests import fakes, support  # noqa: F401
from sauron import daemon as daemon_mod, protect
from sauron.config import Config
from sauron.daemon import ENDED_REMEMBERED, EVENT_TTL, Events, Filter, OpenEvent

CAMERAS = {"cam-a", "cam-b"}


def full(event_id, event_type="smartDetectZone", camera="cam-a", types=("person",), start=1000, end=None):
    item = {"id": event_id, "type": event_type, "start": start, "device": camera,
            "smartDetectTypes": list(types)}
    if end is not None:
        item["end"] = end
    return item


class Harness:
    def __init__(self, filter=None):
        self.events = Events()
        self.filter = filter or Filter(notify=["person", "vehicle"])
        self.now = 0.0

    def send(self, action, item):
        return self.events.apply(action, item, self.filter, lambda c: c in CAMERAS, self.now)

    def lines(self, action, item):
        return [(c.phase, c.id, c.event.kinds, c.end, c.notify) for c in self.send(action, item)]


class EventsTest(unittest.TestCase):
    def test_add_starts_and_update_with_end_ends(self):
        h = Harness()
        self.assertEqual(h.lines("add", full("e1")), [("start", "e1", ["person"], None, True)])
        self.assertEqual(h.lines("update", {"id": "e1", "end": 2000}),
                         [("end", "e1", ["person"], 2000, False)])
        self.assertEqual(h.events.open, {})

    def test_partial_update_merges_into_the_open_event(self):
        h = Harness()
        h.send("add", full("e1", types=["animal"]))
        # Kinds grew to include one the filter wants: notify now, as an update.
        self.assertEqual(h.lines("update", {"id": "e1", "smartDetectTypes": ["animal", "person"]}),
                         [("update", "e1", ["animal", "person"], None, True)])
        # Same kinds again: nothing to say.
        self.assertEqual(h.lines("update", {"id": "e1", "smartDetectTypes": ["animal", "person"]}), [])
        # A kind the filter already matched doesn't notify twice.
        self.assertEqual(h.lines("update", {"id": "e1", "smartDetectTypes": ["person"]}),
                         [("update", "e1", ["person"], None, False)])

    def test_complete_event_for_an_unseen_id_starts_and_ends(self):
        h = Harness()
        self.assertEqual(h.lines("update", full("e1", end=1500)),
                         [("start", "e1", ["person"], None, True), ("end", "e1", ["person"], 1500, False)])

    def test_frames_after_the_end_are_ignored(self):
        h = Harness()
        h.send("add", full("e1"))
        h.send("update", {"id": "e1", "end": 2000})
        self.assertEqual(h.send("update", {"id": "e1", "smartDetectTypes": ["vehicle"]}), [])
        self.assertEqual(h.send("update", full("e1", end=3000)), [])

    def test_frames_that_cannot_start_an_event_are_dropped(self):
        h = Harness()
        self.assertEqual(h.send("add", {"id": "e1"}), [], "missing type/start/device")
        self.assertEqual(h.send("update", full("e2")), [], "update without an end for an unseen id")
        self.assertEqual(h.send("remove", full("e3")), [], "other actions")
        self.assertEqual(h.send("add", full("e4", event_type="access")), [], "not a camera event type")
        self.assertEqual(h.send("add", full("e5", camera="cam-unknown")), [], "not one of our cameras")
        self.assertEqual(h.send("add", {"type": "motion", "start": 1, "device": "cam-a"}), [], "no id")

    def test_notifications_follow_the_filter(self):
        h = Harness(Filter(notify=["vehicle"], cameras=["cam-b"]))
        self.assertFalse(h.send("add", full("e1", camera="cam-a", types=["vehicle"]))[0].notify)
        self.assertFalse(h.send("add", full("e2", camera="cam-b", types=["person"]))[0].notify)
        self.assertTrue(h.send("add", full("e3", camera="cam-b", types=["vehicle"]))[0].notify)
        self.assertEqual(h.send("add", full("e4", event_type="ring", camera="cam-b"))[0].event.kinds, ["ring"])

    def test_ended_ids_are_remembered_up_to_a_bound(self):
        h = Harness()
        for i in range(ENDED_REMEMBERED + 1):
            h.send("update", full(f"e{i}", end=2000))
        self.assertEqual(len(h.events.ended), ENDED_REMEMBERED)
        self.assertNotIn("e0", h.events.ended)
        # The oldest was forgotten, so a late complete frame for it starts it again.
        self.assertEqual(h.send("update", full("e0", end=2000))[0].phase, "start")

    def test_stale_events_and_disconnects_force_the_end(self):
        h = Harness()
        h.send("add", full("old"))
        h.now = EVENT_TTL - 1
        h.send("add", full("young"))
        h.now = EVENT_TTL + 1
        stale = h.events.end_stale(h.now, 9000)
        self.assertEqual([(c.id, c.phase, c.end, c.forced) for c in stale], [("old", "end", 9000, True)])
        rest = h.events.end_all(9500)
        self.assertEqual([(c.id, c.forced) for c in rest], [("young", True)])
        self.assertEqual(h.events.open, {})

    def test_open_events_evicts_oldest_when_at_capacity(self):
        for bad in (0, -1, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Events(max_open=bad)
        events = Events(max_open=3)
        flt = Filter(notify=["person"])
        for i in range(3):
            events.apply("add", full(f"e{i}", start=1000 + i), flt, lambda c: c in CAMERAS, float(i), 1000 + i)
        changes = events.apply("add", full("e3", start=1003), flt, lambda c: c in CAMERAS, 3.0, 5000)
        self.assertEqual(
            [(c.phase, c.id, c.end, c.forced, c.notify) for c in changes],
            [("end", "e0", 5000, True, False), ("start", "e3", None, False, True)],
        )
        self.assertEqual(list(events.open), ["e1", "e2", "e3"])
        self.assertIn("e0", events.ended)
        closed = events.apply("update", full("e4", start=1004, end=6000), flt, lambda c: c in CAMERAS, 4.0, 6000)
        self.assertEqual([(c.phase, c.id, c.forced) for c in closed], [("start", "e4", False), ("end", "e4", False)])
        self.assertEqual(list(events.open), ["e1", "e2", "e3"])

    def test_unsafe_event_ids_are_rejected(self):
        h = Harness()
        for bad in ("", ".", "..", "../secret", "a/b", "a\\b", "-flag", "_lead", "a.b", "e\x001", "x" * 129):
            with self.subTest(bad=bad):
                self.assertEqual(h.send("add", full(bad)), [])
        self.assertEqual(h.events.open, {})

    def test_invalid_timestamps_and_bools_are_rejected(self):
        h = Harness()
        for bad in (True, False, -1, 10**20, "1000"):
            with self.subTest(start=bad):
                self.assertEqual(h.send("add", full("e1", start=bad)), [])
        self.assertEqual(h.send("add", full("e1", start=1000))[0].phase, "start")
        for bad in (True, False, -1, 10**20, "2000"):
            with self.subTest(end=bad):
                self.assertEqual(h.send("update", {"id": "e1", "end": bad}), [])
        self.assertIn("e1", h.events.open)


class EventQueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.env = fakes.Environment(self.stack)
        self.out = fakes.Output()
        self.daemon = daemon_mod.Daemon(["sauron-live"], out=self.out)
        self.daemon.snap_dir.mkdir(parents=True, exist_ok=True)
        self.daemon.events_dir.mkdir(parents=True, exist_ok=True)
        self.daemon.generation = 1
        self.client = mock.MagicMock()
        self.connection = daemon_mod.Connection(
            Config(host="127.0.0.1", fallback_hosts=(), pin=None, api_key="mock"),
            mock.MagicMock(),
            asyncio.Event(),
            client=self.client,
        )
        self.daemon.connection = self.connection
        self.daemon.cameras["cam-a"] = daemon_mod.Cam(
            protect.Camera("cam-a", name="Driveway"), ["person"], 0, str(self.daemon.snap_dir / "cam-a.jpg")
        )

    async def asyncTearDown(self):
        self.daemon.connection = None
        await self.daemon.stop()
        self.stack.close()

    async def test_event_burst_bounds_queues_workers_drops_oldest_and_keeps_alerts_unblocked(self):
        release = asyncio.Event()
        active = 0
        peak = 0
        snapped: list[str] = []
        notified: list[tuple[str, str | None]] = []

        async def slow_snapshot(client, camera, event_id):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await release.wait()
                snapped.append(event_id)
                path = self.daemon.events_dir / f"{event_id}.jpg"
                path.write_bytes(b"jpg")
                return path
            finally:
                active -= 1

        async def record_notify(event_id, camera_id, camera_name, kinds, start_ms, image=None):
            notified.append((event_id, image))

        self.daemon.store_snapshot = slow_snapshot
        self.daemon.notifier.notify = record_notify

        with (
            mock.patch.object(daemon_mod, "EVENT_QUEUE_MAX", 4),
            mock.patch.object(daemon_mod, "EVENT_WORKERS", 2),
        ):
            for i in range(20):
                event = OpenEvent("cam-a", "smartDetectZone", ["person"], 1000 + i, float(i))
                self.daemon.event_actions(f"e{i}", event)
                self.assertLessEqual(len(self.daemon._notify_queue), 4)
                self.assertLessEqual(len(self.daemon._snapshot_queue), 4)
                self.assertLessEqual(len(self.daemon._snapshot_workers), 2)

            self.assertEqual(list(self.daemon._notify_queue), ["e16", "e17", "e18", "e19"])
            self.assertEqual(list(self.daemon._snapshot_queue), ["e16", "e17", "e18", "e19"])
            warn_messages = [m["message"] for m in self.out.of("log") if m["level"] == "warn"]
            self.assertEqual(len([m for m in warn_messages if "notification queue full" in m]), 1)
            self.assertEqual(len([m for m in warn_messages if "event snapshot queue full" in m]), 1)

            for _ in range(10):
                await asyncio.sleep(0)
            self.assertEqual(notified, [(f"e{i}", None) for i in range(16, 20)])
            self.assertEqual(snapped, [])
            self.assertEqual(peak, 2)

            release.set()
            while self.daemon.background:
                await asyncio.gather(*list(self.daemon.background), return_exceptions=True)

        self.assertEqual(peak, 2)
        self.assertEqual(sorted(snapped), ["e16", "e17", "e18", "e19"])
        self.assertEqual(len(self.daemon._snapshot_workers), 0)
        self.assertIsNone(self.daemon._notify_worker)
        image_updates = {eid for eid, img in notified if img is not None}
        self.assertEqual(image_updates, {"e16", "e17", "e18", "e19"})

    async def test_duplicate_event_updates_coalesce_and_preserve_image(self):
        notified: list[tuple[str, list[str], str | None]] = []

        async def record_notify(event_id, camera_id, camera_name, kinds, start_ms, image=None):
            notified.append((event_id, list(kinds), image))

        self.daemon.notifier.notify = record_notify
        self.daemon._enqueue_notify(
            daemon_mod._NotifyJob(1, 0, "e1", "cam-a", "Driveway", ["person"], 1000, "/tmp/e1.jpg")
        )
        self.daemon._enqueue_notify(
            daemon_mod._NotifyJob(1, 0, "e1", "cam-a", "Driveway", ["person", "vehicle"], 1000, None)
        )
        self.assertEqual(len(self.daemon._notify_queue), 1)
        await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(notified, [("e1", ["person", "vehicle"], "/tmp/e1.jpg")])

    async def test_camera_refetch_burst_coalesces_to_one_in_flight_task(self):
        first_started = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0
        calls = 0

        async def cameras():
            nonlocal active, peak, calls
            active += 1
            peak = max(peak, active)
            calls += 1
            first_started.set()
            try:
                if calls == 1:
                    await release.wait()
                return [protect.Camera("cam-a", name="Driveway")]
            finally:
                active -= 1

        self.client.cameras = cameras
        self.daemon._schedule_refetch_cameras(1, self.client)
        await asyncio.wait_for(first_started.wait(), 2)
        for _ in range(10):
            self.daemon._schedule_refetch_cameras(1, self.client)
        release.set()
        await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(peak, 1)
        self.assertEqual(calls, 2)

    async def test_clear_event_queues_drops_pending_jobs(self):
        notified = []
        snapped = []
        self.daemon.notifier.notify = mock.AsyncMock(side_effect=lambda *a: notified.append(a))
        self.daemon.store_snapshot = mock.AsyncMock(side_effect=lambda *a: snapped.append(a))
        event = OpenEvent("cam-a", "smartDetectZone", ["person"], 1000, 1.0)
        self.daemon.event_actions("e1", event)
        self.daemon.generation += 1
        self.daemon._clear_event_queues()
        await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(notified, [])
        self.assertEqual(snapped, [])

    async def test_unsafe_event_id_and_symlink_cannot_expose_outside_image(self):
        outside = self.daemon.events_dir.parent / "secret.jpg"
        outside.write_bytes(b"secret")
        symlink = self.daemon.events_dir / "sym1.jpg"
        symlink.symlink_to(outside)
        notified: list[tuple[str, str | None]] = []
        snapped: list[str] = []

        async def record_notify(event_id, camera_id, camera_name, kinds, start_ms, image=None):
            notified.append((event_id, image))

        async def record_snap(client, camera, event_id):
            snapped.append(event_id)
            return None

        self.daemon.notifier.notify = record_notify
        self.daemon.store_snapshot = record_snap
        self.daemon.on_event("add", full("../secret"))
        self.daemon.event_actions("../secret", OpenEvent("cam-a", "smartDetectZone", ["person"], 1000, 1.0))
        self.daemon.event_actions("sym1", OpenEvent("cam-a", "smartDetectZone", ["person"], 1001, 2.0))
        while self.daemon.background:
            await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(notified, [("sym1", None)])
        self.assertEqual(snapped, ["sym1"])

    async def test_set_cameras_rejects_unsafe_camera_ids_and_prunes_errors(self):
        self.daemon.snapshot_errors["stale-cam"] = "boom"
        self.daemon.set_cameras([
            protect.Camera("../escape", name="Bad"),
            protect.Camera("cam-a", name="Driveway"),
        ])
        self.assertEqual(list(self.daemon.cameras), ["cam-a"])
        self.assertNotIn("stale-cam", self.daemon.snapshot_errors)
        self.assertTrue(any("unsafe id" in m["message"] for m in self.out.of("log")))

    async def test_silencing_desktop_clears_queued_and_inflight_snapshot_alerts(self):
        import json

        snap_started = asyncio.Event()
        release = asyncio.Event()
        notified: list[tuple[str, str | None]] = []

        async def slow_snapshot(client, camera, event_id):
            snap_started.set()
            await release.wait()
            if event_id is None:
                return None
            path = self.daemon.events_dir / f"{event_id}.jpg"
            path.write_bytes(b"jpg")
            return path

        async def record_notify(event_id, camera_id, camera_name, kinds, start_ms, image=None):
            notified.append((event_id, image))

        self.daemon.store_snapshot = slow_snapshot
        self.daemon.notifier.notify = record_notify
        self.daemon.event_actions("e1", OpenEvent("cam-a", "smartDetectZone", ["person"], 1000, 1.0))
        await asyncio.wait_for(snap_started.wait(), 2)
        notified.clear()
        self.daemon._enqueue_notify(daemon_mod._NotifyJob(1, self.daemon._notify_epoch, "e2", "cam-a", "Driveway", ["person"], 1001, None))
        await self.daemon.command(json.dumps({"cmd": "filter", "desktop": False}).encode())
        self.assertEqual(len(self.daemon._notify_queue), 0)
        await self.daemon.command(json.dumps({"cmd": "filter", "desktop": True}).encode())
        release.set()
        while self.daemon.background:
            await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(notified, [])
        self.assertFalse((self.daemon.events_dir / "e1.jpg").exists())

    async def test_silencing_camera_drops_queued_alert_for_that_camera(self):
        import json

        notified: list[str] = []

        async def record_notify(event_id, camera_id, camera_name, kinds, start_ms, image=None):
            notified.append(event_id)

        self.daemon.notifier.notify = record_notify
        self.daemon._enqueue_notify(daemon_mod._NotifyJob(1, 0, "e1", "cam-a", "Driveway", ["person"], 1000, None))
        self.daemon._enqueue_notify(daemon_mod._NotifyJob(1, 0, "e2", "cam-b", "Porch", ["person"], 1001, None))
        await self.daemon.command(json.dumps({"cmd": "filter", "cameras": ["cam-b"]}).encode())
        while self.daemon.background:
            await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        self.assertEqual(notified, ["e2"])

    async def test_store_snapshot_rejects_invalid_jpeg_before_writing(self):
        self.client.snapshot = mock.AsyncMock(return_value=b"<svg>not jpeg</svg>")
        with self.assertRaises(protect.BadResponse):
            await self.daemon.store_snapshot(self.client, "cam-a", "e1")
        self.assertFalse((self.daemon.snap_dir / "cam-a.jpg").exists())
        self.assertFalse((self.daemon.events_dir / "e1.jpg").exists())

    async def test_publish_logs_warning_instead_of_raising_on_bad_log_timestamp(self):
        self.daemon.event_log = self.env.dir / "events.jsonl"
        bad_event = OpenEvent("cam-a", "smartDetectZone", ["person"], 10**20, 1.0)
        self.daemon.publish([daemon_mod.Change("end", "e1", bad_event, end=10**20, forced=True)])
        self.assertTrue(any("event log:" in m["message"] for m in self.out.of("log")))

    async def test_set_cameras_caps_count_and_sanitizes_patches_and_errors(self):
        many = [protect.Camera(f"cam-{i}", name=f"Cam {i}") for i in range(protect.MAX_CAMERAS + 15)]
        self.daemon.set_cameras(many)
        self.assertEqual(len(self.daemon.cameras), protect.MAX_CAMERAS)

        self.daemon.patch_camera({
            "id": "cam-0",
            "name": "Front\x1b\n" + ("z" * 200),
            "state": "DISCONNECTED\r\n",
        })
        self.assertEqual(self.daemon.cameras["cam-0"].info.name, ("Front" + ("z" * 200))[:protect.MAX_TEXT])
        self.assertEqual(self.daemon.cameras["cam-0"].info.state, "DISCONNECTED")

        self.daemon.snapshot_failed("cam-0", RuntimeError("fail\x1b\n" + ("e" * 300)))
        stored = self.daemon.snapshot_errors["cam-0"]
        self.assertNotIn("\x1b", stored)
        self.assertNotIn("\n", stored)
        self.assertEqual(len(stored), protect.MAX_ERROR_TEXT)

    async def test_live_caps_concurrent_viewers_and_rejects_unsafe_id(self):
        releases: list[asyncio.Event] = []

        async def fake_exec(*_args, **_kwargs):
            gate = asyncio.Event()
            releases.append(gate)
            proc = mock.MagicMock(returncode=0)

            async def communicate():
                await gate.wait()
                return b"", b""

            proc.communicate = communicate
            return proc

        with mock.patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            for _ in range(daemon_mod.MAX_LIVE_VIEWERS):
                await self.daemon.live("cam-a")
            await self.daemon.live("cam-a")
            live_msgs = self.out.of("live")
            self.assertTrue(all(m["ok"] for m in live_msgs[:-1]))
            self.assertFalse(live_msgs[-1]["ok"])
            self.assertIn("too many live viewers", live_msgs[-1]["message"])

            releases[0].set()
            await asyncio.sleep(0.02)
            await self.daemon.live("cam-a")
            self.assertTrue(self.out.of("live")[-1]["ok"])
            for gate in releases:
                gate.set()
            while self.daemon.background:
                await asyncio.gather(*list(self.daemon.background), return_exceptions=True)

    async def test_overlapping_setup_command_is_rejected(self):
        import json

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_handle(op, cmd):
            started.set()
            await release.wait()
            return {"ok": True}

        self.daemon.setup.handle = slow_handle
        await self.daemon.command(json.dumps({"cmd": "setup.probe", "host": "127.0.0.1"}).encode())
        await asyncio.wait_for(started.wait(), 2)
        await self.daemon.command(json.dumps({"cmd": "setup.save", "host": "127.0.0.1"}).encode())
        setup_msgs = self.out.of("setup")
        self.assertEqual(len(setup_msgs), 1)
        self.assertEqual((setup_msgs[0]["op"], setup_msgs[0]["ok"]), ("save", False))
        self.assertIn("already running", setup_msgs[0]["message"])

        release.set()
        while self.daemon.background:
            await asyncio.gather(*list(self.daemon.background), return_exceptions=True)
        setup_msgs = self.out.of("setup")
        self.assertEqual((setup_msgs[-1]["op"], setup_msgs[-1]["ok"]), ("probe", True))

    async def test_prune_event_images_ignores_symlinks(self):
        import os

        outside = self.env.dir / "outside.jpg"
        outside.write_bytes(b"keep")
        link = self.daemon.events_dir / "link.jpg"
        link.symlink_to(outside)
        for i in range(daemon_mod.EVENT_IMAGES_KEPT + 2):
            path = self.daemon.events_dir / f"ev{i:03d}.jpg"
            path.write_bytes(b"jpg")
            os.utime(path, (1000 + i, 1000 + i))

        daemon_mod._prune_event_images(self.daemon.events_dir)
        self.assertTrue(outside.exists())
        self.assertTrue(link.is_symlink())
        self.assertFalse((self.daemon.events_dir / "ev000.jpg").exists())
        self.assertFalse((self.daemon.events_dir / "ev001.jpg").exists())
        self.assertTrue((self.daemon.events_dir / f"ev{daemon_mod.EVENT_IMAGES_KEPT + 1:03d}.jpg").exists())


if __name__ == "__main__":
    unittest.main()
