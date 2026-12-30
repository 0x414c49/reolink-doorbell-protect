"""Loopback-only Protect talkback to an ONVIF RTSP backchannel."""
import asyncio
import hashlib
import re
import socket
import struct
import subprocess

from talkback import Talkback

BRIDGE, CONTROLLER, CAMERA = "127.0.7.2", "127.0.7.1", "127.0.7.3"
from lab import PASSWORD
USER = "shim"
SDP = ("v=0\r\no=- 1 1 IN IP4 127.0.7.3\r\ns=Camera\r\nt=0 0\r\na=control:*\r\n"
       "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=recvonly\r\na=control:track1\r\n"
       "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendonly\r\na=control:/track2\r\n")


def authenticated(header, method, uri, nonce):
    if not header.startswith("Digest "):
        return False
    fields = dict(re.findall(r'(\w+)="?([^", ]+)', header))
    if fields.get("username") != USER or fields.get("uri") != uri:
        return False

    def digest(value):
        return hashlib.md5(value.encode()).hexdigest()

    first = digest(f"{USER}:lab:{PASSWORD}")
    last = digest(f"{method}:{uri}")
    if fields.get("qop") == "auth":
        nonce += f":{fields['nc']}:{fields['cnonce']}:auth"
    return fields.get("response") == digest(f"{first}:{nonce}:{last}")


async def session(reader, writer, initial=None, sustained=False):
    audio = bytearray()
    previous = None
    played = False
    nonce = "abc123"
    while True:
        first = initial[:1] if initial else await reader.readexactly(1)
        if first == b"$":
            channel, size = struct.unpack(">BH", await reader.readexactly(3))
            packet = await reader.readexactly(size)
            assert played and channel == 2 and len(packet) > 12
            version, payload, seq, timestamp, _ = struct.unpack(">BBHII", packet[:12])
            assert version == 128 and payload & 127 == 0
            if previous:
                assert seq == (previous[0] + 1) & 0xffff
                assert timestamp == (previous[1] + previous[2]) & 0xffffffff
            previous = seq, timestamp, len(packet) - 12
            audio.extend(packet[12:])
            if sustained and len(audio) == 15*8000:
                # After 15 seconds of inbound silence, interleave a receiver report.
                writer.write(bytes.fromhex("2403000880c9000100000001"))
                await writer.drain()
            continue

        lines = (initial or first + await reader.readuntil(b"\r\n\r\n")).decode().strip().split("\r\n")
        initial = None
        method, uri, _ = lines[0].split()
        headers = dict(line.split(": ", 1) for line in lines[1:])
        headers = {k.lower(): v for k, v in headers.items()}
        assert "/Preview_01_sub" in uri
        status, extra, body = "200 OK", "", ""
        if method == "SETUP" and nonce == "abc123":
            nonce = "rotated"
        if not authenticated(headers.get("authorization", ""), method, uri, nonce):
            status = "401 Unauthorized"
            stale = ", stale=TRUE" if method == "SETUP" else ""
            extra = f'WWW-Authenticate: Digest realm="lab", nonce="{nonce}"{stale}\r\n'
        elif method == "DESCRIBE":
            assert "www.onvif.org/ver20/backchannel" in headers["require"]
            extra = f"Content-Type: application/sdp\r\nContent-Base: {uri.rstrip('/')}/\r\n"
            body = SDP
        elif method == "SETUP":
            assert uri.endswith("/Preview_01_sub/track2")
            extra = "Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\nSession: 1234\r\n"
        elif method == "PLAY":
            played = True
            extra = "Session: 1234\r\n"
        else:
            assert method in ("OPTIONS", "GET_PARAMETER", "TEARDOWN")
        writer.write((f"RTSP/1.0 {status}\r\nCSeq: {headers['cseq']}\r\n{extra}"
                      f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
        await writer.drain()
        if method == "TEARDOWN" and status == "200 OK":
            if sustained:
                assert len(audio) >= 30*8000
            assert previous and len(audio) % 1024 == 0
            assert audio.endswith(b"\xff" * 16)
            assert len(set(audio)) > 16
            return


def frames():
    data = subprocess.check_output([
        "/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=600:sample_rate=22050",
        "-t", "0.4", "-c:a", "aac", "-f", "adts", "pipe:1"])
    while data:
        size = int.from_bytes(data[3:6], "big") >> 5 & 8191
        assert 7 <= size <= len(data)
        yield data[:size]
        data = data[size:]


async def run():
    done = asyncio.get_running_loop().create_future()
    connections = []

    async def accept(reader, writer):
        connections.append(writer)
        try:
            await session(reader, writer, sustained=True)
        except Exception as exc:
            done.set_exception(exc)
        else:
            done.set_result(None)
        finally:
            writer.close()

    server = await asyncio.start_server(accept, CAMERA, 0)
    port = server.sockets[0].getsockname()[1]
    tb = Talkback(BRIDGE, CONTROLLER, CAMERA, USER, PASSWORD, port)
    packets = list(frames())
    async with server:
        try:
            await tb.configure({"bindPort": 7004, "typeFmt": "aac"})
            for address in ("127.0.7.4", CONTROLLER):
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    sender.bind((address, 0))
                    for packet in packets * (67 if address == CONTROLLER else 1):
                        sender.sendto(packet, (BRIDGE, 7004))
                        await asyncio.sleep(1024/22050)
                if address != CONTROLLER:
                    assert not connections, "unexpected UDP source opened an RTSP session"
            await asyncio.wait_for(done, 10)
            assert len(connections) == 1
        finally:
            await tb.close()
    print("PASS talkback source filtering, Digest, 30s PCMU, quiet RTSP and RTCP, timestamps and idle teardown")


if __name__ == "__main__":
    asyncio.run(run())
