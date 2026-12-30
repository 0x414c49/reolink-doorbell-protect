"""Regression tests for the standalone bridge review."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from lab import sh
import events
import settings
from media import HEADER, Source, tag
from talkback import RtspBackchannel, Talkback
from test_talkback import frames, SDP

TRIANGLE = {"coord":[0,0,500,0,0,500]}
SLOT = dict(beginHour=0, beginMin=0, endHour=23, endMin=59, sensitivity=25)


class Controls(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_mask_preserves_active_coverage(self):
        cam = AsyncMock()
        s = settings.Settings(cam, True, sync_masks=True)
        async def send(body):
            await s.handle("ChangeIspSettings",body)
        await send({"masks":[TRIANGLE]})
        invalid = [None, {}, [None], [{"unknown":[]}], [TRIANGLE,{}], [TRIANGLE]*4+[{}],
                   [TRIANGLE,{"coord":[0,0,.4,0,0,.4]}]]
        for coords in ([0,0,1,0,0,1], [1,1,2,2,3,3], [0,0,50,50,0,50,50,0],
                       [0,0,-1,50,50,0], [0,0,True,40,0,20], [0,0,float("nan"),40,0,20],
                       [0,0,50,None,0,20], [0,0,50,50], [0,0,1001,0,0,100]):
            invalid.append([dict(coord=coords)])
        with self.assertLogs(level="WARNING"):
            for value in invalid:
                await send({"masks":value})
            await send({"privacyZones":None,"masks":[]})
        cam.get.assert_not_awaited()
        cam.set.assert_not_awaited()

    async def test_first_edit_after_reconnect_is_a_baseline(self):
        camera = AsyncMock()
        for value in (10, 70):
            with patch("builtins.print") as log:
                await settings.Settings(camera, True).handle("ChangeIspSettings", {"brightness":value})
                log.assert_called_once_with("Settings baseline","Image","bright")
        self.assertFalse(camera.mock_calls)

    def test_mask_screen_and_rounding(self):
        poly = settings.parse_polygons([dict(points=[[0,0],[.5,0],[.5,.5],[0,.5]])])
        self.assertEqual(settings.mask_screen(dict(enable=1, area=[])), (1024,768))
        self.assertIsNone(settings.mask_screen(dict(area=[])))
        good = dict(screen=dict(width=1,height=3))
        for area in ([{}], [good, dict(screen=dict(width=True,height=3))],
                     [good, dict(screen=dict(width=2,height=3))], [dict(screen=dict(width=0,height=3))]):
            current = dict(channel=0,enable=1,area=area)
            with self.assertLogs(level="WARNING"):
                self.assertFalse(settings.patch("Mask", current, dict(polygons=poly)))
            self.assertEqual(current["area"],area)
        current = dict(channel=0,enable=1,area=[dict(screen=dict(width=101,height=99))])
        settings.patch("Mask", current, dict(polygons=poly))
        self.assertEqual(current["area"][0]["block"],dict(x=0,y=0,width=51,height=50))

    def test_polygon_units_and_midpoints(self):
        full = dict(points=[[0.0,0.0],[1.0,0.0],[1.0,1.0],[0.0,1.0]])
        corners = dict(points=[[0,0],[1,0],[1,1],[0,1]])
        inset = dict(coord=[.2,.2,.8,.2,.8,.8,.2,.8])
        frame = ((0,0),(1000,0),(1000,1000),(0,1000))
        self.assertEqual(settings.parse_polygons([full]), (frame,))
        for shape in (full, corners):
            for pair in ([shape,inset],[inset,shape]):
                result = settings.parse_polygons(pair)
                self.assertIn(frame, result)
                self.assertIn(((200,200),(800,200),(800,800),(200,800)), result)
            self.assertIsNone(settings.parse_polygons([shape,TRIANGLE]))
        rect = [(0,0),(500,0),(1000,0),(1000,500),(0,500)]
        self.assertEqual(settings.parse_polygons([dict(points=rect)]), (tuple(rect[:1]+rect[2:]),))
        for coords in ([1,1,2,2,3,3], [0,0,1,0,0,1], [0,0,500,0,300,0,0,500]):
            self.assertIsNone(settings.parse_polygons([dict(coord=coords)]))

    def test_intersections(self):
        def cells(coords,n):
            return settings.rasterize_zones(settings.parse_polygons([dict(coord=coords)]),n,n)
        self.assertEqual(cells([2,0,4,0,4,1000,2,1000],10),"1000000000"*10)
        self.assertEqual(cells([0,0,1000,0,1000,500,500,500,500,1000,0,1000],2),"1110")
        self.assertEqual(cells([0,0,2,0,1000,998,1000,1000],2),"1101")
        self.assertIsNone(cells(TRIANGLE["coord"],65))
        self.assertIsNone(cells(TRIANGLE["coord"],0))

    def test_sensitivity_modes(self):
        for mode in (0,1):
            current = dict(channel=0,useNewSens=mode,newSens=dict(sensDef=30),sens=[SLOT.copy()])
            settings.patch("MdAlarm",current,{"sensitivity":11})
            self.assertEqual(current["newSens"]["sensDef"],11 if mode else 30)
            self.assertEqual(current["sens"][0]["sensitivity"],25 if mode else 11)
        new = dict(channel=0,useNewSens=1,newSens=dict(sensDef=30))
        settings.patch("MdAlarm",new,{"sensitivity":11})
        self.assertEqual(new["newSens"]["sensDef"],11)
        for slots in ([],[SLOT,SLOT]):
            self.assertFalse(settings.patch("MdAlarm",dict(channel=0,sens=slots),{"sensitivity":11}))

    async def test_partial_write_retries_only_skipped_field(self):
        for bad in ("sensitivity","polygons"):
            cam = AsyncMock()
            s = settings.Settings(cam, True, sync_zones=True)
            async def send(n,points):
                await s.handle("ChangeAnalyticsSettings",dict(sensitivity=n,zones=[points]))
            await send(0,TRIANGLE)
            original = dict(channel=0,sens=[SLOT.copy()],scope=dict(cols=2,rows=2,table="1111"))
            if bad == "sensitivity":
                original["sens"] = []
            else:
                original["scope"]["cols"] = True
            cam.get.return_value = original
            async def apply(cmd,key,data):
                cam.get.return_value = data
            cam.set.side_effect = apply
            region = dict(coord=[0,0,500,0,500,500,0,500])
            with self.assertLogs(level="WARNING"):
                await send(80,region)
            self.assertEqual(cam.set.await_count,1)
            current = cam.get.return_value
            if bad == "sensitivity":
                current["sens"] = [SLOT.copy()]
            else:
                current["scope"]["cols"] = 2
            await send(80,region)
            self.assertEqual(cam.set.await_count,2)
            self.assertEqual(cam.get.return_value["sens"][0]["sensitivity"],11)
            self.assertEqual(cam.get.return_value["scope"]["table"],"1000")

    def test_motion_support_only(self):
        self.assertTrue(events.read(dict(alarm_state=1),motion=True))
        self.assertFalse(events.read(dict(support=0,alarm_state=1),motion=True))
        self.assertIsNone(events.read(dict(alarm_state=1)))
        self.assertIsNone(events.read(None,motion=True))
        self.assertIsNone(events.read(dict(alarm_state=True),motion=True))


class Streams(unittest.IsolatedAsyncioTestCase):
    async def test_changed_headers_and_late_audio(self):
        for kind,body in ((9,b"\x17\x00NEW"),(8,b"\xaf\x00NEW")):
            src = Source("",1)
            q = asyncio.Queue()
            src.listeners[q] = None
            r = asyncio.StreamReader()
            r.feed_data(HEADER+tag(9,0,b"\x17\x00OLD")[:-16]+tag(9,0,b"\x17\x01A")[:-16])
            task = asyncio.create_task(src.relay(r))
            await asyncio.wait_for(q.get(),1)
            r.feed_data(tag(kind,10,body)[:-16])
            await asyncio.sleep(0)
            self.assertIsNone(q.get_nowait())
            fresh = asyncio.Queue()
            src.listeners[fresh] = None
            r.feed_data(tag(9,20,b"\x17\x01B")[:-16])
            r.feed_eof()
            with self.assertRaises(EOFError):
                await task
            fresh.get_nowait()
            self.assertIn(body,fresh.get_nowait()[1])
            self.assertEqual(fresh.get_nowait()[0],0)

    async def test_decodable_before_and_after_resolution_change(self):
        src, r = Source("",1), asyncio.StreamReader()
        task = asyncio.create_task(src.relay(r))
        self.addAsyncCleanup(task.cancel)
        for width in (160,320):
            clip = await asyncio.to_thread(sh, "/usr/bin/ffmpeg","-v","error","-f","lavfi","-i",
                f"testsrc2=size={width}x120:rate=5","-t","1","-c:v","libx264","-bf","0","-f","flv","pipe:1")
            q = asyncio.Queue()
            src.listeners[q] = None
            r.feed_data(clip if width == 160 else clip[13:])
            await asyncio.wait_for(q.get(),2)  # metadata
            if width == 320:
                self.assertIsNone(old.get_nowait())
            old = q
            flv = bytearray(HEADER)
            while not q.empty():
                _, data = q.get_nowait()
                while data:
                    n = 15 + int.from_bytes(data[1:4],"big")
                    flv.extend(data[:n])
                    data = data[n+16:]
            decoded = await asyncio.to_thread(sh, "/usr/bin/ffmpeg","-v","error","-xerror","-i","pipe:0",
                "-frames:v","1","-an","-pix_fmt","yuv420p","-f","rawvideo","pipe:1",input=bytes(flv))
            self.assertEqual(len(decoded),width*120*3//2)
        r.feed_eof()
        with self.assertRaises(EOFError):
            await task

    async def test_timestamp_reset(self):
        for stamp in (2**31-5,2**32-5):
            r = asyncio.StreamReader()
            r.feed_data(HEADER+tag(9,stamp,b"\x17\x01A")[:-16]+tag(9,10,b"\x17\x01B")[:-16])
            r.feed_eof()
            with self.assertRaisesRegex(ValueError,"discontinuity"):
                await Source("",1).relay(r)

    async def test_speaker_probe(self):
        tb = Talkback("","","localhost","","",554)
        for data,expected in ((SDP,True),(SDP.replace("sendonly","recvonly"),False),
                              (SDP.replace("PCMU","PCMA"),False)):
            with patch("talkback.asyncio.open_connection",return_value=(None,Mock(wait_closed=AsyncMock()))), \
                 patch.object(RtspBackchannel,"_request",return_value=(200,{},data.encode())) as req:
                self.assertIs(await tb.probe(),expected)
                self.assertEqual(req.await_count,1)
                self.assertEqual(req.await_args.args[0],"DESCRIBE")
        for status in (404,551):
            with patch("talkback.asyncio.open_connection",return_value=(None,Mock(wait_closed=AsyncMock()))), \
                 patch.object(RtspBackchannel,"_request",return_value=(status,{},b"")):
                self.assertIsNone(await tb.probe())
        for error,expected in ((PermissionError,False),(TimeoutError,None)):
            with patch.object(RtspBackchannel,"describe",side_effect=error):
                self.assertIs(await tb.probe(),expected)

    async def test_speaker_reconnect(self):
        with patch.dict(os.environ, NVR_HOST="127.0.0.1", BRIDGE_IP="127.0.0.2",
                        REOLINK_HOST="127.0.0.3", REOLINK_USER="fixture", REOLINK_PASSWORD="fixture"):
            import main
        with patch.object(Talkback, "probe", side_effect=[None, True]) as probe, \
             patch.object(main, "control", side_effect=[None, None, asyncio.CancelledError]) as control, \
             patch.object(asyncio, "sleep", side_effect=[None,None,asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await main.serve(None,None,None)
        self.assertEqual(probe.await_count, 2)
        self.assertEqual([call.args[-1] for call in control.await_args_list], [True]*3)

    async def test_adts_datagrams(self):
        tb = Talkback("", "controller", "localhost","","",554)
        tb.task = asyncio.current_task()
        first, second = (await asyncio.to_thread(lambda: list(frames())))[:2]
        pair = first + second
        for bad in (first[:-1], pair[:-1], first + second[:3], first + b"badheader"):
            tb.datagram_received(bad, ("controller",1))
            self.assertTrue(tb.queue.empty())
        for data in (first, pair):
            tb.datagram_received(data, ("controller",1))
            self.assertEqual(tb.queue.get_nowait(), data)

    async def test_repress_during_close(self):
        tb = Talkback("", "controller", "localhost","","",554)
        tb.transport = Mock()
        packets = await asyncio.to_thread(lambda: list(frames()))
        peer = ("controller",1)
        tb.datagram_received(packets[0][:8],peer)
        self.assertIsNone(tb.task)
        closing, release, reopened = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def close():
            closing.set()
            await release.wait()
        async def start():
            if closing.is_set():
                reopened.set()
        with patch.object(RtspBackchannel,"open",side_effect=start), \
             patch.object(RtspBackchannel,"send_mulaw") as send, \
             patch.object(RtspBackchannel,"close",side_effect=close):
            for packet in packets:
                tb.datagram_received(packet,peer)
            await asyncio.wait_for(closing.wait(),8)
            count = send.await_count
            for packet in packets:
                tb.datagram_received(packet,peer)
            release.set()
            await asyncio.wait_for(reopened.wait(),2)
            await asyncio.wait_for(tb.task,8)
            self.assertGreater(send.await_count,count)
            await tb.close()
            self.assertTrue(tb.queue.empty())
