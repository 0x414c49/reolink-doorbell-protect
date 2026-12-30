"""Protect talkback (AAC/ADTS over UDP) -> camera speaker via an ONVIF RTSP backchannel.

RTSP portion adapted from woutersteegers/reolink-unifi-protect, unifi/talkback.py.
See THIRD_PARTY_LICENSE for the MIT notice.

Self-contained: RTSP client in plain asyncio plus ffmpeg (already in the image) for
AAC -> G.711 mu-law 8 kHz. No sidecar.
"""

import asyncio

import hashlib

import os
import time
import re
import struct
from typing import Optional
from urllib.parse import urlparse

REQUIRE = "www.onvif.org/ver20/backchannel"


def parse_sdp_backchannel(sdp: str) -> Optional[dict]:
    """Return {control, payload_type, codec} for the first sendonly audio section."""
    sections = re.split(r"(?m)^m=", sdp)[1:]
    for sec in sections:
        lines = sec.replace("\r", "").split("\n")
        if not lines[0].startswith("audio"):
            continue
        if not any(ln.strip() == "a=sendonly" for ln in lines):
            continue
        fmt = lines[0].split()[3] if len(lines[0].split()) > 3 else "0"
        control = next(
            (
                ln[len("a=control:") :].strip()
                for ln in lines
                if ln.startswith("a=control:")
            ),
            None,
        )
        codec = next(
            (ln.split(None, 1)[1] for ln in lines if ln.startswith(f"a=rtpmap:{fmt} ")),
            "",
        )
        return {"control": control, "payload_type": int(fmt), "codec": codec}
    return None


def build_rtp(seq: int, ts: int, ssrc: int, payload: bytes, pt: int = 0) -> bytes:
    return (
        struct.pack(">BBHII", 0x80, pt & 0x7F, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc)
        + payload
    )


class RtspBackchannel:
    def __init__(
        self, url: str, user: str, password: str
    ) -> None:
        self.url = url
        self.user = user
        self.password = password
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._cseq = 0
        self._session: Optional[str] = None
        self._auth: Optional[dict] = None
        self._nc = 0
        self._chan = 0
        self._seq = 0
        self._ts = 0
        self._ssrc = int.from_bytes(os.urandom(4), "big")
        self._pt = 0
        self._content_base = url
        self._rx_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.ready = False

    def _auth_header(self, method: str, uri: str) -> Optional[str]:
        if not self._auth:
            return None
        a = self._auth
        ha1 = hashlib.md5(
            f"{self.user}:{a['realm']}:{self.password}".encode()
        ).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
        if "auth" in a.get("qop", ""):
            self._nc += 1
            nc = f"{self._nc:08x}"
            cnonce = os.urandom(8).hex()
            resp = hashlib.md5(
                f"{ha1}:{a['nonce']}:{nc}:{cnonce}:auth:{ha2}".encode()
            ).hexdigest()
            return (
                f'Digest username="{self.user}", realm="{a["realm"]}", nonce="{a["nonce"]}", '
                f'uri="{uri}", response="{resp}", qop=auth, nc={nc}, cnonce="{cnonce}"'
            )
        resp = hashlib.md5(f"{ha1}:{a['nonce']}:{ha2}".encode()).hexdigest()
        return (
            f'Digest username="{self.user}", realm="{a["realm"]}", nonce="{a["nonce"]}", '
            f'uri="{uri}", response="{resp}"'
        )

    @staticmethod
    def _parse_challenge(value: str) -> dict:
        if not value.lower().startswith("digest "):
            raise PermissionError("Digest authentication required")
        fields = dict(re.findall(r'(\w+)="?([^",]+)"?', value))
        return {
            "scheme": "digest",
            "realm": fields.get("realm", ""),
            "nonce": fields.get("nonce", ""),
            "qop": fields.get("qop", ""),
        }

    async def _read_response(self, *, background=False) -> tuple[int, dict, bytes]:
        assert self._reader
        while True:
            # A speaker can receive RTP for the entire call without sending RTCP.
            first = await self._reader.readexactly(1) if background else await asyncio.wait_for(self._reader.readexactly(1), 10)
            if first == b"$":
                hdr = await asyncio.wait_for(self._reader.readexactly(3), 10)
                await asyncio.wait_for(self._reader.readexactly(struct.unpack(">H", hdr[1:3])[0]), 10)
                continue
            head = first + await asyncio.wait_for(
                self._reader.readuntil(b"\r\n\r\n"), 10
            )
            break
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1])
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                key = k.strip().lower()
                if key != "www-authenticate" or v.strip().lower().startswith("digest "):
                    headers[key] = v.strip()
        body = b""
        if "content-length" in headers:
            length = int(headers["content-length"])
            if not 0 <= length <= 65536:
                raise ValueError("Invalid SDP length")
            body = await asyncio.wait_for(self._reader.readexactly(length), 10)
        return status, headers, body

    async def _request(
        self, method: str, url: str, extra: Optional[dict] = None
    ) -> tuple[int, dict, bytes]:
        assert self._writer
        for attempt in (1, 2):
            self._cseq += 1
            lines = [
                f"{method} {url} RTSP/1.0",
                f"CSeq: {self._cseq}",
                "User-Agent: unifi-cam-proxy",
            ]
            if self._session:
                lines.append(f"Session: {self._session}")
            for k, v in (extra or {}).items():
                lines.append(f"{k}: {v}")
            auth = self._auth_header(method, url)
            if auth:
                lines.append(f"Authorization: {auth}")
            self._writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await self._writer.drain()
            status, headers, body = await self._read_response()
            if status == 401 and attempt == 1 and "www-authenticate" in headers:
                self._auth = self._parse_challenge(headers["www-authenticate"])
                self._nc = 0
                continue
            if status in (401,403):
                raise PermissionError("Camera denied backchannel")
            return status, headers, body
        return status, headers, body

    async def describe(self) -> str | None:
        """Return the track URL, an empty string for incompatible SDP, or None for a transient miss."""
        u = urlparse(self.url)
        port = u.port or 554
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(u.hostname, port), 8
        )
        self.url = f"rtsp://{u.hostname}:{port}{u.path}"
        status, headers, body = await self._request(
            "DESCRIBE", self.url, {"Require": REQUIRE, "Accept": "application/sdp"}
        )
        if status in (404, 551):
            return None
        if status != 200:
            raise RuntimeError(f"DESCRIBE failed: {status}")
        self._content_base = headers.get("content-base", self.url).rstrip("/")
        track = parse_sdp_backchannel(body.decode("latin-1"))
        if not track:
            return ""
        if track["payload_type"] != 0 or track["codec"].upper() not in ("", "PCMU/8000", "PCMU/8000/1"):
            return ""
        self._pt = track["payload_type"]
        ctl = track["control"] or ""
        track_url = ctl if ctl.startswith("rtsp://") else f"{self._content_base}/{ctl.lstrip('/')}"
        if not ctl or any(c in self._content_base + track_url for c in "\r\n"):
            return ""
        return track_url

    async def open(self) -> None:
        track_url = await self.describe()
        if not track_url:
            raise ValueError("No compatible PCMU speaker")
        status, headers, _ = await self._request(
            "SETUP",
            track_url,
            {"Require": REQUIRE, "Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"},
        )
        if status != 200:
            raise RuntimeError(f"SETUP failed: {status}")
        self._session = headers.get("session", "").split(";")[0] or None
        m = re.search(r"interleaved=(\d+)-(\d+)", headers.get("transport", ""))
        self._chan = int(m.group(1)) if m else 0
        status, _, _ = await self._request(
            "PLAY", self._content_base, {"Require": REQUIRE, "Range": "npt=0.000-"}
        )
        if status != 200:
            raise RuntimeError(f"PLAY failed: {status}")
        self.ready = True
        self._rx_task = asyncio.create_task(self._drain_rx())


    async def _drain_rx(self) -> None:
        try:
            while True:
                await self._read_response(background=True)
        except Exception:
            self.ready = False

    async def send_mulaw(self, payload: bytes) -> None:
        if not self.ready or not self._writer:
            raise ConnectionError("Backchannel closed")
        pkt = build_rtp(self._seq, self._ts, self._ssrc, payload, self._pt)
        self._seq += 1
        self._ts += len(payload)  # 8 kHz, 1 byte per sample
        async with self._lock:
            self._writer.write(
                b"$" + bytes([self._chan]) + struct.pack(">H", len(pkt)) + pkt
            )
            await self._writer.drain()

    async def close(self) -> None:
        self.ready = False
        if self._rx_task:
            self._rx_task.cancel()
            await asyncio.gather(self._rx_task, return_exceptions=True)
        if self._writer:
            try:
                if self._session:
                    await asyncio.wait_for(self._request("TEARDOWN", self._content_base, {"Require": REQUIRE}), 1)
            except Exception:
                pass
            self._writer.close()
            try:
                await asyncio.wait_for(self._writer.wait_closed(), 2)
            except (OSError, asyncio.TimeoutError):
                pass



class Talkback(asyncio.DatagramProtocol):
    """Accept audio from the paired controller only while its WSS session is up."""

    def __init__(self, ip, controller, camera, user, password, port):
        self.ip, self.controller = ip, controller
        self.rtsp = (f"rtsp://{camera}:{port}/Preview_01_sub", user, password)
        self.transport = self.task = self.port = None
        self.queue = asyncio.Queue(64)
        self.retry_at = 0

    async def probe(self):
        """DESCRIBE only. A timeout does not establish incompatibility."""
        channel = RtspBackchannel(*self.rtsp)
        try:
            track = await asyncio.wait_for(channel.describe(), 5)
            if track is None:
                return None
            supported = bool(track)
            print("Speaker profile", "PCMU" if supported else "incompatible")
            return supported
        except PermissionError:
            print("Speaker access denied")
            return False
        except (OSError, EOFError, ValueError, RuntimeError, IndexError):
            print("Speaker profile unavailable, retry on Talk")
            return None
        finally:
            await channel.close()

    async def configure(self, body):
        port = int(body.get("bindPort") or 7004)
        if body.get("enabled") in (False, 0):
            await self.close()
            return
        if not 1024 <= port <= 65535 or str(body.get("typeFmt") or "aac").lower() not in ("aac","adts"):
            await self.close()
            print("Unsupported Protect talkback format or port")
            return
        if self.port != port:
            await self.close()
            self.transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: self, local_addr=(self.ip, port))
            self.port = port
            print("Talkback listening")

    def datagram_received(self, data, peer):
        if peer[0] != self.controller or time.monotonic() < self.retry_at:
            return
        if not 7 <= len(data) <= 8192:
            return
        # Validate the whole datagram before forwarding any bytes to FFmpeg.
        pos = 0
        while pos < len(data):
            if pos + 7 > len(data) or data[pos] != 255 or data[pos+1] & 0xf6 != 0xf0:
                return
            size = int.from_bytes(data[pos+3:pos+6], "big") >> 5 & 8191
            if size <= (7 if data[pos+1] & 1 else 9) or pos + size > len(data):
                return
            pos += size
        if not self.queue.full():
            self.queue.put_nowait(data)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.transport:
            self.transport.close()
            self.port = self.transport = None
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        while not self.queue.empty():
            self.queue.get_nowait()

    async def run(self):
        channel = RtspBackchannel(*self.rtsp)
        finished = False
        proc = output = None
        try:
            await asyncio.wait_for(channel.open(), 6)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "quiet", "-fflags", "nobuffer",
                "-flags", "low_delay", "-probesize", "32",
                "-analyzeduration", "0", "-f", "aac", "-i", "pipe:0",
                "-ar", "8000", "-ac", "1", "-f", "mulaw", "-flush_packets", "1", "pipe:1",
                stdin=-1, stdout=-1)
            output = asyncio.create_task(self.pump(channel, proc.stdout))
            print("Talkback active")
            while not output.done():
                try:
                    data = await asyncio.wait_for(self.queue.get(), 3)
                except asyncio.TimeoutError:
                    break
                proc.stdin.write(data)
                await asyncio.wait_for(proc.stdin.drain(), 2)
            proc.stdin.close()
            await asyncio.wait_for(output, 4)
            if await asyncio.wait_for(proc.wait(), 1):
                raise ValueError("Invalid input audio")
            finished = True
            print("Talkback finished")
        except Exception as exc:
            self.retry_at = time.monotonic() + (30 if isinstance(exc, PermissionError) else 4)
            print("Talkback unavailable", type(exc).__name__)
        finally:
            if output:
                output.cancel()
                await asyncio.gather(output, return_exceptions=True)
            if proc and proc.returncode is None:
                proc.kill()
                await proc.communicate()
            await channel.close()
            # A second press may arrive while the previous session drains.
            if finished and self.transport and not self.queue.empty():
                self.task = asyncio.create_task(self.run())
            else:
                while not self.queue.empty():
                    self.queue.get_nowait()

    @staticmethod
    async def pump(channel, reader):
        sent = 0
        deadline = 0
        while True:
            try:
                payload = await reader.readexactly(160)
            except asyncio.IncompleteReadError as end:
                # The camera consumes 1024-byte blocks. Flush the last word.
                tail = end.partial + b"\xff" * (-(sent + len(end.partial)) % 1024)
                for pos in range(0, len(tail), 160):
                    await channel.send_mulaw(tail[pos:pos+160])
                return
            now = time.monotonic()
            await asyncio.sleep(max(0, deadline - now))
            await asyncio.wait_for(channel.send_mulaw(payload), 2)
            sent += len(payload)
            deadline = max(deadline, now) + .020
