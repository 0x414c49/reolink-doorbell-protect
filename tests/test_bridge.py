"""Run with ./check inside a network-isolated container only."""
import asyncio, os, socket, sys, tempfile
from pathlib import Path
import aiohttp
from lab import Controller, Clip, PASSWORD, TOKEN, SESSION, until
from test_lab import Camera
from test_talkback import frames
from camera import Camera as Client, CameraError
from aiohttp import web

NVR, IP, SOURCE = "127.0.7.1", "127.0.7.2", "127.0.7.3"

class Doorbell(Camera):
    image = dict(channel=0, bright=128, contrast=100, sharpen=90, saturation=120, hue=60)
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.writes = []

    async def cgi(self, req):
        cmd = req.query["cmd"]
        if cmd in ("GetImage","Snap") and hasattr(self, "gate"):
            await self.gate.wait()
        if cmd not in ("GetImage","SetImage"):
            return await super().cgi(req)
        assert req.query["token"] == SESSION
        if cmd == "SetImage":
            self.image = (await req.json())[0]["param"]["Image"]
            self.writes.append(self.image["bright"])
        return web.json_response([dict(cmd=cmd,code=0,value=dict(Image=self.image,rspCode=200))])


async def run(folder):
    k = Doorbell(SOURCE,folder, main=Clip("2560x1920",20,"4096k",2),
                 sub=Clip("640x480",10,"512k",2),snap="2560x1920")
    c = Controller(NVR,folder)
    await k.start()
    await c.start()
    try:
        async with Client(SOURCE,"shim",PASSWORD,folder,"00"*32):
            raise AssertionError("incorrect camera pin accepted")
    except CameraError:
        assert k.logins==0
    print("PASS wrong certificate rejected before camera login")
    secret = folder/"pass"
    secret.write_text(PASSWORD)
    state = folder/"state"
    lines = []
    async def pump(p):
        async for line in p.stdout:
            s = line.decode().strip()
            if any(x in s for x in [PASSWORD, TOKEN, SESSION,"PRIVATE KEY"]):
                lines.append("LEAK")
            else:
                lines.append(s)

    async def start(use_env=False):
        credential = (dict(REOLINK_PASSWORD=PASSWORD) if use_env else
                      dict(REOLINK_PASSWORD_FILE=str(secret)))
        proc = await asyncio.create_subprocess_exec(sys.executable,"-u","main.py",
            stdout=-1,stderr=-2,env=dict(os.environ, PATH="/usr/local/bin:"+os.environ["PATH"],
            NVR_HOST=NVR, BRIDGE_IP=IP,
            REOLINK_HOST=SOURCE, REOLINK_USER="shim", **credential,
            STATE_DIR=str(state), CAMERA_CONTROL="true"))
        return proc, asyncio.create_task(pump(proc))

    async def stop():
        if p.returncode is None:
            p.terminate()
        await asyncio.wait_for(p.wait(),10)
        await task
        assert "LEAK" not in lines
    p,task = await start()
    try:
        await until(lambda:any("window open" in m for m in lines),10,"pairing listener")
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
            sock.bind((NVR,0))
            sock.settimeout(2)
            sock.sendto(b"\1\0\0\0",(IP,10001))
            packet = await asyncio.to_thread(sock.recv,512)
            assert bytes.fromhex((state/"bridge.mac").read_text()) in packet
        url = f"https://{IP}/api/1.2/"
        for src in ("127.0.7.9", NVR):
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(local_addr=(src,0),ssl=False)) as x:
                async with x.get(url+"status") as r:
                    if src!=NVR:
                        assert r.status==403
                        continue
                    assert (await r.json())["board"]["name"]=="UVC Doorbell Lite"
                async with x.post(url+"login",json={}) as r:
                    assert r.status==200
                async with x.post(url+"manage",json=dict(mgmt=dict(token=TOKEN,protocol="wss"))) as r:
                    assert r.status==200
        await until(c.connected.is_set,10,"control")
        assert c.queries[0]=={"token":TOKEN}
        assert c.hellos[0]["payload"]["features"]["speaker"] is True
        talk = {"typeFmt":"aac","bindPort":7005}
        assert (await c.ask("ChangeTalkbackSettings",talk))["payload"]==talk
        await c.ask("ubnt_avclient_paramAgreement")
        await until(lambda:k.polls>=2)
        print("PASS discovery, source restriction, pairing and camera login")
        await c.arm()
        def ask():
            return c.ask("GetRequest",dict(uri=f"https://{NVR}:7444/upload/snap",what="snapshot"))
        changes = [("ChangeIspSettings", {"brightness":n}) for n in (50,80,40,60)]
        changes += [("ChangeSoundLedSettings", {"ledEnabled":True}),
                    ("ChangeAnalyticsSettings", {"sensitivity":40})]
        replies = await asyncio.gather(*(c.ask(fn,body) for fn,body in changes), ask(),
            c.ask("ChangeSmartDetectSettings",{"objectTypes":["person"]}),
            c.ask("ChangeSmartMotionSettings",{"objectTypes":["person","animal","vehicle"]}))
        assert [r["payload"] for r in replies[:6]] == [body for _,body in changes]
        assert k.writes==[204,102,153] and k.image["contrast"]==100
        assert c.uploads[-1][1]["payload"][1]==k.jpeg
        print("PASS connect burst, ordered settings, echoed replies, smart filters and snapshot")
        k.snap_fail=True
        ring = lambda: sum(e["functionName"]=="MCUEventMessage" for e in c.events)
        k.state.update(visitor=1,people=1,vehicle=1,dog_cat=1,md=1)
        await ask()
        await until(lambda:ring()==1,5,"ring during snapshot refusal")
        del k.state["visitor"]
        await asyncio.sleep(.8)
        k.state["visitor"]=1
        k.valid=False
        await until(lambda:k.logins==2,6,"renewal")
        await asyncio.sleep(1)
        assert ring()==1
        k.state.update(visitor=0,people=0,vehicle=0,dog_cat=0,md=0)
        k.snap_fail=False
        await ask()
        assert c.uploads[-1][1]["payload"][1]==k.jpeg
        def edges(fn):
            return [e["payload"] for e in c.events if e["functionName"]==fn]
        await until(lambda:len([e for e in edges("EventSmartDetect") if e["edgeType"]=="leave"])==3,7,"detections")
        assert {e["objectTypes"][0] for e in edges("EventSmartDetect")}=={"animal","person","vehicle"}
        assert [e["edgeType"] for e in edges("EventAnalytics")]==["start","stop"]
        print("PASS ring through snapshot failure, partial poll, re-login, motion, three smart classes and JPEG upload")
        await until(lambda:all(m and len(m[-1].video())>=20 for m in c.media.values()),30,"video")
        for streams in c.media.values():
            assert streams[-1].audio()
            await asyncio.to_thread(streams[-1].decode)
        assert k.plays==2
        print("PASS three decodable streams from",k.plays,"RTSP sessions")
        before = len(c.media[7550][-1].audio())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.bind((NVR,0))
            for packet in frames():
                sender.sendto(packet,(IP,talk["bindPort"]))
                await asyncio.sleep(1024/22050)
        await until(lambda:k.talked,12,"speaker playback and teardown")
        assert len(c.media[7550][-1].audio())>before
        print("PASS negotiated talkback while camera audio continued")

        k.gate = asyncio.Event()
        before = len(c.uploads)
        captured = k.snaps
        snaps = [asyncio.create_task(ask()) for _ in range(12)]
        writes = [asyncio.create_task(c.ask("ChangeIspSettings", {"brightness":n})) for n in range(40)]
        try:
            await asyncio.sleep(.1)
            reply = await c.ask("NetworkStatus", timeout=2)
            assert reply["payload"]["connectionState"] == 2
        finally:
            k.gate.set()
        snap_results = [r["payload"] for r in await asyncio.gather(*snaps)]
        write_results = [r["payload"] for r in await asyncio.gather(*writes)]
        assert {"error":"busy"} in snap_results and {"error":"busy"} in write_results
        assert len(c.uploads)-before == snap_results.count({})
        assert k.snaps == captured+1
        accepted = [r["brightness"] for r in write_results if "brightness" in r]
        assert k.writes[3:] == [round(n*255/100) for n in accepted]
        print("PASS saturated queues, status while blocked, ordered accepted edits and explicit busy replies")
        await stop()
        c.connected.clear()
        p,task = await start(use_env=True)
        await until(c.connected.is_set,10,"paired restart")
        assert c.queries[-1]=={} and c.headers[-1]["adopted"]=="true"
        assert c.headers[0]["device-id"]==c.headers[-1]["device-id"]
        print("PASS restart with persistent identity")
        await c.ask("ubnt_avclient_paramAgreement")
        initial = len(c.hellos)
        await c.ws.close()
        await until(lambda:len(c.hellos)>initial,12,"WSS reconnect")
        assert not c.queries[-1] and c.headers[-1]["adopted"]=="true"
        print("PASS controller reconnect without readoption")
    except Exception:
        print("Bridge diagnostics",lines[-18:])
        raise
    finally:
        await stop()
        await c.stop()
        await k.stop()


if __name__=="__main__":
    assert not any(n != "lo" and int(Path(f"/sys/class/net/{n}/flags").read_text(),16)&1
                   for _,n in socket.if_nameindex())
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(Path(d)))
