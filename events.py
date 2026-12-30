"""Camera levels to Protect events. Polling is independent of snapshots and settings."""
import asyncio
import time
import itertools

tracks = itertools.count(int(time.time()*1000) % 100000000)


def frame(kind, start, track, edge, mono, size):
    stamp = int(time.time()*1000)
    if kind == "motion":
        return dict(clockBestMonotonic=mono, clockMonotonic=mono, clockStream=mono,
            clockStreamRate=1000, clockBestWall=start if edge=="leave" else stamp, clockWall=stamp,
            edgeType="stop" if edge=="leave" else "start", eventId=track,eventType="motion",
            levels={"0":47},motionHeatmap="",motionSnapshot="motionsnap.jpg" if edge=="leave" else "")
    # GetEvents has neither bounding boxes nor a measured confidence.
    coord = [0,0,1000,1000]
    desc = dict(trackerID=track, name="", confidenceLevel=90, coord=coord,
        objectType=kind, zones=[1], lines=[], loiterZones=[], intelligenceZones=[],
        secondLensZones=[], stationary=False, attributes=None, coord3d=[-1,-1],
        boxColor={"person":"red","vehicle":"cyan","animal":"white"}[kind],
        firstShownTimeMs=start, idleSinceTimeMs=0, tag="")
    data = dict(clockBestMonotonic=mono, clockMonotonic=mono, clockStream=mono,
        clockStreamRate=1000, clockBestWall=start if edge=="leave" else stamp, clockWall=stamp,
        edgeType=edge, eventId=track,eventType="motion",objectTypes=[kind],
        zonesStatus={"1":dict(level=80,status=edge)}, displayTimeoutMSec=600,
        descriptors=[] if edge=="leave" else [desc],smartDetectSnapshotFullFoV="",
        smartDetectSnapshotFullFoVHeight=0,smartDetectSnapshotFullFoVWidth=0,
        smartDetectSnapshots=[])
    if edge != "moving":
        pic = "motionsnap.jpg" if edge=="leave" else ""
        data.update(levels={"0":47},motionHeatmap="",motionSnapshot=pic,smartDetectSnapshot=pic)
    if edge=="leave":
        crop = f"object_{track}.jpg"
        data.update(smartDetectSnapshotFullFoV=f"full_{track}.jpg",
            smartDetectSnapshotFullFoVHeight=size[1],smartDetectSnapshotFullFoVWidth=size[0],
            trackerIDAttrMap={str(track):dict(objectType=kind,zone=[1])},
            smartDetectSnapshots=[dict(trackerID=track,clockBestMonotonic=mono,clockBestWall=stamp,
                confidenceLevel=90,coord=coord,framingRect=coord,reVerifyEligible=False,
                smartDetectSnapshot=crop,smartDetectSnapshotName=crop,smartDetectSnapshotType=kind,
                smartDetectSnapshotWidth=size[0],smartDetectSnapshotHeight=size[1])])
    return data


def read(field, *, motion=False):
    if not isinstance(field,dict):
        return None
    support, alarm = field.get("support", 1 if motion else None), field.get("alarm_state")
    if any(type(x) is not int or x not in (0,1) for x in (support,alarm)):
        return None
    return bool(support and alarm)


async def events(camera, settings, reply, boot, pictures):
    button = None
    active, seen, ended = {}, {}, {}
    failed = False
    while True:
        t = time.monotonic()
        try:
            v = await asyncio.wait_for(camera.events(), 8)
            if not isinstance(v,dict):
                raise ValueError
            if failed:
                print("Camera event polling recovered")
            failed = False
        except Exception as exc:
            if not failed:
                print("Camera events unavailable",type(exc).__name__)
            failed, v = True, {}
        now = time.monotonic()
        mono = int((now-boot)*1000)
        state = read(v.get("visitor"))
        # Only an observed release rearms the button. Never infer a press from elapsed time.
        if state is not None:
            if state and button is False:
                pictures.capture()
                await reply("MCUEventMessage",dict(eventType="EventRingButtonPressed",
                            clockWall=int(time.time()*1000),clockMonotonic=mono))
                print("Ring sent")
            button = state
        ai = v.get("ai")
        if not isinstance(ai,dict):
            ai = {}
        for kind, field in (("person",ai.get("people")), ("vehicle",ai.get("vehicle")),
                            ("animal",ai.get("dog_cat")), ("motion",v.get("md"))):
            value = read(field, motion=kind == "motion")
            if value is not None:
                seen[kind] = now
            disabled = kind not in settings.allowed
            stale = now - seen.get(kind,now) >= 16
            if value and not disabled:
                ended.pop(kind,None)
                if kind not in active:
                    pictures.capture()
                    active[kind] = (int(time.time()*1000),next(tracks))
                    edge = "enter"
                else:
                    edge = "moving"
            elif kind in active:
                if value is False:
                    ended.setdefault(kind,now)
                edge = "leave" if disabled or stale or now-ended.get(kind,now)>=2 else "moving"
            else:
                continue
            if kind == "motion" and edge == "moving":
                continue
            start, track = active[kind]
            await reply("EventAnalytics" if kind=="motion" else "EventSmartDetect",
                        frame(kind,start,track,edge,mono,pictures.size))
            if edge != "moving":
                print("Detection",kind,edge)
            if edge == "leave":
                active.pop(kind)
                ended.pop(kind,None)
        await asyncio.sleep(max(0.1, (1 if failed else .5)-(time.monotonic()-t)))
