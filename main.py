"""Standalone Reolink bridge. See README.md for network and identity setup."""
import fcntl
import socket
import signal
import struct
from ipaddress import IPv4Address
import asyncio
from datetime import datetime, timezone
from events import events
import json
import logging
import os
import re
import ssl
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from media import Streams
from camera import Camera, CameraError
from settings import Settings
from talkback import Talkback

try:
    HOST = str(IPv4Address(os.environ["NVR_HOST"]))
    IP = str(IPv4Address(os.environ["BRIDGE_IP"]))
    SOURCE = str(IPv4Address(os.environ["REOLINK_HOST"]))
    USER = os.environ.pop("REOLINK_USER")
    PASSWORD = os.environ.pop("REOLINK_PASSWORD", "") or Path(
        os.getenv("REOLINK_PASSWORD_FILE", "/run/secrets/password")).read_text().rstrip("\r\n")
except (KeyError, OSError, ValueError):
    raise SystemExit("Check configured IPv4 addresses, camera user and password source") from None
TALKBACK = os.getenv("TALKBACK", "true").lower() == "true"
if not PASSWORD or len({HOST, IP, SOURCE}) != 3:
    raise SystemExit("Set three distinct IPv4 addresses and a nonempty camera password")
MODEL = "UVC Doorbell Lite"
NAME = os.getenv("BRIDGE_NAME", "Front Door")[:48]
SYSID = 0xa061
# Public model GUID, common to every Doorbell Lite. Device IDs are generated locally.
GUID = "faeb2edd-6165-453c-bceb-0470469f3919"
PLATFORM = os.getenv("PLATFORM", "sav530q")
FW = os.getenv("FW", "5.6.27")
BUILD = os.getenv("BUILD", "92ebf37.260724.1639")
STATE = Path(os.getenv("STATE_DIR", "/state"))
KEY, CERT, PIN, TOKEN = [STATE / f for f in ("key.pem","device.pem","console.pem","token")]
FLAGS = dict(doorbell=True, speaker=TALKBACK, hasSpeaker=TALKBACK, mic=1, hasWifi=False, smartDetect=["person","vehicle","animal"],
             smartDetectTypes=["person","vehicle","animal"],hasSmartDetect=True,
             videoCodecs=["h264"], audioCodecs=["aac"],motionDetect=["enhanced"],videoMode=["default"])
BOOT = time.monotonic()
logging.getLogger("aiohttp").setLevel(logging.CRITICAL)

def save(file, data):
    tmp = file.with_suffix(".pending")
    tmp.write_text(data)
    tmp.replace(file)

def claim_state():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    path = STATE/"bridge.mac"
    if not path.exists() and any(f.name != "bridge.lock" for f in STATE.iterdir()):
        raise SystemExit("Refusing an existing foreign identity directory")
    lock = (STATE/"bridge.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not path.exists():
        if any(f.name != "bridge.lock" for f in STATE.iterdir()):
            raise SystemExit("Refusing an existing foreign identity directory")
        save(path, "02" + os.urandom(5).hex().upper())
    return lock, path.read_text()


class Discovery(asyncio.DatagramProtocol):
    last = -10

    def connection_made(self, transport):
        self.transport = transport
        mac = bytes.fromhex(MAC)
        pair = mac + socket.inet_aton(IP)
        fields = [(1,mac),(2,pair),(47,pair),(3,FW.encode()),(11,NAME.encode()),
                  (12,PLATFORM.encode()),(15,struct.pack(">HH",1,443)),
                  (16,struct.pack("<H",SYSID)),(20,MODEL.encode()),(23,b"\1")]
        body = b"".join(struct.pack(">BH", k, len(v)) + v for k,v in fields)
        self.packet = struct.pack(">BBH",1,0,len(body)) + body

    def datagram_received(self, data, peer):
        if peer[0] == HOST and data == b"\1\0\0\0" and time.monotonic() - self.last >= 1:
            self.last = time.monotonic()
            self.transport.sendto(self.packet, peer)


def identity():
    os.umask(0o077)
    if not CERT.exists():
        subprocess.run(["openssl","req","-new","-x509","-newkey","ec",
            "-pkeyopt","ec_paramgen_curve:prime256v1","-nodes","-days","1825",
            "-keyout",str(KEY),"-out",str(CERT),"-subj","/CN=Doorbell Bridge",
            "-addext","subjectAltName=IP:"+IP],check=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    return ctx

async def controller():
    # Trust on first use, before accepting any adoption secret.
    if not PIN.exists():
        if TOKEN.exists():
            raise RuntimeError("Missing console pin")
        _, writer = await asyncio.wait_for(asyncio.open_connection(
            HOST,7442,ssl=ssl._create_unverified_context()),6)
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        writer.close()
        save(PIN, ssl.DER_cert_to_PEM_cert(der))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    ctx.load_verify_locations(cafile=str(PIN))
    ctx.load_cert_chain(CERT, KEY)
    return ctx

async def pair(tls):
    if TOKEN.exists():
        return TOKEN.read_text()
    ready = asyncio.Event()
    async def api(req):
        if req.remote != HOST:
            print("Rejected non-console peer")
            raise web.HTTPForbidden()
        action = req.match_info["action"]
        print("Pairing",action)
        if action == "status" and req.method == "GET":
            return web.json_response(dict(fw=dict(semver=FW), board=dict(hwaddr=MAC,name=MODEL)))
        if action == "login" and req.method == "POST":
            return web.json_response({})
        if action != "manage" or req.method != "POST":
            raise web.HTTPNotFound()
        try:
            mgmt = (await req.json())["mgmt"]
            code = mgmt["token"]
            if mgmt["protocol"] != "wss" or not re.fullmatch(r"[!-~]{1,4096}",code):
                raise ValueError
        except (ValueError,TypeError,KeyError):
            raise web.HTTPBadRequest()
        if TOKEN.exists():
            raise web.HTTPConflict()
        save(TOKEN,code)
        ready.set()
        return web.json_response({})
    app = web.Application(client_max_size=8192)
    app.router.add_route("*","/api/1.2/{action:login|status|manage}",api)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
    await runner.setup()
    transport = None
    try:
        await web.TCPSite(runner,IP,443,ssl_context=tls).start()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("",10001))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton("233.89.188.1") + socket.inet_aton(IP))
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Discovery, sock=sock)
        print("Adoption window open for 5 minutes")
        await asyncio.wait_for(ready.wait(),300)
    finally:
        if transport:
            transport.close()
        await runner.cleanup()
    print("Pairing token stored, management listener closed")
    return TOKEN.read_text()

def hello(token, features):
    return dict(adoptionCode=token,connectionHost=HOST,connectionSecurePort=7442,
        cameraName=NAME,name=NAME,model=MODEL,lensmodel=MODEL,ip=IP,mac=MAC,
        hwaddr=bytes.fromhex(MAC).hex(":"),hwrev=19,sysid=SYSID,platform=PLATFORM,
        firmwareBuild=BUILD,fwVersion=FW,semver="v"+FW,features=features,
        isDoorbellSeries=True,isGen5s=True,protocolVersion=67,rebootTimeoutSec=30,
        upgradeTimeoutSec=150,idleTime=100,totalLoad=0.1,uptime=max(1,int(time.monotonic()-BOOT)))

class Pictures:
    size = (2560,1920)

    def __init__(self, camera):
        self.camera = camera
        self.cached = None
        self.at = 0
        self.latest = None
        self.completed = 0

    async def take(self):
        try:
            image = await asyncio.wait_for(self.camera.snapshot(), 6)
            i = 2
            while i+9 < len(image) and image[i] == 255:
                if image[i+1] in (192,193,194):
                    h,w = struct.unpack_from(">HH",image,i+5)
                    if w and h:
                        self.size = (w,h)
                        return image
                    break
                i += 2 + int.from_bytes(image[i+2:i+4],"big")
        except Exception as exc:
            print("Picture unavailable",type(exc).__name__)
        return None

    def capture(self):
        if self.cached is None or (self.cached.done() and time.monotonic()-self.at > 1):
            self.at = time.monotonic()
            self.cached = asyncio.create_task(self.take())

    async def upload(self,session,tls,payload,requested):
        uri = payload.get("uri","")
        u = urlsplit(uri)
        if (u.scheme != "https" or u.hostname != HOST or u.username is not None
                or (u.port or 443) not in (7442,7444,443,6666)):
            return
        if payload.get("what") not in ("snapshot", None) and self.cached and time.monotonic()-self.at < 120:
            image = await self.cached
        else:
            # Concurrent requests can share a capture, but each gets its own upload.
            if requested > self.completed:
                self.latest = await self.take()
                self.completed = time.monotonic()
            image = self.latest
        if not image:
            return
        form = aiohttp.FormData()
        for k,v in (payload.get("formFields") or {}).items():
            form.add_field(k,str(v))
        form.add_field("payload",image,filename="snapshot.jpg",content_type="image/jpeg")
        async with session.post(uri,data=form,ssl=tls,allow_redirects=False,timeout=5) as resp:
            print("Snapshot HTTP",resp.status)


async def control(session,tls,token,camera,talk,speaker):
    adopted = (STATE/"adopted").exists()
    headers = {"Host":HOST,"Origin":"http://ws_camera_proto_secure_transfer",
        "Pragma":"no-cache","Cache-Control":"no-cache","Connection":"close, Upgrade",
        "adopted":str(adopted).lower(),"camera-mac":MAC,"camera-model":hex(SYSID),"camera-ip":IP,
        "camera-firmware":FW,"x-guid":GUID,"device-id":str(uuid.uuid5(uuid.NAMESPACE_DNS,MAC))}
    streams = Streams(HOST,SOURCE,USER,PASSWORD,int(os.getenv("RTSP_PORT","554")))
    features = dict(FLAGS, speaker=speaker, hasSpeaker=speaker)
    seq = 0
    writes = asyncio.Queue(32)
    snapshots = asyncio.Queue(8)
    settings = Settings(
        camera,
        os.getenv("CAMERA_CONTROL","false").lower()=="true",
        sync_masks=os.getenv("SYNC_MASKS","false").lower()=="true",
        sync_zones=os.getenv("SYNC_ZONES","false").lower()=="true",
    )
    pictures = Pictures(camera)
    async def worker(queue):
        while True:
            fn, body, msg_id, requested = await queue.get()
            try:
                if fn == "GetRequest":
                    await pictures.upload(session,tls,body,requested)
                else:
                    await settings.handle(fn,body)
            except Exception as exc:
                print("Camera operation failed",type(exc).__name__)
            await reply(fn, {} if fn == "GetRequest" else body, msg_id)

    def done(task):
        if not task.cancelled() and task.exception():
            print("Session task failed",type(task.exception()).__name__)
            asyncio.create_task(ws.close())

    async def reply(fn,data,ref=0):
        nonlocal seq
        seq += 1
        obj = {"from":"ubnt_avclient","to":"UniFiVideo","functionName":fn,
               "messageId":seq,"inResponseTo":ref,"responseExpected":False,"payload":data}
        if fn in ("EventSmartDetect", "MCUEventMessage","EventAnalytics"):
            obj["timeStamp"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
        await ws.send_bytes(json.dumps(obj).encode())
    tasks = set()
    try:
        async with session.ws_connect(f"wss://{HOST}:7442/camera/1.0/ws",params={} if adopted else {"token":token},
                    headers=headers,protocols=('secure_transfer',),ssl=tls,heartbeat=25,max_msg_size=2000000) as ws:
            print("Control connected")
            print("Sending camera hello")
            await reply("ubnt_avclient_hello",hello("" if adopted else token,features))
            if speaker:
                try:
                    await talk.configure({})
                except OSError:
                    print("Talkback UDP port unavailable")
            for coro in (events(camera,settings,reply,BOOT,pictures),worker(writes),worker(snapshots)):
                task = asyncio.create_task(coro)
                tasks.add(task)
                task.add_done_callback(done)
            while True:
                frame = await ws.receive()
                if frame.type not in (aiohttp.WSMsgType.TEXT,aiohttp.WSMsgType.BINARY):
                    print("WSS end",frame.type, frame.data if isinstance(frame.data,int) else type(frame.data).__name__,type(ws.exception()).__name__)
                    break
                msg = json.loads(frame.data)
                fn = msg["functionName"]
                body = msg.get("payload") or {}
                if fn == "ubnt_avclient_hello":
                    continue
                if fn == "ubnt_avclient_paramAgreement":
                    if not adopted:
                        save(STATE/"adopted","paired")
                    data = dict(authToken=token,features=features)
                elif fn == "ubnt_avclient_time":
                    fn = "ubnt_avclient_paramAgreement"
                    data = dict(monotonicMs=int((time.monotonic()-BOOT)*1000),
                                wallMs=int(time.time()*1000),features={})
                elif fn == "ChangeVideoSettings":
                    data = await streams.configure(body.get("video") or {})
                elif fn == "ChangeTalkbackSettings":
                    data = {}
                    if speaker:
                        try:
                            await talk.configure(body)
                            data = body
                        except (OSError,ValueError,TypeError):
                            print("Talkback settings unavailable")
                elif fn == "ChangeDeviceSettings":
                    data = dict(name=NAME,timezone="UTC")
                elif fn == "NetworkStatus":
                    data = dict(connectionState=2,connectionStateDescription="CONNECTED",
                                defaultInterface="eth0",ip=IP)
                elif fn in ("ChangeSmartDetectSettings","ChangeSmartMotionSettings"):
                    data = await settings.handle(fn,body)
                elif fn in ("GetRequest","ChangeSoundLedSettings","ChangeIspSettings","ChangeAnalyticsSettings"):
                    queue = snapshots if fn == "GetRequest" else writes
                    try:
                        queue.put_nowait((fn,body,msg["messageId"],time.monotonic()))
                        continue
                    except asyncio.QueueFull:
                        print("Camera queue full", fn)
                        data = {"error": "busy"}
                elif msg.get("responseExpected"):
                    data = {}
                else:
                    continue
                await reply(fn,data,msg["messageId"])
    finally:
        if pictures.cached:
            tasks.add(pictures.cached)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await asyncio.gather(talk.close(),streams.close())


async def main():
    global MAC
    lock, MAC = claim_state()
    print("Doorbell bridge starting")
    server = identity()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT,signal.SIGTERM):
        loop.add_signal_handler(sig,asyncio.current_task().cancel)
    while True:
        try:
            tls = await controller()
            break
        except (OSError,asyncio.TimeoutError) as exc:
            print("Controller unavailable",type(exc).__name__)
            await asyncio.sleep(10)
    try:
        token = await pair(server)
    except asyncio.TimeoutError:
        print("Adoption window expired. Restart to try again.")
        return
    while True:
        try:
            async with Camera(SOURCE,USER,PASSWORD,STATE,os.getenv("CAMERA_SHA256",""),
                              int(os.getenv("CAMERA_PORT","443"))) as camera:
                await serve(tls,token,camera)
        except PermissionError:
            print("Camera refused login. Check the user and password file before restarting.")
            return
        except CameraError:
            print("Camera unavailable. Check HTTPS, certificate pin and account. Retrying in 60s.")
            await asyncio.sleep(60)


async def serve(tls,token,camera):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None,sock_connect=8)) as session:
        delay = 1
        verified = False
        while True:
            started = time.monotonic()
            try:
                talk = Talkback(IP,HOST,SOURCE,USER,PASSWORD,int(os.getenv("RTSP_PORT","554")))
                profile = verified or (TALKBACK and await talk.probe())
                verified = profile is True
                await control(session,tls,token,camera,talk,profile is not False)
            except Exception as exc:
                print("Control error",type(exc).__name__)
            delay = 1 if time.monotonic()-started > 30 else min(30,delay*2)
            await asyncio.sleep(delay)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (asyncio.CancelledError,KeyboardInterrupt):
        pass
    except Exception as exc:
        print("Startup failed",type(exc).__name__)
        raise SystemExit(1)
