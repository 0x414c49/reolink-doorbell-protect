import unittest
from unittest.mock import AsyncMock

from settings import Settings


class SettingsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.camera = AsyncMock()
        self.bridge = Settings(self.camera, True)

    async def test_local_filter(self):
        bridge = Settings(self.camera, False)
        await bridge.handle("ChangeSmartDetectSettings", {"objectTypes": ["animal", "face"]})
        self.assertEqual(bridge.allowed, {"motion", "animal"})
        await bridge.handle("ChangeSmartDetectSettings", {"objectTypes": []})
        self.assertEqual(bridge.allowed, {"motion"})
        await bridge.handle("ChangeSmartDetectSettings", {"zones": {
            "1":{"objectTypes":["person"]}, "2":{"objectTypes":["vehicle"]}}})
        self.assertEqual(bridge.allowed, {"motion","person","vehicle"})
        for value in (0, 100):
            await bridge.handle("ChangeIspSettings", {"brightness": value})
        self.assertFalse(self.camera.mock_calls)

    async def test_image(self):
        original = dict(channel=0, bright=30, contrast=90, saturation=40, hue=60, sharpen=10)
        expected = dict(original, bright=128, sharpen=255)
        self.camera.get.side_effect = [original, expected]
        for value in (0, 0, None, 50, 50):
            await self.bridge.handle("ChangeIspSettings", dict(brightness=value,
                sharpness=100 if value == 50 else value, privacyZones=[]))
        self.camera.set.assert_awaited_once_with("SetImage", "Image", expected)
        self.assertEqual(self.camera.get.await_count, 2)

    async def test_ring(self):
        current = dict(channel=0, state="Off", eDoorbellLightState="On")
        expected = dict(current, eDoorbellLightState="KeepOff")
        self.camera.get.side_effect = [current, expected]
        for value in (True, False):
            await self.bridge.handle("ChangeSoundLedSettings", {"ledEnabled": value})
        self.camera.set.assert_awaited_once_with("SetPowerLed", "PowerLed", expected)

    async def test_permission(self):
        self.camera.get.return_value = dict(channel=0, state="Auto")
        self.camera.set.side_effect = PermissionError()
        for mode in ("auto", "off", "auto", "off"):
            await self.bridge.handle("ChangeIspSettings", {"irLedMode": mode})
        self.camera.set.assert_awaited_once_with("SetIrLights", "IrLights",
                                                dict(channel=0, state="Off"))
        self.assertFalse(self.bridge.enabled)

    async def test_motion(self):
        slot = dict(beginHour=0, beginMin=0, endHour=23, endMin=59, sensitivity=50)
        current = dict(channel=0, sens=[slot], newSens=dict(sensDef=50, sens=[]), scope={})
        expected = dict(current, sens=[dict(slot, sensitivity=1)])
        self.camera.get.side_effect = [current, expected]
        for value in (0, 100):
            await self.bridge.handle("ChangeAnalyticsSettings", {"sensitivity": value})
        self.camera.set.assert_awaited_once_with("SetMdAlarm", "MdAlarm", expected)

    async def test_privacy_masks_opt_in_and_cap(self):
        # Default sync_masks=False ignores privacyZones
        await self.bridge.handle("ChangeIspSettings", {"privacyZones": []})
        await self.bridge.handle("ChangeIspSettings", {"privacyZones": [
            {"coord": [100, 200, 400, 200, 400, 500, 100, 500]}
        ]})
        self.camera.set.assert_not_awaited()

        # With sync_masks=True: conservative bounding boxes + 0-zone disable + >4 refusal
        bridge = Settings(self.camera, True, sync_masks=True)
        base = dict(channel=0, enable=0, area=[])
        expected_one = dict(base, enable=1, area=[{
            "screen": {"width": 1024, "height": 768},
            "block": {"x": 102, "y": 153, "width": 308, "height": 231},
        }])
        expected_clear = base
        self.camera.get.side_effect = [base, expected_one, expected_one, expected_clear, expected_clear, expected_one]

        # Seed baseline (empty), then add 1 polygon
        await bridge.handle("ChangeIspSettings", {"privacyZones": []})
        await bridge.handle("ChangeIspSettings", {"privacyZones": [
            {"coord": [100, 200, 400, 200, 400, 500, 100, 500]}
        ]})
        self.camera.set.assert_awaited_once_with("SetMask", "Mask", expected_one)

        # Clear masks -> enable=0
        await bridge.handle("ChangeIspSettings", {"privacyZones": []})
        self.assertEqual(self.camera.set.await_count, 2)
        self.camera.set.assert_awaited_with("SetMask", "Mask", expected_clear)

        # 5 privacy zones -> REFUSED (no SetMask call, not cached in seen)
        five = [{"coord": [i * 100, 0, i * 100 + 50, 0, i * 100 + 50, 100, i * 100, 100]} for i in range(5)]
        with self.assertLogs(level="WARNING"):
            await bridge.handle("ChangeIspSettings", {"privacyZones": five})
        self.assertEqual(self.camera.set.await_count, 2)
        self.assertEqual(bridge.seen[("Mask", "polygons")], ())

        await bridge.handle("ChangeIspSettings", {"privacyZones": [
            {"coord": [100, 200, 400, 200, 400, 500, 100, 500]}
        ]})
        self.assertEqual(self.camera.set.await_count, 3)
        self.camera.set.assert_awaited_with("SetMask", "Mask", expected_one)
        self.assertTrue(bridge.seen[("Mask", "polygons")])

    async def test_motion_zones_opt_in_rasterize(self):
        bridge = Settings(self.camera, True, sync_zones=True)
        slot = dict(beginHour=0, beginMin=0, endHour=23, endMin=59, sensitivity=25)
        current = dict(channel=0, sens=[slot], newSens=dict(sensDef=25, sens=[]),
                       scope=dict(cols=4, rows=4, table="1" * 16))
        # Top-left quadrant (0..500, 0..500) on 4x4 grid -> top 2 rows, left 2 cols = "1100110000000000"
        expected = dict(current, scope=dict(cols=4, rows=4, table="1100110000000000"))
        self.camera.get.side_effect = [current, expected]

        # Seed baseline (full frame), then narrow to top-left quadrant
        await bridge.handle("ChangeAnalyticsSettings", {
            "motionZones": {"1": {"coord": [0, 0, 1000, 0, 1000, 1000, 0, 1000]}}
        })
        await bridge.handle("ChangeAnalyticsSettings", {
            "motionZones": {"1": {"coord": [0, 0, 500, 0, 500, 500, 0, 500]}}
        })
        self.camera.set.assert_awaited_once_with("SetMdAlarm", "MdAlarm", expected)
