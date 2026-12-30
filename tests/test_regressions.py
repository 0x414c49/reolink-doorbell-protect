"""Offline bridge regressions. All CGI traffic stays on loopback."""
import asyncio
import events
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from lab import make_cert, server_tls, sh
from camera import Camera, CameraError
from media import HEADER, Source, deliver, tag
from settings import Settings, patch as patch_setting
from talkback import Talkback


class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_listener(self):
        for native_audio in (True, False):
            with self.subTest(native_audio=native_audio):
                start = 3_600_000
                stream = Source("", 512000)
                old, late = asyncio.Queue(), asyncio.Queue()
                stream.listeners = {old: 0, late: None}
                reader = asyncio.StreamReader()
                reader.feed_data(HEADER)

                def feed(kind, ms, data):
                    reader.feed_data(tag(kind, ms, data)[:-16])  # standard FLV

                feed(9, 0, b"\x17\x00")
                if native_audio:
                    feed(8, 0, b"\xaf\x00\x14\x08")
                for ms in (start, start + 64):
                    feed(9, ms, b"\x17\x01")
                    if native_audio:
                        feed(8, ms, b"\xaf\x01")
                reader.feed_eof()
                with self.assertRaises(asyncio.IncompleteReadError):
                    await stream.relay(reader)
                self.assertEqual(old.get_nowait()[0], start)
                late.put_nowait(None)
                writer = Mock(drain=AsyncMock())
                before = time.time() * 1000
                await deliver(writer, late, "late", stream.rate)
                after = time.time() * 1000
                stamps = {8: [], 9: []}
                clocks = []
                for call in writer.write.call_args_list[1:]:
                    data = call.args[0]
                    while data:
                        kind = data[0]
                        size = int.from_bytes(data[1:4], "big")
                        ms = int.from_bytes(data[7:8] + data[4:7], "big")
                        if kind in stamps and data[12] == 1:
                            stamps[kind].append(ms)
                        if b"onClockSync" in data:
                            clocks.append(struct.unpack_from(">d", data, data.index(b"wallClock")+10)[0])
                        data = data[size + 31:]
                self.assertEqual(stamps, {8: [0,64], 9: [0,64]})
                self.assertEqual(len(clocks), 1)
                self.assertTrue(before-1 <= clocks[0] <= after)

    async def test_talkback_backoff(self):
        tb = Talkback("", "", "localhost", "", "", 554)
        for error, delay in ((PermissionError, 30), (EOFError, 4), (ConnectionError, 4)):
            with patch("talkback.RtspBackchannel.open", side_effect=error):
                before = time.monotonic()
                await tb.run()
                self.assertTrue(before + delay <= tb.retry_at <= time.monotonic() + delay)


class CameraTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.jpeg = sh("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=32x32",
                      "-frames:v", "1", "-f", "mjpeg", "pipe:1")

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        host = "127.0.0.1"
        app = web.Application()
        app.router.add_route("*", "/cgi-bin/api.cgi", self.cgi)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        tls = server_tls(*make_cert(root, "lab", host))
        await web.TCPSite(runner, host, 0, ssl_context=tls).start()
        self.cam = Camera(host, "fixture", "fixture", root, port=runner.addresses[0][1])
        self.addAsyncCleanup(self.cam.close)
        self.settings = Settings(self.cam, True)
        self.calls = []
        self.errors = {}
        self.values = dict(IrLights=dict(state="Auto"),
            Image=dict(channel=0, bright=0, contrast=90, saturation=40, hue=60, sharpen=10),
            Mask=dict(channel=0, enable=0, area=[]),
            MdAlarm=dict(channel=0, sens=[dict(beginHour=0, beginMin=0, endHour=23, endMin=59, sensitivity=25)],
                         newSens=dict(sensDef=25, sens=[]), scope=dict(cols=4, rows=4, table="1" * 16)))
        self.snap_started, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()
        self.active = self.peak = 0

    async def cgi(self, request):
        cmd = request.query["cmd"]
        self.calls.append(cmd)
        if cmd == "Snap":
            self.snap_started.set()
            await self.release.wait()
        else:
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(.01)
            self.active -= 1
        if self.errors.get(cmd):
            code, detail = self.errors[cmd].pop(0)
            if code > 0:
                return web.Response(status=code)
            return web.json_response([dict(cmd=cmd, code=1, error=dict(rspCode=code, detail=detail))])
        if cmd == "Login":
            value = dict(Token=dict(name=str(self.calls.count(cmd)), leaseTime=3600))
        elif request.query.get("token") != str(self.calls.count("Login")):
            return web.Response(status=401)
        elif cmd == "Logout":
            return web.Response(text="OK")
        elif cmd == "Snap":
            return web.Response(body=self.jpeg + b"\0\0")
        elif cmd == "GetEvents":
            value = dict(channel=0)
        elif cmd.startswith("Get"):
            value = {cmd[3:]: self.values[cmd[3:]]}
        else:
            self.values.update((await request.json())[0]["param"])
            value = dict(rspCode=200)
        return web.json_response([dict(cmd=cmd, code=0, value=value)])

    async def test_login_backoff(self):
        for code, detail, error in ((-5,"login reach max session",CameraError),
                (-5,"login failed: login reach max session",CameraError),
                (-8,"timeout",CameraError), (-12,"busy",CameraError), (-13,"busy",CameraError),
                (-7,"session expired",CameraError), (-7,"password wrong",PermissionError)):
            self.cam._login_retry_at = 0
            self.errors["Login"] = [(code, detail)]
            count = len(self.calls)
            with self.assertRaises(error):
                await self.cam.events()
            with self.assertRaises(CameraError):
                await self.cam.events()
            self.assertEqual(len(self.calls), count+1)

    async def test_cancelled_login(self):
        started = asyncio.Event()
        async def hold(*args):
            started.set()
            await asyncio.Event().wait()
        await self.cam._ensure_session()
        request = AsyncMock()
        request.__aenter__.side_effect = hold
        with patch.object(self.cam._session, "post", return_value=request) as login:
            task = asyncio.create_task(self.cam._login())
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(CameraError):
                await self.cam._login()
            self.assertEqual(login.call_count, 1)

    async def test_cancel_before_login(self):
        await self.cam._login()
        self.cam._lease_deadline = 0
        async with self.cam._json_lock:
            for token in (self.cam._token, None):
                self.cam._token = token
                task = asyncio.create_task(self.cam._login())
                await asyncio.sleep(.02)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(self.cam._login_retry_at, 0)
        await self.cam._login()
        self.assertEqual(self.calls, ["Login","Login"])

    async def test_slow_poll_renewal(self):
        await self.cam._login()
        self.cam._lease_deadline = 0
        post = self.cam._post
        async def slow(cmd, *args):
            await asyncio.sleep({"Logout":1, "Login":1.5}.get(cmd,0))
            return await post(cmd,*args)
        done = asyncio.Event()
        poll = self.cam.events
        async def sample():
            result = await poll()
            done.set()
            return result
        wait = asyncio.wait_for
        with patch.object(self.cam, "_post", side_effect=slow), \
             patch.object(self.cam, "events", side_effect=sample), \
             patch.object(asyncio, "wait_for", wraps=wait) as waits:
            task = asyncio.create_task(events.events(self.cam,self.settings,AsyncMock(),time.monotonic(),Mock()))
            try:
                await wait(done.wait(), 9)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            limits = [c.args[1] for c in waits.await_args_list if len(c.args)>1]
            self.assertIn(8, limits)
            self.assertIn(1.5, limits)
        self.assertEqual(self.calls, ["Login","Logout","Login","GetEvents"])
        self.assertEqual(self.cam._login_retry_at, 0)

    async def test_explicit_setting_ack(self):
        for result in ({}, {"value":None}, {"value":{}}, {"value":{"rspCode":400}}):
            with patch.object(self.cam, "_request", return_value=result):
                with self.assertRaises(CameraError):
                    await self.cam.set("SetImage","Image",dict(channel=0,bright=1))

    async def test_renewal(self):
        await self.cam._login()
        self.assertAlmostEqual(self.cam._lease_deadline - asyncio.get_running_loop().time(), 3480, delta=2)
        self.cam._lease_deadline = 0
        await self.cam.events()
        self.assertEqual(self.calls, ["Login","Logout","Login","GetEvents"])

    async def test_shared_auth_refresh(self):
        await self.cam._login()
        self.errors["GetEvents"] = [(-6,"expired")]*2
        results = await asyncio.gather(self.cam.events(), self.cam.events())
        self.assertEqual(results, [dict(channel=0)]*2)
        self.assertEqual(self.calls.count("Login"), 2)
        self.assertEqual(self.peak, 1)

    async def test_snap_auth(self):
        await self.cam._login()
        for code in (-6, -7, 401):
            count = self.calls.count("Login")
            self.errors["Snap"] = [(code, "expired")]
            self.assertEqual(await self.cam.snapshot(), self.jpeg)
            self.assertEqual(self.calls.count("Login"), count+1)
        self.errors["Snap"] = [(-6,"expired")]*2
        with self.assertRaises(CameraError):
            await self.cam.snapshot()

    async def test_snap_is_independent(self):
        self.release.clear()
        snaps = asyncio.gather(self.cam.snapshot(), self.cam.snapshot())
        try:
            await asyncio.wait_for(self.snap_started.wait(), 3)
            await asyncio.wait_for(self.cam.events(), 2)
            self.assertEqual(self.calls.count("Snap"), 1)
        finally:
            self.release.set()
            await snaps

    async def test_ir(self):
        raw = dict(state="Auto")
        patch_setting("IrLights", raw, dict(state="Off"))
        self.assertEqual(raw, dict(channel=0, state="Off"))
        for mode in ("auto","off"):
            await self.settings.handle("ChangeIspSettings", dict(irLedMode=mode))
        self.assertEqual(self.values["IrLights"], dict(channel=0, state="Off"))
        self.values["IrLights"]["channel"] = 1
        with self.assertRaises(CameraError):
            await self.cam.get("GetIrLights","IrLights")

    async def test_set_retry(self):
        async def edit(n):
            await self.settings.handle("ChangeIspSettings", dict(brightness=n))
            self.assertTrue(self.settings.enabled)
        await edit(0)
        for n, code in ((20,-6), (40,-7), (60,401)):
            self.errors["SetImage"] = [(code,"expired")]
            await edit(n)
            self.assertEqual(self.values["Image"]["bright"], round(n*2.55))
        self.assertEqual(self.calls.count("Login"), 4)
        self.errors["SetImage"] = [(-13,"busy")]
        with self.assertLogs(level="WARNING"):
            await edit(80)
        self.assertEqual(self.settings.seen["Image","bright"], 153)
        await edit(80)
        self.assertEqual(self.settings.seen["Image","bright"], 204)
        self.assertEqual(self.values["Image"]["bright"], 204)

    async def test_denials(self):
        for code in (-1,-9,-27,403):
            self.errors["SetImage"] = [(code,"denied")]
            with self.assertRaises(PermissionError):
                await self.cam.set("SetImage","Image",self.values["Image"])

    async def test_masks_and_zones_end_to_end(self):
        s = Settings(self.cam, True, sync_masks=True, sync_zones=True)
        # Masks: seed empty, apply 2 zones (one coordinate scale)
        await s.handle("ChangeIspSettings", {"privacyZones": []})
        await s.handle("ChangeIspSettings", {"privacyZones": [
            {"coordinates": [[0, 0], [500, 0], [500, 500], [0, 500]]},
            {"coord": [500, 500, 1000, 500, 1000, 1000, 500, 1000]},
        ]})
        self.assertEqual(self.values["Mask"]["enable"], 1)
        self.assertEqual(len(self.values["Mask"]["area"]), 2)
        # Zones: seed full, apply disjoint top-left + bottom-right quadrants
        await s.handle("ChangeAnalyticsSettings", {
            "motionZones": [{"coord": [0, 0, 1000, 0, 1000, 1000, 0, 1000]}]
        })
        await s.handle("ChangeAnalyticsSettings", {
            "motionZones": [
                {"coord": [0, 0, 500, 0, 500, 500, 0, 500]},
                {"coord": [500, 500, 1000, 500, 1000, 1000, 500, 1000]},
            ]
        })
        self.assertEqual(self.values["MdAlarm"]["scope"]["table"], "1100110000110011")
