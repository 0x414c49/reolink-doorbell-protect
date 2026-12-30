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


def cross(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])


def intersects(a, b, c, d):
    for i in (0, 1):
        if max(min(a[i], b[i]), min(c[i], d[i])) > min(max(a[i], b[i]), max(c[i], d[i])):
            return False
    return cross(a,b,c)*cross(a,b,d) <= 0 and cross(c,d,a)*cross(c,d,b) <= 0


def parse_polygons(container, limit=32):
    """Reject the entire update on malformed geometry. Only [] means clear."""
    if container == []:
        return ()
    if isinstance(container, dict):
        container = list(container.values())
    if not isinstance(container, list) or not 1 <= len(container) <= limit:
        return None
    polygons = []
    normalized = pixels = False
    for item in container:
        if not isinstance(item, dict):
            return None
        values = [item[k] for k in ("coord", "coordinates", "points") if k in item]
        if len(values) != 1 or not isinstance(values[0], list) or not values[0]:
            return None
        raw = values[0]
        if len(raw) > 130:
            return None
        if not isinstance(raw[0], (list, tuple)):
            raw = [raw[i:i+2] for i in range(0, len(raw), 2)]
        if not 3 <= len(raw) <= 65 or any(not isinstance(p, (list, tuple)) or len(p) != 2 for p in raw):
            return None
        if any(type(x) not in (int, float) or not 0 <= x <= 1000 for p in raw for x in p):
            return None
        # Integer-only 0/1 shapes need a normalized sibling to establish units.
        if any(x > 1 for p in raw for x in p):
            if any(0 < x < 1 for p in raw for x in p):
                return None
            pixels = True
        elif any(type(x) is float for p in raw for x in p):
            normalized = True
        polygons.append(raw)

    if pixels and any(all(x <= 1 for p in raw for x in p) for raw in polygons):
        return None
    if not pixels and not normalized:
        return None
    scale = 1 if pixels else 1000
    result = []
    for raw in polygons:
        pts = tuple((x*scale, y*scale) for x,y in raw)
        if pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(set(pts)) != len(pts) or not 3 <= len(pts) <= 64:
            return None
        # Remove straight-through handles only. Backtracking edges remain invalid.
        pts = tuple(b for a, b, c in zip(pts[-1:] + pts[:-1], pts, pts[1:] + pts[:1])
                    if cross(a, b, c) or not all(min(x,z) <= y <= max(x,z) for x,y,z in zip(a,b,c)))
        if len(pts) < 3 or not sum(cross(pts[0], pts[i-1], pts[i]) for i in range(2,len(pts))):
            return None
        edges = list(zip(pts, pts[1:] + pts[:1]))
        for i, (a,b) in enumerate(edges):
            if cross(pts[i-1], a, b) == 0:
                return None
            for j in range(i+2, len(edges)):
                if not (i == 0 and j == len(edges)-1) and intersects(a,b,*edges[j]):
                    return None
        result.append(pts)
    return tuple(result)


def polygons_to_masks(polygons, screen_w, screen_h, max_masks=MAX_MASKS):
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


def overlaps(poly, left, top, right, bottom):
    """Clip to the cell. Touching only its boundary does not activate it."""
    for axis, bound, sign in ((0,left,1), (0,right,-1), (1,top,1), (1,bottom,-1)):
        clipped = []
        prev = poly[-1]
        for point in poly:
            inside = (point[axis]-bound)*sign >= 0
            if inside != ((prev[axis]-bound)*sign >= 0):
                t = (bound-prev[axis])/(point[axis]-prev[axis])
                other = prev[1-axis] + t*(point[1-axis]-prev[1-axis])
                clipped.append((bound,other) if axis == 0 else (other,bound))
            if inside:
                clipped.append(point)
            prev = point
        if len(clipped) < 3:
            return False
        poly = clipped
    return abs(sum(cross(poly[0], poly[i-1], poly[i]) for i in range(2,len(poly)))) > 1e-10


def rasterize_zones(polygons, cols, rows):
    if not polygons or not (1 <= cols <= 64 and 1 <= rows <= 64):
        return None
    cells = ["0"] * (rows*cols)
    for poly in polygons:
        xs, ys = zip(*poly)
        for r in range(math.floor(min(ys)*rows/1000), math.ceil(max(ys)*rows/1000)):
            for c in range(math.floor(min(xs)*cols/1000), math.ceil(max(xs)*cols/1000)):
                if overlaps(poly, c*1000/cols, r*1000/rows, (c+1)*1000/cols, (r+1)*1000/rows):
                    cells[r*cols+c] = "1"
    return "".join(cells) if "1" in cells else None


def geometry(body, aliases, limit):
    keys = [k for k in aliases if k in body]
    if not keys:
        return None
    polygons = parse_polygons(body[keys[0]], limit) if len(keys) == 1 else None
    if polygons is None:
        logging.warning("Ignoring invalid or ambiguous %s", keys[0])
    return polygons


def changes(fn, body, *, sync_masks=False, sync_zones=False):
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
        if type(enabled) in (bool, int) and enabled in (0, 1):
            yield "PowerLed", "eDoorbellLightState", "On" if enabled else "KeepOff"
    elif fn == "ChangeAnalyticsSettings":
        value = body.get("sensitivity")
        if percent(value):
            yield "MdAlarm", "sensitivity", 50 - round(value * 49 / 100)
        if sync_zones:
            polys = geometry(body, ("motionZones", "zones"), 32)
            if polys:
                yield "MdAlarm", "polygons", polys
    if sync_masks and fn in ("ChangeIspSettings", "ChangeAnalyticsSettings"):
        polys = geometry(body, ("privacyZones", "masks"), MAX_MASKS)
        if polys is not None:
            yield "Mask", "polygons", polys


def mask_screen(current):
    areas = current.get("area")
    if not isinstance(areas, list) or len(areas) > MAX_MASKS:
        return None
    if not areas:
        return (1024, 768) if current.get("enable") in (0, 1) else None
    dimensions = None
    for area in areas:
        screen = area.get("screen") if isinstance(area, dict) else None
        if not isinstance(screen, dict):
            return None
        size = screen.get("width"), screen.get("height")
        if any(type(x) is not int or x <= 0 for x in size) or (dimensions and size != dimensions):
            return None
        dimensions = size
    return dimensions


def patch(key, current, fields):
    """Return only fields that the camera schema allowed us to apply."""
    if key == "IrLights":
        current.setdefault("channel", 0)
    if current.get("channel") != 0:
        return set()
    if key == "Mask":
        screen = mask_screen(current)
        if not screen:
            logging.warning("Skipping mask sync without verified screen dimensions")
            return set()
        current.update(polygons_to_masks(fields["polygons"], *screen))
        return {"polygons"}
    if key == "MdAlarm":
        applied = set()
        if "sensitivity" in fields:
            mode = current.get("useNewSens", 0)
            slots, new = current.get("sens"), current.get("newSens")
            if (type(mode) is int and mode == 1 and isinstance(new, dict)
                    and type(new.get("sensDef")) is int):
                new["sensDef"] = fields["sensitivity"]
                applied.add("sensitivity")
            elif (type(mode) is int and mode == 0 and isinstance(slots, list) and len(slots) == 1
                  and isinstance(slots[0], dict) and type(slots[0].get("sensitivity")) is int
                  and all(slots[0].get(k) == v for k,v in
                          dict(beginHour=0, beginMin=0, endHour=23, endMin=59).items())):
                slots[0]["sensitivity"] = fields["sensitivity"]
                applied.add("sensitivity")
        scope = current.get("scope")
        if "polygons" in fields and isinstance(scope, dict):
            cols, rows = scope.get("cols"), scope.get("rows")
            if type(cols) is int and type(rows) is int:
                table = rasterize_zones(fields["polygons"], cols, rows)
                if table:
                    scope["table"] = table
                    applied.add("polygons")
        return applied
    if key == "Image":
        if not all(type(current.get(k)) is int and 0 <= current[k] <= 255 for k in IMAGE.values()):
            return set()
    elif key == "PowerLed":
        if current.get("state") not in ("On", "Off") or current.get(
            "eDoorbellLightState") not in ("On", "Off", "KeepOff", "KeepOn", "Always"):
            return set()
    elif key == "IrLights" and current.get("state") not in ("Auto", "Off"):
        return set()
    current.update(fields)
    return set(fields)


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
                    print("Settings baseline", key, field)
                elif self.seen[token] != value:
                    pending.setdefault(key, {})[field] = value
            for key, fields in pending.items():
                try:
                    current = await self.camera.get("Get" + key, key)
                    desired = deepcopy(current)
                    if key == "MdAlarm" and "polygons" in fields:
                        applied = await asyncio.to_thread(patch, key, desired, fields)
                    else:
                        applied = patch(key, desired, fields)
                    if applied != fields.keys():
                        logging.warning("Skipped unsupported %s fields", key)
                    if not applied:
                        continue
                    actual = current
                    if desired != current:
                        await self.camera.set("Set" + key, key, desired)
                        actual = await self.camera.get("Get" + key, key)
                    if actual != desired:
                        logging.warning("%s readback mismatch", key)
                    else:
                        for field in applied:
                            self.seen[key, field] = fields[field]
                        print("Verified camera update", key)
                except PermissionError:
                    self.enabled = False
                    logging.warning("Camera denied %s, disabling settings writes", key)
                    break
                except Exception as exc:
                    logging.warning("%s sync failed (%s)", key, type(exc).__name__)
        return {}
