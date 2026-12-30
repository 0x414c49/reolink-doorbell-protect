"""Adapt the embedded camera fixture to FFmpeg's RTSP OPTIONS handshake."""
import asyncio
import inspect
import textwrap

import lab
import test_talkback


class Camera(lab.Camera):
    talked = False

    async def session(self, reader, writer):
        first = await reader.readuntil(b"\r\n\r\n")
        if b"www.onvif.org/ver20/backchannel" in first:
            try:
                await test_talkback.session(reader, writer, first)
                self.talked = True
            except asyncio.IncompleteReadError:
                # A read-only DESCRIBE probe closes before SETUP.
                pass
            finally:
                writer.close()
        else:
            await lab.session(self, reader, writer, first)


session = textwrap.dedent(inspect.getsource(lab.Camera.session))
session = session.replace('if method == "DESCRIBE":', '''if method == "OPTIONS":
                reply("200 OK", "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER\\r\\n")
            elif method == "DESCRIBE":''')
session = session.replace("session(self, r, w)", "session(self, r, w, initial)")
session = session.replace("head = (await r.readuntil", "head = (initial or await r.readuntil")
session = session.replace("if self.junk:", "initial = None\n            if self.junk:")
exec(session, vars(lab))
