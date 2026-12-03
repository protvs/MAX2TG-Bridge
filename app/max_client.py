import asyncio
import json
import logging
import os
import random
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp_socks import ProxyConnector

from app.max_protocol import decode_frame, encode_frame, profile_contact

log = logging.getLogger(__name__)

DEBUG_DIR = "debug"
FAVORITES_CHAT_ID = 0
_APP_VERSION = "26.11.9"


def _log_task_exception(task: "asyncio.Task") -> None:
    """Done-callback that logs any exception raised by a fire-and-forget task."""
    if not task.cancelled() and task.exception() is not None:
        log.exception("Unhandled exception in background task", exc_info=task.exception())

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/152.0.0.0 Safari/537.36"
)

_BROWSER_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "sec-ch-ua": '"Chromium";v="152", "Google Chrome";v="152", "Not?A_Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Linux"',
}

_WS_HEADERS = {
    **_BROWSER_HEADERS,
    "Origin": "https://web.max.ru",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

_HTTP_HEADERS = {
    **_BROWSER_HEADERS,
    "Origin": "https://web.max.ru",
    "Referer": "https://web.max.ru/",
    "Accept": "*/*",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "cross-site",
    # Override the browser default to avoid brotli/zstd: aiohttp ships without
    # these codecs by default, and the MAX upload server returns its JSON body
    # brotli-encoded when "br" is advertised.
    "Accept-Encoding": "gzip, deflate",
}

_HTTP_HEADERS_NO_ORIGIN = {k: v for k, v in _HTTP_HEADERS.items() if k != "Origin"}


def _url_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "<unknown host>"
    except ValueError:
        return "<invalid URL>"


class OpCode(IntEnum):
    HEARTBEAT_PING = 1
    HANDSHAKE = 6
    AUTH_SNAPSHOT = 19
    LOGOUT = 20
    STICKER_STORE = 27
    ASSET_GET = 28
    FAVORITE_STICKER = 29
    CONTACT_GET = 32
    CONTACT_PRESENCE = 35
    CHAT_GET = 48
    GET_MESSAGES = 49
    SEND_MESSAGE = 64
    ATTACH_TYPING = 65        # "I'm uploading <type> in this chat"
    EDIT_MESSAGE = 67
    PHOTO_UPLOAD_URL = 80     # get URL for photo upload
    GET_VIDEO_URL = 83
    AUDIO_UPLOAD_URL = 86     # get URL for voice/audio upload (experimental)
    FILE_UPLOAD_URL = 87      # get URL for file upload
    GET_FILE_URL = 88
    DISPATCH = 128
    UPLOAD_READY = 136        # server says an uploaded file/video is processed


@dataclass
class MaxMessage:
    chat_id: Any = None
    sender_id: Any = None
    text: str = ""
    timestamp: Any = None
    message_id: str = ""
    cid: Any = None
    is_self: bool = False
    attaches: list = field(default_factory=list)
    link: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


class _ConnectionSetupError(Exception):
    pass


class MaxClient:
    WS_URL = "wss://api.oneme.ru/websocket"
    AUTH_TIMEOUT_SEC = 15
    HEARTBEAT_SEC = 30
    RECONNECT_SEC = 5
    MESSAGE_DEDUPE_TTL_SEC = 24 * 60 * 60
    MESSAGE_DEDUPE_MAX = 4096
    OUTBOUND_ECHO_TTL_SEC = 60 * 60
    OUTBOUND_ECHO_MAX = 4096

    def __init__(
        self,
        token: str,
        device_id: str,
        chat_ids: str | None = None,
        ignore_chat_ids: str | None = None,
        debug: bool = False,
        proxy_url: str | None = None,
    ):
        self.token = token
        self.device_id = device_id
        self.debug = debug
        self.proxy_url = proxy_url
        self.chat_ids = self._parse_chat_ids(chat_ids, "MAX_CHAT_IDS")
        self.ignore_chat_ids = self._parse_chat_ids(
            ignore_chat_ids, "MAX_IGNORE_CHAT_IDS"
        )
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._authorized = False
        self._seq = 0
        self._my_id = None
        self._on_ready_cb = None
        self._on_message_cb = None
        self._ready_task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._dispatch_counter = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._client_session_id = int(time.time() * 1000)
        self._file_pending: dict[int, asyncio.Future] = {}
        self._delivered_messages: OrderedDict[tuple[Any, str], float] = OrderedDict()
        self._inflight_messages: set[tuple[Any, str]] = set()
        self._outbound_cids: OrderedDict[tuple[Any, str], float] = OrderedDict()
        self._on_disconnect_cb = None
        if self.chat_ids:
            log.info("Listening only to MAX chats: %s", self.chat_ids)
        if self.ignore_chat_ids:
            log.info("Ignoring MAX chats: %s", self.ignore_chat_ids)

    @staticmethod
    def _parse_chat_ids(raw: str | None, env_name: str) -> list[int]:
        if not raw:
            return []
        try:
            return [int(value.strip()) for value in raw.split(",")]
        except ValueError as exc:
            raise SystemExit(
                f"{env_name} must contain comma-separated integer chat IDs"
            ) from exc

    def allows_chat(self, chat_id) -> bool:
        if chat_id is None or chat_id in self.ignore_chat_ids:
            return False
        if chat_id == FAVORITES_CHAT_ID:
            return True
        return not self.chat_ids or chat_id in self.chat_ids

    def _should_dispatch_message(self, msg: MaxMessage | None) -> bool:
        return msg is not None and self.allows_chat(msg.chat_id)

    def _message_dedupe_key(self, msg: MaxMessage) -> tuple[Any, str] | None:
        if not msg.message_id:
            return None
        return (msg.chat_id, msg.message_id)

    def _prune_delivered_messages(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()

        cutoff = now - self.MESSAGE_DEDUPE_TTL_SEC
        while self._delivered_messages:
            _, seen_at = next(iter(self._delivered_messages.items()))
            if seen_at >= cutoff:
                break
            self._delivered_messages.popitem(last=False)

    def _can_start_message(self, msg: MaxMessage, now: float | None = None) -> bool:
        key = self._message_dedupe_key(msg)
        if key is None:
            return True

        self._prune_delivered_messages(now)
        if key in self._delivered_messages or key in self._inflight_messages:
            return False

        self._inflight_messages.add(key)
        return True

    def _finish_message(self, msg: MaxMessage, delivered: bool) -> None:
        key = self._message_dedupe_key(msg)
        if key is None:
            return

        self._inflight_messages.discard(key)
        if not delivered:
            return

        self._delivered_messages[key] = time.monotonic()
        while len(self._delivered_messages) > self.MESSAGE_DEDUPE_MAX:
            self._delivered_messages.popitem(last=False)

    def _prune_outbound_cids(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()

        cutoff = now - self.OUTBOUND_ECHO_TTL_SEC
        while self._outbound_cids:
            _, seen_at = next(iter(self._outbound_cids.items()))
            if seen_at >= cutoff:
                break
            self._outbound_cids.popitem(last=False)

    def _mark_outbound_cid(self, chat_id, cid, now: float | None = None) -> None:
        if cid is None:
            return
        if now is None:
            now = time.monotonic()

        self._prune_outbound_cids(now)
        self._outbound_cids[(chat_id, str(cid))] = now
        while len(self._outbound_cids) > self.OUTBOUND_ECHO_MAX:
            self._outbound_cids.popitem(last=False)

    def _is_bridge_echo(self, msg: MaxMessage, now: float | None = None) -> bool:
        if not msg.is_self or msg.cid is None:
            return False

        self._prune_outbound_cids(now)
        return (msg.chat_id, str(msg.cid)) in self._outbound_cids

    async def _run_message_callback(self, msg: MaxMessage) -> None:
        delivered = False
        try:
            await self._on_message_cb(msg)
            delivered = True
        finally:
            self._finish_message(msg, delivered)

    # ── decorator API ──────────────────────────────────────────────

    def on_ready(self, func):
        self._on_ready_cb = func
        return func

    def on_message(self, func):
        self._on_message_cb = func
        return func

    def on_disconnect(self, func):
        self._on_disconnect_cb = func
        return func

    @property
    def is_connected(self) -> bool:
        return bool(
            self._authorized and self._ws is not None and not self._ws.closed
        )

    # ── transport ──────────────────────────────────────────────────

    async def _send(self, opcode: int, payload: dict, future: asyncio.Future | None = None) -> int:
        ws = self._ws
        if ws is None or ws.closed:
            return -1
        for _ in range(65536):
            seq = self._seq
            self._seq = (seq + 1) & 0xFFFF
            if seq not in self._pending:
                break
        else:
            raise RuntimeError("No free MAX request IDs")
        frame = encode_frame(0, seq, opcode, payload)
        if future is not None:
            self._pending[seq] = future
        log.debug(">>> SEND op=%d seq=%d (%d bytes)", opcode, seq, len(frame))
        try:
            await ws.send_bytes(frame)
        except (Exception, asyncio.CancelledError):
            if future is not None and self._pending.get(seq) is future:
                self._pending.pop(seq)
            raise
        return seq

    async def cmd(self, opcode: int, payload: dict, timeout: float = 10) -> dict:
        """Send a request and wait for the response (cmd=1 with same seq)."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        seq = await self._send(opcode, payload, future=fut)
        if seq < 0:
            return {}
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("cmd timeout: op=%d seq=%d", opcode, seq)
            return {}
        finally:
            if self._pending.get(seq) is fut:
                self._pending.pop(seq)

    def _hello_payload(self) -> dict:
        return {
            "deviceId": self.device_id,
            "userAgent": {
                "deviceType": "WEB",
                "pushDeviceType": "WEBPUSH",
                "locale": "ru",
                "deviceLocale": "ru",
                "osVersion": "Linux",
                "deviceName": "Google Chrome 152.0",
                "headerUserAgent": _USER_AGENT,
                "isPwa": False,
                "appVersion": _APP_VERSION,
                "screen": "1920x1080 1.0x",
                "timezone": "Europe/Moscow",
            },
            "clientSessionId": self._client_session_id,
        }

    async def _heartbeat_loop(self):
        while True:
            await asyncio.sleep(self.HEARTBEAT_SEC)
            try:
                if self._ws and not self._ws.closed:
                    await self._send(OpCode.HEARTBEAT_PING, {"interactive": False})
                else:
                    break
            except Exception:
                log.exception("Heartbeat error, stopping heartbeat loop")
                break

    # ── main loop ──────────────────────────────────────────────────

    def _http_session(self) -> aiohttp.ClientSession:
        connector = ProxyConnector.from_url(self.proxy_url) if self.proxy_url else None
        return aiohttp.ClientSession(headers=_BROWSER_HEADERS, connector=connector)

    async def run(self):
        if self.debug:
            os.makedirs(DEBUG_DIR, exist_ok=True)

        async with self._http_session() as session:
            self._session = session
            while True:
                auth_timeout = asyncio.timeout(None)
                try:
                    log.info("Connecting to %s ...", self.WS_URL)
                    async with session.ws_connect(
                        self.WS_URL, headers=_WS_HEADERS
                    ) as ws, auth_timeout:
                        self._ws = ws
                        self._authorized = False
                        self._seq = 0
                        self._pending.clear()

                        auth_timeout.reschedule(asyncio.get_running_loop().time() + self.AUTH_TIMEOUT_SEC)
                        log.info("Connected. Sending handshake (appVersion=%s)...", _APP_VERSION)
                        await self._send(OpCode.HANDSHAKE, self._hello_payload())

                        self._heartbeat_task = asyncio.create_task(
                            self._heartbeat_loop()
                        )

                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                await self._handle(decode_frame(msg.data))
                                if self._authorized and auth_timeout.when() is not None:
                                    auth_timeout.reschedule(None)
                            elif msg.type == aiohttp.WSMsgType.TEXT:
                                log.warning("Ignoring unexpected text WebSocket frame")
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                log.warning("WebSocket closed/error: %s", msg.type)
                                break
                        log.info("MAX WebSocket closed (code=%s)", ws.close_code)

                except _ConnectionSetupError as exc:
                    log.warning("%s", exc)
                except Exception:
                    if auth_timeout.expired():
                        log.warning("MAX handshake/authorization timed out after %ss", self.AUTH_TIMEOUT_SEC)
                    else:
                        log.exception("Connection error")

                finally:
                    self._authorized = False
                    self._ws = None
                    if self._heartbeat_task:
                        self._heartbeat_task.cancel()
                    if self._ready_task:
                        self._ready_task.cancel()
                        self._ready_task = None
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.cancel()
                    self._pending.clear()
                    for fut in self._file_pending.values():
                        if not fut.done():
                            fut.cancel()
                    self._file_pending.clear()

                if self._on_disconnect_cb:
                    try:
                        await self._on_disconnect_cb()
                    except Exception:
                        log.exception("on_disconnect callback error")

                log.info("Reconnecting in %ds...", self.RECONNECT_SEC)
                await asyncio.sleep(self.RECONNECT_SEC)

    # ── event dispatcher ───────────────────────────────────────────

    async def _handle(self, data: dict):
        op = data.get("opcode")
        cmd = data.get("cmd")
        seq = data.get("seq")
        payload = data.get("payload", {})

        if cmd == 3 and not self._authorized and op in (OpCode.HANDSHAKE, OpCode.AUTH_SNAPSHOT):
            raise _ConnectionSetupError(f"MAX connection setup rejected: op={op} seq={seq} code={payload.get('error')}")

        # cmd=1 is a response to our request — resolve the pending future
        if cmd == 1 and seq in self._pending:
            fut = self._pending.pop(seq)
            if not fut.done():
                fut.set_result(payload)
            if op not in (OpCode.HANDSHAKE, OpCode.AUTH_SNAPSHOT):
                log.debug("<<< RESP  op=%-4s seq=%s", op, seq)

        # cmd=3 is an error response
        elif cmd == 3 and seq in self._pending:
            fut = self._pending.pop(seq)
            if not fut.done():
                fut.set_result({"_max_error": payload})
            log.warning("<<< ERROR op=%-4s seq=%s | code=%s", op, seq, payload.get("error"))

        # server-initiated events — not a reply to one of our requests
        else:
            if op == OpCode.HANDSHAKE and cmd == 1:
                log.info("Handshake OK → sending auth token...")
                await self._send(
                    OpCode.AUTH_SNAPSHOT,
                    {
                        "chatsCount": 10,
                        "interactive": True,
                        "token": self.token,
                    },
                )

            elif op == OpCode.AUTH_SNAPSHOT and cmd == 1:
                self._my_id = profile_contact(payload).get("id")
                self._authorized = True
                log.info("Authorized! my_id=%s", self._my_id)
                if self.debug:
                    self._dump_json("snapshot.json", payload)

                if self._on_ready_cb:
                    # The callback issues RPCs whose replies this loop must read.
                    self._ready_task = asyncio.create_task(self._on_ready_cb(payload))
                    self._ready_task.add_done_callback(_log_task_exception)

            elif op == OpCode.DISPATCH:
                self._dispatch_counter += 1
                if self.debug and self._dispatch_counter <= 20:
                    self._dump_json(
                        f"dispatch_{self._dispatch_counter:04d}.json", payload
                    )

                self.dispatch_message(payload)

            elif op == OpCode.UPLOAD_READY:
                # Server confirms an uploaded file/video finished server-side processing.
                file_id = payload.get("fileId")
                if file_id is not None:
                    fut = self._file_pending.pop(int(file_id), None)
                    if fut and not fut.done():
                        fut.set_result(payload)
                log.debug("UPLOAD_READY op=136: fileId=%s", file_id)

            elif op in (OpCode.HEARTBEAT_PING,):
                log.debug("Heartbeat op=%s", op)

            elif cmd == 3:
                log.warning("<<< ERROR op=%-4s seq=%s | code=%s", op, seq, payload.get("error"))

            elif cmd != 1:
                log.debug("<<< EVENT op=%-4s cmd=%-3s | fields=%s", op, cmd, list(payload))

    def dispatch_message(self, payload: dict) -> None:
        if not self._on_message_cb:
            return
        msg = self._parse_message(payload)
        if not self._should_dispatch_message(msg) or payload["message"].get("updateTime") is not None:
            return
        if not self._can_start_message(msg):
            log.info("Skipping duplicate MAX message: chat=%s message_id=%s",
                     msg.chat_id, msg.message_id)
            return
        task = asyncio.create_task(self._run_message_callback(msg))
        task.add_done_callback(_log_task_exception)

    # ── WebSocket RPC: fetch contacts ──────────────────────────────

    async def fetch_contacts(self, contact_ids: list[int]) -> dict:
        """Fetch contact info via WS opcode 32. Returns raw response payload."""
        if not contact_ids:
            return {}
        resp = await self.cmd(OpCode.CONTACT_GET, {"contactIds": contact_ids})
        if self.debug:
            self._dump_json("contacts_response.json", resp)
        log.info("fetch_contacts(%s) → keys: %s", contact_ids, list(resp.keys()))
        return resp

    async def fetch_chat(self, chat_id) -> dict:
        """Fetch chat metadata via WS opcode 48. Returns raw response payload."""
        resp = await self.cmd(OpCode.CHAT_GET, {"chatIds": [chat_id]})
        if self.debug:
            self._dump_json(f"chat_{chat_id}.json", resp)
        log.info(
            "fetch_chat(%s) → keys: %s",
            chat_id,
            list(resp.keys()) if isinstance(resp, dict) else type(resp).__name__,
        )
        return resp

    async def send_message(self, chat_id, text: str = "", elements=None,
                            attaches=None) -> dict:
        """Send a message to a Max chat. Returns the server response.

        Both ``elements`` (text formatting) and ``attaches`` (photos, files,
        voice, ...) are optional. Pass an empty ``text`` together with an
        attach to send a media-only message.
        """
        if elements is None:
            elements = []
        if attaches is None:
            attaches = []
        cid = int(time.time() * 1000) * 1000 + random.randint(0, 999)
        self._mark_outbound_cid(chat_id, cid)
        message = {
            "text": text,
            "cid": cid,
            "elements": elements,
            "attaches": attaches,
        }
        resp = await self.cmd(
            OpCode.SEND_MESSAGE,
            {
                "chatId": chat_id,
                "message": message,
                "notify": True,
            },
        )
        ok = bool(resp) and "_max_error" not in resp
        log.info("send_message(chat=%s, attaches=%d) → %s",
                 chat_id, len(attaches), "OK" if ok else "FAIL")
        return resp

    # ── media upload ───────────────────────────────────────────────

    async def upload_photo(self, data: bytes, chat_id=None,
                            filename: str = "image.jpg",
                            mimetype: str = "image/jpeg") -> dict | None:
        """Upload a photo and return an attach dict for send_message.

        Protocol (reverse-engineered, see nsdkinx/vkmax):
          1. opcode 80 → response.payload.url
          2. (optional) opcode 65 → 'I'm uploading PHOTO' indicator
          3. multipart POST file to URL → JSON {'photos': {key: {'token': ...}}}
          4. token → {"_type": "PHOTO", "photoToken": token}
        """
        resp = await self.cmd(OpCode.PHOTO_UPLOAD_URL, {"count": 1})
        if not resp or "_max_error" in resp:
            log.error("Photo upload URL request failed")
            return None
        url = resp.get("url")
        if not url:
            log.error("Photo upload response missing 'url'")
            return None

        if chat_id is not None:
            await self.cmd(OpCode.ATTACH_TYPING,
                           {"chatId": chat_id, "type": "PHOTO"})

        body = await self._http_upload(url, data, filename, mimetype,
                                        expect_json=True)
        if not isinstance(body, dict):
            return None

        photos = body.get("photos") or {}
        if not photos:
            log.error("Photo upload OK but no 'photos' in response")
            return None
        first = next(iter(photos.values()))
        token = first.get("token") if isinstance(first, dict) else None
        if not token:
            log.error("Photo upload response missing token")
            return None
        return {"_type": "PHOTO", "photoToken": token}

    async def open_by_link(self, link: str) -> dict:
        """Resolve a max.ru invite link via opcode 57.

        Works for ``/join/<token>`` (group / channel invite — chat namespace).
        ``/u/<token>`` (user share link) needs a different, undocumented
        opcode that we haven't reverse-engineered yet — server returns
        ``not.found`` for chat-namespace lookup.
        """
        resp = await self.cmd(57, {"link": link})
        log.info("open_by_link(%s) → fields=%s", _url_host(link), list(resp))
        return resp

    async def fetch_history(self, chat_id, since_ms: int) -> list[dict]:
        response = await self.cmd(OpCode.GET_MESSAGES, {
            "chatId": chat_id,
            "from": since_ms,
            "forward": 20,
            "backward": 0,
            "getMessages": True,
        })
        return [
            message for message in response.get("messages") or []
            if isinstance(message, dict)
            and isinstance(message.get("time"), int)
            and message["time"] >= since_ms
        ]

    async def download_audio_url(self, audio_id, chat_id, message_id,
                                  token: str | None = None) -> str | None:
        """Resolve an audio attach reference into a downloadable URL.

        Empirically: opcodes 84/85/89 in this range are routed to the calls
        service or other unrelated subsystems and a single proto.payload
        validation failure tears down the whole WebSocket. So instead of
        blind opcode probing, try the same HTTP URL pattern that MAX uses
        for incoming photos — both are tokenised through the same CDN
        (i.oneme.ru) and the audio `token` happens to look like the `r`
        parameter used in photo baseUrls.
        """
        if not token:
            log.warning("download_audio_url: no token in attach")
            return None

        # Candidate URL templates, ordered by likelihood.
        candidates = [
            f"https://i.oneme.ru/i?r={token}",
            f"https://i.oneme.ru/a?r={token}",
            f"https://i.oneme.ru/audio?r={token}",
            f"https://i.oneme.ru/?audioId={audio_id}&token={token}",
        ]
        log.info("download_audio_url: trying %d HTTP candidates", len(candidates))
        for url in candidates:
            ok = await self._probe_audio_url(url)
            if ok:
                log.info("download_audio_url: found audio at %s", _url_host(url))
                return url

        # Last cheap try: maybe the audio is stored in the same backend as
        # regular files, so opcode 88 (file_download) with audioId-as-fileId
        # could resolve. This opcode is well-known and won't tear down WS.
        try:
            audio_id_int = int(audio_id)
        except (TypeError, ValueError):
            audio_id_int = None
        if audio_id_int is not None and chat_id is not None and message_id:
            resp = await self.cmd(OpCode.GET_FILE_URL, {
                "fileId": audio_id_int,
                "chatId": chat_id,
                "messageId": str(message_id),
            })
            log.debug("download_audio_url op=88(file-as-audio) → fields=%s", list(resp))
            if resp and "_max_error" not in resp:
                url = resp.get("url")
                if isinstance(url, str) and url.startswith("http"):
                    return url

        log.warning("download_audio_url: nothing resolved an audio URL")
        return None

    async def _probe_audio_url(self, url: str) -> bool:
        """HEAD-probe a candidate URL — accept if HTTP 200 with non-HTML body."""
        session = getattr(self, "_session", None)
        close_after = False
        if session is None or session.closed:
            session = self._http_session()
            close_after = True
        try:
            async with session.get(
                url, headers=_HTTP_HEADERS,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                ct = resp.headers.get("Content-Type", "")
                log.info("probe %s → HTTP %d, Content-Type=%s",
                          _url_host(url), resp.status, ct)
                if resp.status != 200:
                    return False
                # Reject obviously-HTML responses (error/redirect pages).
                if "text/html" in ct.lower():
                    return False
                return True
        except Exception as exc:
            log.warning("Audio probe failed at %s (%s)", _url_host(url), type(exc).__name__)
            return False
        finally:
            if close_after:
                await session.close()

    async def upload_audio(self, data: bytes, chat_id=None,
                            filename: str = "voice.ogg",
                            mimetype: str = "audio/ogg",
                            timeout: float = 60.0) -> dict | None:
        """Upload a voice / audio message.

        Known limitation: MAX stores audio in a different namespace from
        regular files; ``fileId`` from the file-upload path is rejected by
        the audio service ("EJB service unavailable"). Until we figure out
        the dedicated audio-upload endpoint, voice arrives in MAX as an
        ``.ogg`` file rather than a voice bubble.
        """
        return await self.upload_file(
            data, chat_id=chat_id, filename=filename, mimetype=mimetype,
            attach_type="FILE", timeout=timeout,
        )

    async def upload_file(self, data: bytes, chat_id=None,
                           filename: str = "file.bin",
                           mimetype: str = "application/octet-stream",
                           attach_type: str = "FILE",
                           timeout: float = 60.0) -> dict | None:
        """Upload a generic file (used for voice, audio, documents, video).

        Unlike photos, the server processes the file asynchronously and only
        then sends an opcode-136 UPLOAD_READY event. We wait for that event
        before returning the attach dict — otherwise the SEND_MESSAGE that
        follows would reference a file the server hasn't finished ingesting.
        """
        resp = await self.cmd(OpCode.FILE_UPLOAD_URL, {"count": 1})
        if not resp or "_max_error" in resp:
            log.error("File upload URL request failed")
            return None
        info_list = resp.get("info") or []
        if not info_list:
            log.error("File upload response missing 'info'")
            return None
        info = info_list[0]
        url = info.get("url")
        file_id = info.get("fileId")
        if not url or file_id is None:
            log.error("File upload info missing url/fileId")
            return None

        if chat_id is not None:
            await self.cmd(OpCode.ATTACH_TYPING,
                           {"chatId": chat_id, "type": attach_type})

        # Register the pending future BEFORE the POST so the server's reply
        # (which may arrive before our POST coroutine resumes) is not lost.
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._file_pending[int(file_id)] = fut

        try:
            if not await self._http_upload(url, data, filename, mimetype, expect_json=False):
                return None
            if fut.cancelled():
                return None
            await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("File upload server processing timed out (fileId=%s)",
                        file_id)
            return None
        except asyncio.CancelledError:
            if fut.cancelled() and not asyncio.current_task().cancelling():
                return None
            raise
        finally:
            if self._file_pending.get(int(file_id)) is fut:
                self._file_pending.pop(int(file_id))

        return {"_type": attach_type, "fileId": file_id}

    async def _http_upload(self, url: str, data: bytes, filename: str,
                            mimetype: str, expect_json: bool):
        """POST multipart bytes to an upload URL. Returns parsed JSON if
        ``expect_json`` is True, otherwise True on HTTP 200, or None on error.
        """
        session = getattr(self, "_session", None)
        close_after = False
        if session is None or session.closed:
            session = self._http_session()
            close_after = True
        try:
            form = aiohttp.FormData()
            form.add_field("file", data, filename=filename, content_type=mimetype)
            async with session.post(
                url, headers=_HTTP_HEADERS, data=form,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                if resp.status != 200:
                    log.error("Upload POST failed: HTTP %d (%s)", resp.status, _url_host(url))
                    return None
                if expect_json:
                    try:
                        return await resp.json()
                    except Exception:
                        log.warning("Upload response is not JSON (%s)", _url_host(url))
                        return None
                # consume body to release connection
                await resp.read()
                return True
        except Exception as exc:
            log.warning("Upload POST failed at %s (%s)", _url_host(url), type(exc).__name__)
            return None
        finally:
            if close_after:
                await session.close()

    async def download_file(self, url: str, *, omit_origin: bool = False) -> bytes | None:
        """Download a file by URL, returning raw bytes or None on failure."""
        session = getattr(self, "_session", None)
        close_after = False
        if session is None or session.closed:
            session = self._http_session()
            close_after = True
        try:
            async with session.get(
                url, headers=_HTTP_HEADERS_NO_ORIGIN if omit_origin else _HTTP_HEADERS,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    log.info("Downloaded from %s (%d bytes)", _url_host(url), len(data))
                    return data
                log.warning("Download failed from %s — HTTP %d", _url_host(url), resp.status)
        except Exception as exc:
            log.warning("Download failed from %s (%s)", _url_host(url), type(exc).__name__)
        finally:
            if close_after:
                await session.close()
        return None

    # ── message parsing ────────────────────────────────────────────

    def _parse_message(self, payload: dict) -> MaxMessage | None:
        msg_body = payload.get("message")
        if not msg_body or not isinstance(msg_body, dict):
            return None

        msg = MaxMessage(
            chat_id=payload.get("chatId"),
            sender_id=msg_body.get("sender"),
            text=msg_body.get("text") or "",
            timestamp=msg_body.get("time"),
            message_id=str(msg_body.get("id", "")),
            cid=msg_body.get("cid"),
            attaches=msg_body.get("attaches") or [],
            link=msg_body.get("link") or {},
            raw=payload,
        )

        if self._my_id and msg.sender_id == self._my_id:
            msg.is_self = True

        return msg

    # ── debug helpers ──────────────────────────────────────────────

    @staticmethod
    def _dump_json(filename: str, data: dict) -> None:
        path = os.path.join(DEBUG_DIR, filename)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2,
                          default=lambda value: f"<{type(value).__name__}>")
            log.info("Dumped %s (%d bytes)", path, os.path.getsize(path))
        except Exception:
            log.exception("Failed to dump %s", path)
