"""One-use private upload links. Only the Telegram side can select a destination."""
import asyncio
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

CHUNK = 4 * 1024 * 1024
TTL = 30 * 60
LABELS = {"main": "Main video", "background": "Background video", "logo": "Video logo"}
EXPIRED = "Link expired or cancelled. Request a new link with /upload in Telegram."


def public_base():
    url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not url:
        domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().rstrip("/")
        if not domain:
            return ""
        url = "https://" + domain
    try:
        parts = urlsplit(url)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if (not parts.hostname or parts.path or parts.query or parts.fragment or
                parts.username is not None or re.search(r"[\s\\]", url) or
                parts.scheme not in ({"http", "https"} if local else {"https"})):
            raise ValueError
        _ = parts.port
        return url
    except ValueError:
        logging.warning("Invalid upload domain. Provide a public HTTPS origin without a path.")
        return ""


@dataclass(eq=False, repr=False)
class BrowserUpload:
    user: int
    message: object
    target: str
    mode: str | None
    expires: float
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    file_id: str = field(default_factory=lambda: "browser-" + secrets.token_hex(16))
    path: Path | None = None
    total: int = 0
    received: int = 0
    transfer: str = ""
    busy: bool = False
    queued: bool = False

    def cleanup(self):
        if self.path is not None:
            shutil.rmtree(self.path.parent, ignore_errors=True)
            self.path = None


@web.middleware
async def private_headers(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = web.Response(text=exc.text, status=exc.status)
    response.headers.update({
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                                    "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                    "base-uri 'none'; form-action 'none'"),
    })
    return response


class BrowserServer:
    def __init__(self, root, queue, base, limit):
        self.root, self.queue, self.base, self.limit = root, queue, base, limit
        self.links = {}
        self.receipts = {}
        self.reading = 0
        self.runner = self.reaper = None
        self.web = web.Application(client_max_size=CHUNK + 1, middlewares=[private_headers],
                                   handler_args={"auto_decompress": False})
        self.web.add_routes([
            web.get("/", self.health), web.get("/health", self.health),
            web.get("/upload", self.page), web.get("/upload.js", self.script),
            web.post("/api/info", self.info), web.post("/api/chunk", self.chunk),
        ])

    async def health(self, request):
        return web.Response(text="Overley is online. Open your Telegram bot and send /upload.")

    async def page(self, request):
        return web.Response(text=Path(__file__).with_name("upload.html").read_text(encoding="utf-8"),
                            content_type="text/html")

    async def script(self, request):
        return web.Response(text=Path(__file__).with_name("upload.js").read_text(encoding="utf-8"),
                            content_type="application/javascript")

    def discard(self, link):
        self.links.pop(link.token, None)
        link.cleanup()

    def cancel(self, user):
        for link in list(self.links.values()):
            if link.user == user:
                self.discard(link)

    def expire(self):
        now = time.monotonic()
        for link in list(self.links.values()):
            if not link.queued and link.expires <= now:
                self.discard(link)
        for token, end in list(self.receipts.items()):
            if end <= now:
                del self.receipts[token]

    def issue(self, user, message, target, mode):
        self.expire()
        if not self.base or message.chat_id != user or user <= 0:
            raise ValueError("Request a private link from the bot.")
        if any(link.queued and link.user == user for link in self.links.values()):
            raise ValueError("Your video is already queued. Please wait for the result.")
        self.cancel(user)
        if len(self.links) >= 256:
            raise ValueError("Too many uploads are pending. Please try again shortly.")
        link = BrowserUpload(user, message, target, mode, time.monotonic() + TTL)
        self.links[link.token] = link
        # A fragment is never included in the HTTP request line or in proxy access logs.
        return self.base + "/upload#" + link.token

    def claim(self, link):
        if not link.queued or self.links.get(link.token) is not link:
            return False
        del self.links[link.token]
        self.receipts[link.token] = time.monotonic() + TTL
        return True

    def authorize(self, request):
        if request.headers.get("Origin", self.base) != self.base:
            raise web.HTTPForbidden(text="Open the original upload link in Telegram.")
        auth = request.headers.get("Authorization", "")
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", auth):
            raise web.HTTPUnauthorized(text=EXPIRED)
        token = auth[7:]
        link = self.links.get(token)
        if link and not link.queued and time.monotonic() >= link.expires:
            self.discard(link)
            link = None
        if not link and self.receipts.get(token, 0) <= time.monotonic():
            raise web.HTTPGone(text=EXPIRED)
        return link

    async def info(self, request):
        link = self.authorize(request)
        if link is None or link.queued:
            return web.json_response({"done": True})
        return web.json_response({"mode": LABELS[link.target], "limit": self.limit, "chunk": CHUNK,
                                  "remaining": max(1, int(link.expires-time.monotonic()))})

    async def chunk(self, request):
        link = self.authorize(request)
        if link is None or link.queued:
            raise web.HTTPConflict(text="Upload already received. Check Telegram.")
        if link.busy or self.reading >= 4:
            raise web.HTTPTooManyRequests(text="Server busy. Please retry.")
        if request.headers.get("Content-Encoding") or request.content_type != "application/octet-stream":
            raise web.HTTPUnsupportedMediaType(text="Send a video file.")
        length = request.content_length
        if length is None or not 0 < length <= CHUNK:
            raise web.HTTPBadRequest(text="Invalid video chunk.")
        transfer = request.headers.get("X-Transfer", "")
        try:
            offset = int(request.headers["X-Offset"])
            total = int(request.headers["X-Size"])
        except (KeyError, ValueError):
            raise web.HTTPBadRequest(text="Invalid video size.") from None
        if not re.fullmatch(r"[0-9a-f]{32}", transfer) or not 0 <= offset < total:
            raise web.HTTPBadRequest(text="Invalid upload request.")
        if total > self.limit:
            raise web.HTTPRequestEntityTooLarge(max_size=self.limit, actual_size=total,
                                                text=f"Choose a video under {self.limit // 1_000_000} MB.")
        if length != min(CHUNK, total-offset):
            raise web.HTTPBadRequest(text="Incomplete video chunk.")
        if link.transfer and (transfer != link.transfer or total != link.total):
            raise web.HTTPConflict(text="This link is in use. Request another with /upload.")
        if offset != link.received:
            if offset + length == link.received:  # Acknowledgement was lost. Never append twice.
                return web.json_response({"received": link.received, "done": False})
            raise web.HTTPConflict(text="Upload is out of order. Request a new link with /upload.")
        link.busy = True
        self.reading += 1
        try:
            async with asyncio.timeout(240):
                data = await request.read()
            if len(data) != length:
                raise web.HTTPBadRequest(text="Incomplete upload. Retry this part.")
            if self.authorize(request) is not link:
                raise web.HTTPGone(text=EXPIRED)
            # Reserve space for in-flight uploads. All mutations below run on the same event loop.
            if link.path is None:
                reserved = sum(x.total - x.received for x in self.links.values())
                if total + reserved + 100_000_000 > shutil.disk_usage(self.root).free:
                    raise web.HTTPServiceUnavailable(text="Insufficient server storage. Try a smaller video.")
                link.path = Path(tempfile.mkdtemp(prefix="job-browser-", dir=self.root)) / "video"
                link.transfer, link.total = transfer, total
            with link.path.open("ab") as dest:
                dest.write(data)
            link.received += length
            if link.received == total:
                if link.path.stat().st_size != total:
                    raise OSError("Incorrect upload length")
                link.queued = True
                self.queue.put_nowait(link)
            return web.json_response({"received": link.received, "done": link.queued})
        except TimeoutError:
            raise web.HTTPRequestTimeout(text="Connection timed out. Retry the upload.") from None
        except ConnectionError:
            # Keep already acknowledged chunks available for a retry.
            raise web.HTTPRequestTimeout(text="Connection interrupted. Retry this part.") from None
        except (OSError, asyncio.QueueFull):
            self.discard(link)
            raise web.HTTPServiceUnavailable(text="Could not store the video. Request another link.") from None
        finally:
            link.busy = False
            self.reading -= 1

    async def sweep(self):
        while True:
            await asyncio.sleep(30)
            self.expire()

    async def start(self, host, port):
        self.runner = web.AppRunner(self.web, access_log=None, shutdown_timeout=5)
        await self.runner.setup()
        await web.TCPSite(self.runner, host, port).start()
        self.reaper = asyncio.create_task(self.sweep())

    async def stop(self):
        if self.reaper:
            self.reaper.cancel()
            with suppress(asyncio.CancelledError):
                await self.reaper
        if self.runner:
            await self.runner.cleanup()
        for link in list(self.links.values()):
            self.discard(link)
        self.receipts.clear()
