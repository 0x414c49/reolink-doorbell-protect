"""Remux one RTSP session per camera profile into Protect extended FLV."""
import asyncio
import struct
import time
from urllib.parse import quote, urlsplit

PROFILES = {"main": (2560, 1920, 20, 4096000), "sub": (640, 480, 10, 512000)}
HEADER = b"FLV\x01\x07\0\0\0\x09\0\0\0\0"


def amf(value):
    if isinstance(value, dict):
        obj = bytearray(b"\x03")
        for key, item in value.items():
            obj.extend(struct.pack(">H", len(key)) + key.encode() + amf(item))
        return bytes(obj) + b"\0\0\x09"
    if isinstance(value, str):
        data = value.encode()
        return struct.pack(">BH", 2, len(data)) + data
    return struct.pack(">Bd", 0, value)


def tag(kind, ms, payload):
    rate = 90000 if kind == 9 else 11025
    ticks = ms * rate // 1000 & 0xffffffff
    return (bytes([kind]) + len(payload).to_bytes(3, "big")
            + (ms & 0xffffff).to_bytes(3, "big") + bytes([ms >> 24]) + bytes(3)
            + payload + struct.pack(">IIQI", 11 + len(payload), rate, 0, ticks))


def script(name, obj, ms=0):
    return tag(18, ms, amf(name) + amf(obj))


async def feedback(reader):
    while await reader.read(8192):
        pass


def metadata(body, name):
    prefix = amf("onMetaData") + b"\x08"
    if body.startswith(prefix) and body.endswith(b"\0\0\x09"):
        offset = len(prefix)
        count = int.from_bytes(body[offset:offset + 4], "big")
        return tag(18, 0, prefix + struct.pack(">I", count + 1) + body[offset + 4:-3]
                   + b"\0\x0astreamName" + amf(name) + body[-3:])
    return script("onMetaData", {"streamName": name})


async def deliver(writer, queue, name, rate):
    writer.write(HEADER)
    start = None
    sync = 0
    while True:
        packet = await asyncio.wait_for(queue.get(), 15)
        if packet is None:
            return
        if isinstance(packet, bytes):
            writer.write(metadata(packet, name))
            continue
        ms, data = packet
        if start is None:
            start = int(time.time() * 1000)
        if ms >= sync:
            writer.write(script("onClockSync", dict(streamClock=ms, streamClockBase=0,
                                                     wallClock=start + ms), ms))
            stats = dict(cur=rate, min=32000, max=rate * 2)
            writer.write(script("onMpma", dict(cs=stats, m=stats, sp=stats, r=0, t=75000)))
            sync = ms + 5000
        writer.write(data)
        await asyncio.wait_for(writer.drain(), 6)


class Source:
    def __init__(self, url, rate):
        self.url = url
        self.rate = rate
        self.listeners = {}
        self.task = None

    async def push(self, host, port, name):
        while True:
            queue = asyncio.Queue(96)
            writer = None
            tasks = []
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
                self.listeners[queue] = None
                tasks = [asyncio.create_task(feedback(reader)),
                         asyncio.create_task(deliver(writer, queue, name, self.rate))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            except OSError:
                pass
            finally:
                self.listeners.pop(queue, None)
                if writer:
                    writer.close()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(2)

    async def relay(self, source):
        read = source.readexactly
        if (await read(13))[:3] != b"FLV":
            raise ValueError("Invalid FLV")
        config = {}
        info = b""
        silence = 0
        last = {8: -1, 9: -1}
        while True:
            header = await read(11)
            size = int.from_bytes(header[1:4], "big")
            if size > 8388608:
                raise ValueError("Oversized tag")
            body = (await read(size + 4))[:-4]
            kind = header[0]
            if kind == 18:
                info = body
                continue
            if kind not in last or size < 2:
                continue
            if (kind == 9 and body[0] & 15 != 7) or (kind == 8 and body[0] >> 4 != 10):
                raise ValueError("Expected H.264 and AAC")
            if body[1] == 0:
                if body != config.get(kind) and (kind in config or (kind == 8 and last[9] >= 0)):
                    # Existing decoders need a fresh header/keyframe pair. This
                    # also handles real AAC arriving after generated silence.
                    for queue, origin in list(self.listeners.items()):
                        if origin is not None:
                            self.disconnect(queue)
                config[kind] = body
            if body[1] != 1:
                continue
            ms = int.from_bytes(header[7:8] + header[4:7], "big")
            if ms + 1000 < last[kind]:
                # Reopen the input and both tracks together on reset or wrap.
                raise ValueError("FLV timestamp discontinuity")
            ms = max(ms, last[kind] + 1)
            last[kind] = ms
            keyframe = kind == 9 and body[0] == 0x17
            # AAC-LC mono silence, 1024 samples at 16 kHz per packet.
            padding = ()
            if kind == 9 and 8 not in config:
                silence = max(silence, ms - 1024)
                padding = range(silence, ms + 1, 64)
                silence += 64 * len(padding)
            for queue, origin in list(self.listeners.items()):
                if origin is None:
                    if not keyframe or 9 not in config:
                        continue
                    origin = self.listeners[queue] = ms
                    queue.put_nowait(info)
                    queue.put_nowait((0, tag(9, 0, config[9]) +
                                      tag(8, 0, config.get(8, bytes.fromhex("af001408")))))
                if queue.full():
                    self.disconnect(queue)
                else:
                    rel_ms = max(0, ms - origin)
                    data = tag(kind, rel_ms, body)
                    for stamp in padding:
                        if stamp >= origin:
                            data += tag(8, stamp - origin, bytes.fromhex("af0101182007"))
                    queue.put_nowait((rel_ms, data))

    def disconnect(self, queue):
        del self.listeners[queue]
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(None)

    async def run(self):
        # Feed credentials through stdin so they stay out of process listings.
        manifest = f"file '{self.url}'\noption rtsp_transport tcp\noption analyzeduration 500000\noption timeout 8000000\n"
        while True:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-v", "quiet", "-protocol_whitelist", "pipe,tcp,rtp,udp,rtsp",
                    "-f", "concat", "-safe", "0", "-i", "pipe:0", "-map", "0:v:0",
                    "-map", "0:a:0?", "-c", "copy", "-flvflags", "no_duration_filesize",
                    "-copypriorss:a", "1", "-copyinkf:a", "-max_interleave_delta", "250000", "-flush_packets", "1", "-f", "flv", "pipe:1", stdin=-1, stdout=-1)
                proc.stdin.write(manifest.encode())
                proc.stdin.close()
                await self.relay(proc.stdout)
            except (OSError, EOFError, ValueError) as exc:
                print("Camera stream retry", type(exc).__name__)
            finally:
                for queue in list(self.listeners):
                    self.disconnect(queue)
                if proc and proc.returncode is None:
                    proc.kill()
                    await proc.communicate()
            await asyncio.sleep(2)


class Streams:
    def __init__(self, host, camera, user, password, rtsp_port=554):
        self.host = host
        self.jobs = {}
        auth = quote(user, safe="") + ":" + quote(password, safe="")
        self.sources = {
            profile: Source(f"rtsp://{auth}@{camera}:{rtsp_port}/Preview_01_{profile}", values[3])
            for profile, values in PROFILES.items()
        }

    async def close(self):
        tasks = [task for _, task in self.jobs.values()]
        self.jobs.clear()
        for source in self.sources.values():
            if source.task:
                tasks.append(source.task)
                source.task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def configure(self, video):
        result = dict(videoCodec="h264", videoMode="default", hdrMode=0, lowDelay=False, enableHrd=False)
        active = set()
        for index, profile in enumerate(("main", "sub", "sub")):
            key = f"video{index + 1}"
            source = self.sources[profile]
            w, h, fps, rate = PROFILES[profile]
            cfg = (video.get(key) or {}).get("avSerializer")
            if cfg and "destinations" in cfg and cfg != self.jobs.get(key, (None,))[0]:
                if key in self.jobs:
                    _, job = self.jobs.pop(key)
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
                name = (cfg.get("parameters") or {}).get("streamName")
                try:
                    url = urlsplit((cfg.get("destinations") or [""])[0])
                    port = url.port
                except (ValueError, TypeError, AttributeError):
                    port = None
                if (port and port >= 1024 and url.scheme == "tcp" and url.hostname == self.host
                        and isinstance(name, str) and 0 < len(name) < 512):
                    self.jobs[key] = cfg, asyncio.create_task(source.push(self.host, port, name))
            serializer = dict(type="extendedFlv", destinations=["file:///dev/null"], parameters=None)
            if key in self.jobs:
                serializer.update(self.jobs[key][0])
                active.add(profile)
            result[key] = dict(name=key, type="h264", width=w, height=h, enabled=True,
                fps=fps, maxFps=fps, validFpsValues=[fps], M=1, N=fps, sourceId=index,
                streamId=index+1, streamOrdinal=index, avSerializer=serializer, isCbr=False,
                bitRateCbrAvg=rate, bitRateVbrMax=rate*2, bitRateVbrMin=32000,
                validBitrateRangeMax=rate*2, validBitrateRangeMin=32000, horizontalFlip=False,
                verticalFlip=False, description="Reolink " + profile, gopModel=0)
        for profile, source in self.sources.items():
            if profile in active and not source.task:
                source.task = asyncio.create_task(source.run())
            elif profile not in active and source.task:
                source.task.cancel()
                await asyncio.gather(source.task, return_exceptions=True)
                source.task = None
        return dict(video=result, audio=dict(enabled=True, channels=1, sampleRate=16000,
                                             type="aac", volume=100, bitRate=32000))
