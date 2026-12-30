"""Small authenticated client for the Reolink CGI API.

The device certificate is pinned before any credentials are sent.  When no
fingerprint is supplied, the first observed certificate is stored under the
configured state directory and used as a TOFU pin on later connections.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import ssl
import uuid
from pathlib import Path
from typing import Any

import aiohttp


_API_PATH = "/cgi-bin/api.cgi"
_SETTINGS = frozenset({"PowerLed", "IrLights", "Image", "Isp", "MdAlarm", "AiAlarm", "Mask"})
_RETRIES = 2


class CameraError(RuntimeError):
    """The camera request failed or returned an invalid response."""


class Camera:
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        state: Path,
        fingerprint: str = "",
        port: int = 443,
    ) -> None:
        self.host = host
        self.user = user
        self.password = password
        self.state = Path(state)
        self.port = int(port)
        self._provided_fingerprint = self._normalize_fingerprint(fingerprint) if fingerprint else ""
        self._fingerprint = ""
        self._connector: aiohttp.TCPConnector | None = None
        self._session: aiohttp.ClientSession | None = None
        self._token: str | None = None
        self._lease_deadline = 0.0
        self._login_lock = asyncio.Lock()
        self._json_lock = asyncio.Lock()
        self._snap_slot = asyncio.Semaphore(1)
        self._auth_generation = 0
        self._login_failures = 0
        self._login_retry_at = 0.0
        self._closed = False

    @staticmethod
    def _normalize_fingerprint(value: str) -> str:
        normalized = value.replace(":", "").strip().lower()
        if len(normalized) != 64 or any(c not in "0123456789abcdef" for c in normalized):
            raise ValueError("fingerprint must be a SHA-256 hex digest")
        return normalized

    async def __aenter__(self) -> "Camera":
        try:
            await self._login()
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            await self._logout()
        finally:
            await self.close()

    async def close(self) -> None:
        self._closed = True
        self._token = None
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        self._connector = None

    async def _ensure_session(self) -> None:
        if self._closed:
            raise CameraError("camera client is closed")
        if self._session and not self._session.closed:
            return
        self._fingerprint = await self._pin_certificate()
        digest = bytes.fromhex(self._fingerprint)
        self._connector = aiohttp.TCPConnector(ssl=aiohttp.Fingerprint(digest), limit=16)
        timeout = aiohttp.ClientTimeout(total=12, connect=5, sock_connect=5, sock_read=10)
        self._session = aiohttp.ClientSession(connector=self._connector, timeout=timeout, trust_env=False)

    async def _pin_certificate(self) -> str:
        """Complete a credential-free TLS handshake, then enforce the pin."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, ssl=context, server_hostname=self.host), timeout=5
            )
            ssl_object = writer.get_extra_info("ssl_object")
            cert = ssl_object.getpeercert(binary_form=True) if ssl_object else None
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, ssl.SSLError):
                pass
        except (OSError, asyncio.TimeoutError, ssl.SSLError) as exc:
            raise CameraError("camera TLS handshake failed") from exc
        if not cert:
            raise CameraError("camera did not present a TLS certificate")
        seen = hashlib.sha256(cert).hexdigest()
        if self._provided_fingerprint:
            if seen != self._provided_fingerprint:
                raise CameraError("camera certificate fingerprint mismatch")
            return seen

        pin_path = self.state / "camera.sha256"
        try:
            saved = self._normalize_fingerprint(pin_path.read_text(encoding="ascii"))
        except FileNotFoundError:
            self.state.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(pin_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                saved = self._normalize_fingerprint(pin_path.read_text(encoding="ascii"))
            else:
                with os.fdopen(fd, "w", encoding="ascii") as stream:
                    stream.write(seen + "\n")
                saved = seen
        except (OSError, UnicodeError, ValueError) as exc:
            raise CameraError("camera certificate pin is invalid or unreadable") from exc
        if saved != seen:
            raise CameraError("camera certificate fingerprint mismatch")
        return seen

    @property
    def _url(self) -> str:
        return f"https://{self.host}:{self.port}{_API_PATH}"

    async def _post(self, cmd: str, param: dict[str, Any], token: str | None) -> Any:
        async with self._json_lock:
            return await self._send_json(cmd, param, token)

    async def _send_json(self, cmd, param, token):
        await self._ensure_session()
        assert self._session is not None
        query: dict[str, str] = {"cmd": cmd}
        if token:
            query["token"] = token
        payload = [{"cmd": cmd, "action": 0, "param": param}]
        try:
            async with self._session.post(self._url, params=query, json=payload, allow_redirects=False) as response:
                if response.status in (401,403) and cmd != "Login":
                    return {"code": 1, "error": {"rspCode": response.status}}
                if response.status != 200:
                    raise CameraError(f"camera returned HTTP {response.status}")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 1024 * 1024:
                        raise CameraError("camera JSON exceeded size limit")
        except asyncio.CancelledError:
            # Only a dispatched Login may have consumed a camera session.
            if cmd == "Login":
                self._login_retry_at = asyncio.get_running_loop().time() + 15
            raise
        except CameraError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError):
            # aiohttp exceptions can include the full URL, including its token.
            raise CameraError("camera request failed") from None
        if cmd == "Logout":
            return {}
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CameraError("camera returned invalid JSON") from exc
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise CameraError("camera returned an invalid command response")
        result = data[0]
        if result.get("cmd") != cmd:
            raise CameraError("camera response command did not match request")
        return result

    async def _logout(self):
        if self._token:
            try:
                await asyncio.wait_for(self._post("Logout", {}, self._token), 1.5)
            except (CameraError, asyncio.TimeoutError):
                pass
            self._token = None

    async def _login(self, expired_generation=None) -> None:
        async with self._login_lock:
            now = asyncio.get_running_loop().time()
            if expired_generation == self._auth_generation:
                self._token = None
            if self._token and now < self._lease_deadline:
                return
            if now < self._login_retry_at:
                raise CameraError("camera login is temporarily backed off")
            await self._ensure_session()
            await self._logout()
            try:
                result = await self._post("Login", {"User": {"Version": "0", "userName": self.user, "password": self.password}}, None)
                if result.get("code") != 0:
                    error = result.get("error") or {}
                    detail = str(error.get("detail", "")).lower() if isinstance(error, dict) else ""
                    rsp = error.get("rspCode") if isinstance(error, dict) else None
                    if rsp in (-5, -8, -12, -13) and "locked" not in detail:
                        raise CameraError("camera login temporarily unavailable")
                    refused = any(s in detail for s in ("invalid user", "user unexist", "password wrong",
                                  "login failed", "login deny", "locked", "wrong password", "invalid password"))
                    if refused or (rsp == -7 and any(s in detail for s in ("password", "credential", "login denied"))):
                        self._login_retry_at = float("inf")
                        raise PermissionError("Camera refused login")
                    raise CameraError("camera login temporarily unavailable")
                value = result.get("value")
                token_data = value.get("Token") if isinstance(value, dict) else None
                token = token_data.get("name") if isinstance(token_data, dict) else None
                if not isinstance(token, str) or not token:
                    raise CameraError("camera login response did not contain a session token")
            except CameraError:
                # Do not replay ambiguous login attempts; throttle later caller attempts.
                self._login_failures += 1
                self._login_retry_at = asyncio.get_running_loop().time() + min(120.0, 15 * 2.0 ** min(self._login_failures - 1, 3))
                raise
            self._token = token
            lease = token_data.get("leaseTime", 3600)
            try:
                lease_seconds = max(1, min(int(lease), 86400))
            except (TypeError, ValueError):
                lease_seconds = 3600
            # Keep short leases usable instead of renewing on every poll.
            self._lease_deadline = asyncio.get_running_loop().time() + lease_seconds - min(120, lease_seconds / 2)
            self._auth_generation += 1
            self._login_failures = 0
            self._login_retry_at = 0.0

    async def _request(
        self,
        cmd: str,
        param: dict[str, Any],
        *,
        auth_retry: bool = True,
        retries: int = _RETRIES,
    ) -> dict[str, Any]:
        for attempt in range(retries + 1):
            await self._login()
            token = self._token
            generation = self._auth_generation
            try:
                result = await self._post(cmd, param, token)
            except CameraError:
                if attempt >= retries:
                    raise
                await asyncio.sleep(0.15 * (2**attempt))
                continue
            if result.get("code") != 0:
                error = result.get("error")
                rsp = error.get("rspCode") if isinstance(error, dict) else None
                if auth_retry and rsp in (-6, -7, 401):
                    await self._login(generation)
                    return await self._request(cmd, param, auth_retry=False, retries=0)
                if rsp in (-1, -9, -27, 403):
                    raise PermissionError("camera denied command")
                raise CameraError("camera rejected command")
            return result
        raise CameraError("camera request failed")

    async def events(self) -> dict[str, Any]:
        result = await self._request("GetEvents", {"channel": 0})
        value = result.get("value")
        if not isinstance(value, dict) or type(value.get("channel")) is not int or value.get("channel") != 0:
            raise CameraError("camera returned invalid event state")
        return value

    async def snapshot(self) -> bytes:
        async with self._snap_slot:
            return await self._snapshot()

    async def _snapshot(self) -> bytes:
        timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_connect=5, sock_read=15)
        refreshed = False
        failures = 0
        while True:
            await self._login()
            generation = self._auth_generation
            params = {"cmd": "Snap", "channel": "0", "rs": uuid.uuid4().hex, "token": self._token}
            try:
                async with self._session.get(self._url, params=params, timeout=timeout, allow_redirects=False) as response:
                    if response.status not in (200, 401):
                        raise CameraError(f"camera snapshot returned HTTP {response.status}")
                    chunks = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        chunks.extend(chunk)
                        if len(chunks) > 16 * 1024 * 1024:
                            raise CameraError("camera snapshot exceeded size limit")
                    data = bytes(chunks)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                # Avoid exposing the token that aiohttp includes in request URLs.
                if failures >= _RETRIES:
                    raise CameraError("camera snapshot request failed") from None
                await asyncio.sleep(0.15 * (2**failures))
                failures += 1
                continue
            if response.status == 200 and data.startswith(b"\xff\xd8"):
                end = data.rfind(b"\xff\xd9")
                if end >= 2:
                    return data[:end+2]
            expired = response.status == 401
            if not expired:
                try:
                    expired = json.loads(data)[0]["error"]["rspCode"] in (-6,-7)
                except (ValueError, KeyError, IndexError, TypeError):
                    pass
            if not expired or refreshed:
                raise CameraError("camera returned invalid JPEG data")
            refreshed = True
            await self._login(generation)

    async def get(self, cmd: str, key: str) -> dict[str, Any]:
        if not cmd.startswith("Get") or cmd[3:] not in _SETTINGS:
            raise ValueError("unsupported camera settings command")
        if key != cmd[3:]:
            raise ValueError("settings key must match command")
        result = await self._request(cmd, {"channel": 0})
        value = result.get("value")
        setting = value.get(key) if isinstance(value, dict) else None
        if not isinstance(setting, dict):
            raise CameraError("camera returned invalid settings data")
        if key == "IrLights":
            setting.setdefault("channel", 0)
        if type(setting.get("channel")) is not int or setting.get("channel") != 0:
            raise CameraError("camera returned settings for an unexpected channel")
        return setting

    async def set(self, cmd: str, key: str, data: dict[str, Any]) -> None:
        if not cmd.startswith("Set") or cmd[3:] not in _SETTINGS:
            raise ValueError("unsupported camera settings command")
        if key != cmd[3:]:
            raise ValueError("settings key must match command")
        if not isinstance(data, dict):
            raise TypeError("settings data must be a dict")
        if key == "IrLights":
            data = {"channel": 0, **data}
        if type(data.get("channel")) is not int or data.get("channel") != 0:
            raise ValueError("only camera channel 0 is supported")
        result = await self._request(cmd, {key: dict(data)}, retries=0)
        value = result.get("value")
        if not isinstance(value, dict) or value.get("rspCode") != 200:
            raise CameraError("camera returned invalid settings acknowledgement")

