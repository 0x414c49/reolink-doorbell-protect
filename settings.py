"""Protect partial updates. First concrete value per field seeds the replay guard.

Flat ChangeIspSettings sliders follow woutersteegers/reolink-unifi-protect
703f227 unifi/reolink_isp.py. irLedMode ("auto"/"off"), ChangeSoundLedSettings
ledEnabled (bool), and ChangeAnalyticsSettings sensitivity (0..100) are
provisional flat inputs. Ignore nested zones, masks and unknown modes.
"""
import asyncio
import logging
from copy import deepcopy

IMAGE = {"brightness": "bright", "contrast": "contrast", "sharpness": "sharpen",
         "hue": "hue", "saturation": "saturation"}
SMART = {"person", "vehicle", "animal"}


def percent(value):
    return type(value) is int and 0 <= value <= 100


def changes(fn, body):
    if fn == "ChangeIspSettings":
        for name, field in IMAGE.items():
            value = body.get(name)
            if percent(value):
                yield "Image", field, round(value * 255 / 100)
        mode = body.get("irLedMode")
        if mode in ("auto", "off"):
            yield "IrLights", "state", mode.title()
    elif fn == "ChangeSoundLedSettings":
        enabled = body.get("ledFaceEnabled", body.get("ledEnabled"))
        if type(enabled) in (bool,int) and enabled in (0,1):
            yield "PowerLed", "eDoorbellLightState", "On" if enabled else "KeepOff"
    elif fn == "ChangeAnalyticsSettings":
        value = body.get("sensitivity")
        if percent(value):
            yield "MdAlarm", "sensitivity", 50 - round(value * 49 / 100)


def patch(key, current, fields):
    if key == "IrLights":
        current.setdefault("channel", 0)
    if current.get("channel") != 0:
        return
    if key == "Image":
        if not all(type(current.get(k)) is int and 0 <= current[k] <= 255
                   for k in IMAGE.values()):
            return
    elif key == "PowerLed":
        if current.get("state") not in ("On", "Off") or current.get(
            "eDoorbellLightState") not in ("On", "Off", "KeepOff", "KeepOn"):
            return
    elif key == "IrLights":
        if current.get("state") not in ("Auto", "Off"):
            return
    elif key == "MdAlarm":
        # Only a single full-day schedule has an unambiguous global slider.
        slots = current.get("sens")
        new = current.get("newSens")
        if not isinstance(slots, list) or len(slots) != 1 or not isinstance(new, dict):
            return
        slot = slots[0]
        if not isinstance(slot, dict) or any(slot.get(k) != v for k, v in
                dict(beginHour=0, beginMin=0, endHour=23, endMin=59).items()):
            return
        if type(slot.get("sensitivity")) is not int or type(new.get("sensDef")) is not int:
            return
        slot["sensitivity"] = new["sensDef"] = fields["sensitivity"]
        return
    current.update(fields)


class Settings:
    def __init__(self, camera, enabled: bool):
        self.camera = camera
        self.enabled = enabled
        self.allowed = SMART | {"motion"}
        self.seen = {}
        self.lock = asyncio.Lock()

    async def handle(self, fn: str, body: dict):
        if fn in ("ChangeSmartDetectSettings", "ChangeSmartMotionSettings"):
            zones = body.get("zones", [])
            if isinstance(zones, dict):
                zones = list(zones.values())
            containers = [body, body.get("smartDetectSettings")]
            if isinstance(zones, list):
                containers.extend(zones)
            groups = [z["objectTypes"] for z in containers if isinstance(z,dict)
                      and isinstance(z.get("objectTypes"),list)]
            if groups:
                self.allowed = {"motion"} | {t for group in groups for t in group
                                              if isinstance(t, str) and t in SMART}
            return {}
        if not self.enabled:
            return {}
        async with self.lock:
            if not self.enabled:
                return {}
            pending = {}
            for key, field, value in changes(fn, body):
                token = (key, field)
                if token not in self.seen:
                    self.seen[token] = value
                elif self.seen[token] != value:
                    pending.setdefault(key, {})[field] = value
            for key, fields in pending.items():
                try:
                    current = await self.camera.get("Get" + key, key)
                    desired = deepcopy(current)
                    patch(key, desired, fields)
                    if desired == current:
                        continue
                    await self.camera.set("Set" + key, key, desired)
                    actual = await self.camera.get("Get" + key, key)
                    if actual != desired:
                        logging.warning("%s readback mismatch", key)
                    else:
                        for field, value in fields.items():
                            self.seen[key, field] = value
                        print("Verified camera update",key)
                except PermissionError:
                    self.enabled = False
                    logging.warning("Camera denied %s, disabling settings writes", key)
                    break
                except Exception as exc:
                    logging.warning("%s sync failed (%s)", key, type(exc).__name__)
        return {}
