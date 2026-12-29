"""Protect partial updates. First concrete value per field seeds the replay guard.

Flat ChangeIspSettings sliders follow woutersteegers/reolink-unifi-protect
703f227 unifi/reolink_isp.py. irLedMode ("auto"/"off"), ChangeSoundLedSettings
ledEnabled (bool), and ChangeAnalyticsSettings sensitivity (0..100) are
provisional flat inputs. Optional privacy mask (<=4 conservative bounding boxes)
and motion zone grid rasterization require explicit opt-in flags.
"""
import asyncio
import logging
import math
from copy import deepcopy

IMAGE = {"brightness": "bright", "contrast": "contrast", "sharpness": "sharpen",
         "hue": "hue", "saturation": "saturation"}
SMART = {"person", "vehicle", "animal"}
MAX_MASKS = 4


def percent(value):
    return type(value) is int and 0 <= value <= 100


def _parse_poly(raw):
    if not isinstance(raw, list) or not raw:
        return None
    if isinstance(raw[0], (int, float)):
        if len(raw) < 6 or len(raw) % 2 != 0:
            return None
        pts = [(float(raw[i]), float(raw[i + 1])) for i in range(0, len(raw), 2)]
    else:
        pts = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return None
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item):
                return None
            pts.append((float(item[0]), float(item[1])))
        if len(pts) < 3:
            return None
    if all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in pts):
        pts = [(x * 1000.0, y * 1000.0) for x, y in pts]
    return tuple((max(0.0, min(1000.0, x)), max(0.0, min(1000.0, y))) for x, y in pts)


def parse_polygons(container):
    """Extract normalized 0..1000 polygons from Protect list or id-keyed dict."""
    if isinstance(container, dict):
        items = list(container.values())
    elif isinstance(container, list):
        items = container
    else:
        return None
    polys = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw = item.get("coord")
        if raw is None:
            raw = item.get("coordinates")
        if raw is None:
            raw = item.get("points")
        poly = _parse_poly(raw)
        if poly is not None:
            polys.append(poly)
    return tuple(polys)


def point_in_polygon(x, y, poly):
    """Ray-casting point-in-polygon test with inclusive edges."""
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        # On-segment check
        if min(xi, xj) - 1e-9 <= x <= max(xi, xj) + 1e-9 and min(yi, yj) - 1e-9 <= y <= max(yi, yj) + 1e-9:
            cross = (x - xi) * (yj - yi) - (y - yi) * (xj - xi)
            if abs(cross) <= 1e-6:
                return True
        if (yi > y) != (yj > y):
            x_int = xi + (y - yi) * (xj - xi) / (yj - yi)
            if x < x_int:
                inside = not inside
        j = i
    return inside


def polygons_to_masks(polygons, screen_w=1024, screen_h=768, max_masks=MAX_MASKS):
    """Convert Protect polygons to conservative Reolink bounding-box masks.

    Raises ValueError if more than max_masks zones are requested so a mask is
    never silently dropped.
    """
    if len(polygons) > max_masks:
        raise ValueError(f"Protect defines {len(polygons)} privacy zones; camera supports at most {max_masks}")
    if not polygons:
        return {"enable": 0, "area": []}
    area = []
    for poly in polygons:
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        x1 = max(0, min(screen_w - 1, math.floor(min(xs) * screen_w / 1000.0)))
        y1 = max(0, min(screen_h - 1, math.floor(min(ys) * screen_h / 1000.0)))
        x2 = max(x1 + 1, min(screen_w, math.ceil(max(xs) * screen_w / 1000.0)))
        y2 = max(y1 + 1, min(screen_h, math.ceil(max(ys) * screen_h / 1000.0)))
        area.append({
            "screen": {"width": screen_w, "height": screen_h},
            "block": {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1},
        })
    return {"enable": 1, "area": area}


def rasterize_zones(polygons, cols, rows):
    """Rasterize the union of Protect inclusion polygons onto a cols x rows grid."""
    if not polygons or cols <= 0 or rows <= 0:
        return None
    cells = []
    offsets = (0.5, 0.15, 0.85)
    for r in range(rows):
        for c in range(cols):
            hit = False
            for ox, oy in ((0.5, 0.5), (0.15, 0.15), (0.85, 0.15), (0.15, 0.85), (0.85, 0.85)):
                px = (c + ox) * 1000.0 / cols
                py = (r + oy) * 1000.0 / rows
                if any(point_in_polygon(px, py, poly) for poly in polygons):
                    hit = True
                    break
            cells.append("1" if hit else "0")
    return "".join(cells)


def changes(fn, body, *, sync_masks=False, sync_zones=False):
    if fn == "ChangeIspSettings":
        for name, field in IMAGE.items():
            value = body.get(name)
            if percent(value):
                yield "Image", field, round(value * 255 / 100)
        mode = body.get("irLedMode")
        if mode in ("auto", "off"):
            yield "IrLights", "state", mode.title()
        if sync_masks:
            for key in ("privacyZones", "masks"):
                if key in body and body[key] is not None:
                    polys = parse_polygons(body[key])
                    if polys is not None:
                        yield "Mask", "polygons", polys
                        break
    elif fn == "ChangeSoundLedSettings":
        enabled = body.get("ledFaceEnabled", body.get("ledEnabled"))
        if type(enabled) in (bool, int) and enabled in (0, 1):
            yield "PowerLed", "eDoorbellLightState", "On" if enabled else "KeepOff"
    elif fn == "ChangeAnalyticsSettings":
        value = body.get("sensitivity")
        if percent(value):
            yield "MdAlarm", "sensitivity", 50 - round(value * 49 / 100)
        if sync_zones:
            for key in ("motionZones", "zones"):
                if key in body and body[key] is not None:
                    polys = parse_polygons(body[key])
                    if polys:
                        yield "MdAlarm", "polygons", polys
                        break
        if sync_masks:
            for key in ("privacyZones", "masks"):
                if key in body and body[key] is not None:
                    polys = parse_polygons(body[key])
                    if polys is not None:
                        yield "Mask", "polygons", polys
                        break


def patch(key, current, fields):
    if key == "IrLights":
        current.setdefault("channel", 0)
    if current.get("channel") != 0:
        return
    if key == "Image":
        if not all(type(current.get(k)) is int and 0 <= current[k] <= 255
                   for k in IMAGE.values()):
            return
        current.update(fields)
    elif key == "PowerLed":
        if current.get("state") not in ("On", "Off") or current.get(
            "eDoorbellLightState") not in ("On", "Off", "KeepOff", "KeepOn"):
            return
        current.update(fields)
    elif key == "IrLights":
        if current.get("state") not in ("Auto", "Off"):
            return
        current.update(fields)
    elif key == "Mask":
        if "polygons" not in fields:
            return
        screen_w, screen_h = 1024, 768
        existing = current.get("area")
        if isinstance(existing, list) and existing and isinstance(existing[0], dict):
            scr = existing[0].get("screen")
            if (isinstance(scr, dict) and type(scr.get("width")) is int and type(scr.get("height")) is int
                    and scr["width"] > 0 and scr["height"] > 0):
                screen_w, screen_h = scr["width"], scr["height"]
        converted = polygons_to_masks(fields["polygons"], screen_w, screen_h)
        current["enable"] = converted["enable"]
        current["area"] = converted["area"]
    elif key == "MdAlarm":
        if "sensitivity" in fields:
            # Only a single full-day schedule has an unambiguous global slider.
            slots = current.get("sens")
            new = current.get("newSens")
            if (isinstance(slots, list) and len(slots) == 1 and isinstance(new, dict)
                    and isinstance(slots[0], dict)
                    and all(slots[0].get(k) == v for k, v in
                            dict(beginHour=0, beginMin=0, endHour=23, endMin=59).items())
                    and type(slots[0].get("sensitivity")) is int
                    and type(new.get("sensDef")) is int):
                slots[0]["sensitivity"] = new["sensDef"] = fields["sensitivity"]
        if "polygons" in fields:
            scope = current.get("scope")
            if isinstance(scope, dict):
                cols, rows = scope.get("cols"), scope.get("rows")
                if (type(cols) is int and type(rows) is int
                        and 1 <= cols <= 64 and 1 <= rows <= 64):
                    table = rasterize_zones(fields["polygons"], cols, rows)
                    if table and len(table) == cols * rows:
                        scope["table"] = table


class Settings:
    def __init__(self, camera, enabled: bool, sync_masks: bool = False, sync_zones: bool = False):
        self.camera = camera
        self.enabled = enabled
        self.sync_masks = sync_masks
        self.sync_zones = sync_zones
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
            groups = [z["objectTypes"] for z in containers if isinstance(z, dict)
                      and isinstance(z.get("objectTypes"), list)]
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
            for key, field, value in changes(fn, body, sync_masks=self.sync_masks, sync_zones=self.sync_zones):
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
                        print("Verified camera update", key)
                except PermissionError:
                    self.enabled = False
                    logging.warning("Camera denied %s, disabling settings writes", key)
                    break
                except Exception as exc:
                    logging.warning("%s sync failed (%s)", key, type(exc).__name__)
        return {}
