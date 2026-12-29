"""Isolated loopback test fixtures: fake Protect controller and fake Reolink doorbell."""
import asyncio, base64, hashlib, json, os, re, signal, socket, ssl, struct, subprocess, tempfile, time
from pathlib import Path
import aiohttp
from aiohttp import web

PASSWORD, TOKEN = "camera-Pa55word", "adoption/Secret+token=1"
SESSION = "cgi-session-secret"
ASC = "1408"

def sh(*cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw).stdout

def make_cert(folder, name, ip):
    key, crt = folder / f"{name}.key", folder / f"{name}.pem"
    sh("openssl", "req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
       "-days", "30", "-keyout", str(key), "-out", str(crt), "-subj", f"/CN={name}", "-addext", f"subjectAltName=IP:{ip}")
    return key, crt

def server_tls(key, crt, client_cert=False):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    return ctx

class Clip:
    """Access units of a real H.264 encode, and matching AAC frames."""
    cache = {}
    def __new__(cls, size="720x960", fps=12, rate="1400k", secs=4):
        k = (size, fps, rate, secs)
        if k not in cls.cache:
            c = cls.cache[k] = object.__new__(cls)
            raw = sh("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}", "-t", str(secs),
                     "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency", "-g", str(fps),
                     "-b:v", rate, "-x264-params", "aud=1:repeat-headers=1:slices=2", "-f", "h264", "pipe:1")
            nals = [n.rstrip(b"\0") if False else n for n in re.split(b"\0\0\0\1|\0\0\1", raw)[1:]]
            c.units, c.fps = [], fps
            for n in nals:
                if n[0] & 31 == 9:
                    c.units.append([])
                c.units[-1].append(n)
            c.sps = next(n for n in nals if n[0] & 31 == 7)
            c.pps = next(n for n in nals if n[0] & 31 == 8)
            adts = sh("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=440:sample_rate=16000", "-t", str(secs), "-ac", "1",
                      "-c:a", "aac", "-b:a", "32k", "-f", "adts", "pipe:1")
            c.aac = []
            while adts:
                n = (adts[3] & 3) << 11 | adts[4] << 3 | adts[5] >> 5
                c.aac.append(adts[7:n])
                adts = adts[n:]
        return cls.cache[k]
    @staticmethod
    def slices(unit):
        return [n for n in unit if n[0] & 31 in (1, 5)]

class Camera:
    def __init__(self, ip, folder, main=None, sub=None, audio=True, snap="720x960"):
        self.ip, self.audio = ip, audio
        self.clips = {"Preview_01_main": main or Clip(), "Preview_01_sub": sub or Clip("360x480", 12, "420k")}
        self.tls = server_tls(*make_cert(folder, "camera", ip))
        self.state = dict(people=0, vehicle=0, dog_cat=0, visitor=0, md=0)
        self.polls = 0
        self.writers, self.plays, self.logins, self.snaps, self.commands = set(), 0, 0, 0, set()
        self.codec, self.stall, self.drop_every, self.valid, self.snap_fail = "H264", False, 0, True, False
        self.snap_delay = self.snapping = 0
        self.patch, self.refuse, self.junk = None, False, b""   # edit a GetEvents value; answer with an error; answer nonsense
        self.jpeg = sh("ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={snap}", "-frames:v", "1", "-f", "mjpeg", "pipe:1")
    async def start(self):
        self.rtsp = await asyncio.start_server(self.session, self.ip, 554)
        app = web.Application()
        app.router.add_route("*", "/cgi-bin/api.cgi", self.cgi)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, self.ip, 443, ssl_context=self.tls).start()
    async def stop(self):
        self.rtsp.close()
        self.drop()
        await self.runner.cleanup()
    def drop(self):
        for w in list(self.writers):
            w.transport.abort()

    async def cgi(self, req):
        cmd = req.query["cmd"]
        self.commands.add(cmd)
        if self.junk:
            return web.Response(body=self.junk)
        fail = lambda code: web.json_response([dict(cmd=cmd, code=1, error=dict(rspCode=code, detail="x"))])
        if cmd == "Login":
            self.logins += 1
            user = (await req.json())[0]["param"]["User"]
            if (user["userName"], user["password"]) != ("shim", PASSWORD):
                return fail(-7)
            self.valid = True
            return web.json_response([dict(cmd=cmd, code=0, value=dict(Token=dict(leaseTime=3600, name=SESSION)))])
        if req.query.get("token") != SESSION or not self.valid:
            return fail(-6)
        if cmd == "Logout":             # only the probe does this
            self.valid = False
            return web.json_response([dict(cmd=cmd, code=0, value=dict(rspCode=200))])
        if cmd == "Snap":
            self.snaps += 1
            self.snapping += 1
            await asyncio.sleep(self.snap_delay)
            self.snapping -= 1
            if self.snap_fail:
                return fail(-9)
            r = web.StreamResponse(headers={"Content-Type": "image/jpeg"})   # chunked, as nginx may do
            await r.prepare(req)
            for i in range(0, len(self.jpeg), 5000):
                await r.write(self.jpeg[i:i + 5000])
            return r
        assert cmd == "GetEvents", cmd
        if self.refuse:
            return fail(-1)
        on = lambda k: dict(alarm_state=self.state[k], support=1)
        self.polls += 1
        value = dict(channel=0, md=on("md"), ai={k: on(k) for k in ("people", "vehicle", "dog_cat")})
        if "visitor" in self.state:
            value["visitor"] = on("visitor")
        if self.patch:
            self.patch(value)
        return web.json_response([dict(cmd=cmd, code=0, value=value)])

    async def session(self, r, w):
        self.writers.add(w)
        task = None
        nonce = os.urandom(8).hex()
        try:
            while True:
                head = (await r.readuntil(b"\r\n\r\n")).decode()
                if self.junk:
                    w.write(self.junk)
                    await w.drain()
                    break
                method, uri, _ = head.split("\r\n")[0].split(" ")
                h = {k.lower(): v for k, v in (l.split(": ", 1) for l in head.split("\r\n")[1:] if l)}
                def reply(status, extra="", body=b""):
                    w.write(f"RTSP/1.0 {status}\r\nCSeq: {h['cseq']}\r\n{extra}".encode() +
                            (f"Content-Length: {len(body)}\r\n".encode() if body else b"") + b"\r\n" + body)
                md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
                want = md5(f"{md5('shim:cam realm:' + PASSWORD)}:{nonce}:{md5(method + ':' + uri)}")
                auth = dict(re.findall(r'(\w+)="([^"]*)"', h.get("authorization", "")))
                if auth.get("response") != want or auth.get("nonce") != nonce or auth.get("uri") != uri:
                    reply("401 Unauthorized", 'WWW-Authenticate: Basic realm="cam realm"\r\n'
                          f'WWW-Authenticate: Digest realm="cam realm", nonce="{nonce}"\r\n')
                    continue
                name = next(k for k in self.clips if k in uri)
                clip = self.clips[name]
                if method == "DESCRIBE":
                    sets = ",".join(base64.b64encode(x).decode() for x in (clip.sps, clip.pps))
                    sdp = ("v=0\r\no=- 1 1 IN IP4 0\r\ns=Session\r\nt=0 0\r\na=control:*\r\nm=video 0 RTP/AVP 96\r\n"
                           f"a=rtpmap:96 {self.codec}/90000\r\na=fmtp:96 packetization-mode=1;sprop-parameter-sets={sets}\r\n"
                           "a=control:track1\r\n")
                    if self.audio:
                        sdp += ("m=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000\r\na=fmtp:97 streamtype=5;mode=AAC-hbr;"
                                f"sizelength=13;indexlength=3;indexdeltalength=3;config={ASC}\r\na=control:track2\r\n")
                    reply("200 OK", f"Content-Base: rtsp://{self.ip}/{name}/\r\nContent-Type: application/sdp\r\n", sdp.encode())
                elif method == "SETUP":
                    reply("200 OK", f"Transport: {h['transport']}\r\nSession: 1A2B3C;timeout=65\r\n")
                elif method == "PLAY":
                    self.plays += 1
                    # First media deliberately shares a segment with the response.
                    reply("200 OK", "Session: 1A2B3C\r\n")
                    task = asyncio.create_task(self.play(w, clip, uri))
                else:
                    assert method in ("GET_PARAMETER", "TEARDOWN")
                    reply("200 OK")
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if task:
                task.cancel()
            self.writers.discard(w)
            w.close()

    async def play(self, w, clip, uri):
        seq = [os.urandom(1)[0] * 200, 7]
        sent = 0
        start, i, a, base = time.monotonic(), 0, 0, 0xffff0000   # RTP time wraps early
        def rtp(ch, pt, ts, body, marker):
            nonlocal sent
            track = ch // 2
            seq[track] = (seq[track] + 1) & 0xffff
            sent += 1
            if self.drop_every and track == 0 and sent % self.drop_every == 0:
                return b""
            p = struct.pack(">BBHII", 0x80, pt | marker << 7, seq[track], ts & 0xffffffff, 1) + body
            return struct.pack(">cBH", b"$", ch, len(p)) + p
        while True:
            await asyncio.sleep(max(0, start + i / clip.fps - time.monotonic()))
            if self.stall:
                i += 1
                continue
            unit = clip.units[i % len(clip.units)]
            ts = base + i * 90000 // clip.fps
            small = [n for n in unit if n[0] & 31 in (6, 7, 8, 9)]
            body = b"\x78" + b"".join(struct.pack(">H", len(n)) + n for n in small)
            out = [rtp(0, 96, ts, body, 0)]
            slices = clip.slices(unit)
            for k, n in enumerate(slices):
                last = k == len(slices) - 1
                if len(n) < 1400:
                    out.append(rtp(0, 96, ts, n, last))
                    continue
                parts = [n[1:][j:j + 1400] for j in range(0, len(n) - 1, 1400)]
                for j, part in enumerate(parts):
                    fu = bytes([n[0] & 0xe0 | 28, (j == 0) << 7 | (j == len(parts) - 1) << 6 | n[0] & 31])
                    out.append(rtp(0, 96, ts, fu + part, last and j == len(parts) - 1))
            if self.audio:
                sound = []
                while a * 1024 / 16000 <= i / clip.fps:
                    au = clip.aac[a % len(clip.aac)]
                    sound.append(rtp(2, 97, a * 1024, struct.pack(">HH", 16, len(au) << 3) + au, 1))
                    a += 1
                out[len(out) // 2:len(out) // 2] = sound   # between the packets of a picture
            w.write(b"".join(out))
            await w.drain()
            i += 1

async def button(cam, presses):
    """Simulate doorbell button hold timing: presses are (start, end) in seconds from now."""
    t0, since, state = time.monotonic(), None, 0
    while (now := time.monotonic() - t0) < presses[-1][1] + 17:
        if any(a <= now < b for a, b in presses):
            since = now if since is None else since
            if now - since > 0.2 and not state:
                since, state = now, 2
        elif since is not None and not state:
            since, state = now, 1
        if state and now > since + 15:
            since, state = None, 0
        cam.state["visitor"] = int(state != 0)
        await asyncio.sleep(0.1)

class Media:
    """One accepted extended-FLV connection, validated as it arrives."""
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.tags, self.flv, self.closed, self.hold = [], bytearray(), False, None
        self.error = None
    async def run(self):
        try:
            head = await self.r.readexactly(13)
            assert head == b"FLV\1\7\0\0\0\x09\0\0\0\0", head
            self.flv += head
            last = {8: -1, 9: -1}
            while True:
                if self.hold:
                    await self.hold.wait()
                h = await self.r.readexactly(11)
                n = int.from_bytes(h[1:4], "big")
                ms = int.from_bytes(h[7:8] + h[4:7], "big")
                body = await self.r.readexactly(n)
                end = await self.r.readexactly(20)
                prev, rate, zero, t = struct.unpack(">IIQI", end)
                assert prev == n + 11 and zero == 0 and rate == (90000 if h[0] == 9 else 11025), (h, end)
                if h[0] != 18:
                    assert t == ms * rate // 1000 & 0xffffffff
                    if not (body[1] == 0):
                        assert ms > last[h[0]], (h[0], ms, last)
                        last[h[0]] = ms
                self.tags.append((h[0], ms, body))
                self.flv += h + body + end[:4]
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except AssertionError as e:
            self.error = e
        finally:
            self.closed = True
            self.w.close()
    def video(self):
        return [t for t in self.tags if t[0] == 9 and t[2][1] == 1]
    def audio(self):
        return [t for t in self.tags if t[0] == 8 and t[2][1] == 1]
    def scripts(self, name):
        return [t for t in self.tags if t[0] == 18 and name.encode() in t[2][:16]]
    def decode(self, *mode):
        assert not self.error, self.error
        flv = bytearray(self.flv)
        # Milliseconds, as sent: in whole frame intervals, ffmpeg's default, frames that arrive in a burst would collide.
        # run() has already checked that the timestamps of the tags themselves increase.
        r = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", "pipe:0", "-fps_mode", "passthrough", "-enc_time_base", "1:1000",
                            *mode, "-f", "null", "-"], input=flv, capture_output=True)
        assert r.returncode == 0 and not r.stderr, r.stderr[-500:]

class Controller:
    def __init__(self, ip, folder, cert=None):
        self.ip = ip
        self.key, self.crt = cert or make_cert(folder, "controller", ip)
        self.hellos, self.queries, self.headers, self.uploads, self.events = [], [], [], [], []
        self.media = {7550: [], 7551: [], 7552: []}
        self.ws, self.conns, self.mid, self.waiting, self.accept = None, 0, 100, {}, True
        self.servers = []
        self.connected = asyncio.Event()
        self.on_media, self.rcvbuf = None, 0
    async def start(self, ports=(7442, 7444), media=True):
        app = web.Application(client_max_size=1 << 24)
        app.router.add_get("/camera/1.0/ws", self.socket)
        app.router.add_post("/upload/{name}", self.upload)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self.runner.setup()
        for p in ports:
            await web.TCPSite(self.runner, self.ip, p, ssl_context=server_tls(self.key, self.crt), reuse_address=True).start()
        for p in self.media if media else ():
            sock = socket.create_server((self.ip, p), reuse_port=False)
            if self.rcvbuf:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
            self.servers.append(await asyncio.start_server(lambda r, w, p=p: self.push(p, r, w), sock=sock, limit=16384))
    async def stop(self):
        for s in self.servers:
            s.close()
        self.servers = []
        for l in self.media.values():
            for m in l:
                m.w.transport.abort()
        if self.ws and not self.ws.closed:
            self.ws._req.transport.abort() if self.ws._req.transport else None
        await self.runner.cleanup()
        self.connected.clear()
    async def push(self, port, r, w):
        m = Media(r, w)
        self.media[port].append(m)
        if self.on_media:
            self.on_media(m)
        await m.run()
    async def upload(self, req):
        form = {}
        reader = await req.multipart()
        while (part := await reader.next()):
            form[part.name] = (part.headers.get("Content-Type"), bytes(await part.read()))
        self.uploads.append((req.match_info["name"], form))
        return web.Response(status=200)
    async def socket(self, req):
        self.conns += 1
        self.queries.append(dict(req.query))
        self.headers.append(dict(req.headers))
        if not self.accept:
            return web.Response(status=401)
        ws = web.WebSocketResponse(protocols=("secure_transfer",))
        await ws.prepare(req)
        self.ws = ws
        async for frame in ws:
            msg = json.loads(frame.data)
            msg["_at"] = time.monotonic()
            if msg["functionName"] == "ubnt_avclient_hello":
                self.hellos.append(msg)
                self.connected.set()
            elif msg["inResponseTo"] in self.waiting:
                self.waiting.pop(msg["inResponseTo"]).set_result(msg)
            else:
                self.events.append(msg)
        self.connected.clear()
        return ws
    async def ask(self, fn, payload=None, timeout=8, **kw):
        self.mid += 1
        fut = self.waiting[self.mid] = asyncio.get_running_loop().create_future()
        await self.ws.send_json(dict(functionName=fn, messageId=self.mid, responseExpected=True, payload=payload or {}, **kw))
        return await asyncio.wait_for(fut, timeout)
    async def arm(self, tracks=(1, 2, 3)):
        video = {f"video{i}": {"avSerializer": {"type": "extendedFlv", "destinations": [f"tcp://{self.ip}:{7549 + i}?retryInterval=1"],
                 "parameters": {"streamName": f"stream{i}"}}} for i in tracks}
        return await self.ask("ChangeVideoSettings", {"video": video})

async def until(test, timeout=15, what=""):
    end = time.monotonic() + timeout
    while not test():
        assert time.monotonic() < end, f"timed out waiting for {what or test}"
        await asyncio.sleep(0.02)

