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
        expected = dict(current, sens=[dict(slot, sensitivity=1)], newSens=dict(sensDef=1, sens=[]))
        self.camera.get.side_effect = [current, expected]
        for value in (0, 100):
            await self.bridge.handle("ChangeAnalyticsSettings", {"sensitivity": value})
        self.camera.set.assert_awaited_once_with("SetMdAlarm", "MdAlarm", expected)
