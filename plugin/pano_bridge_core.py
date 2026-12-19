"""Zero-CDB core for the local Google Map Tiles API Street View bridge."""
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import math
import re
import secrets
import threading
import time

from PIL import Image
from streetview_tile_adapter import AdapterError, ID_PATTERN, TileAdapter, make_transport


def encode_jpeg(img, quality=88):
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class SharedSession:
    """Thread-safe shared Google Map Tiles API Street View session across all panoramas."""

    def __init__(self, key, transport=None, now=time.time, max_tiles=5000):
        self._key = key
        self._transport = transport or make_transport()
        self._now = now
        self._lock = threading.Lock()
        self._session = None
        self._expiry = 0
        self.remaining = max_tiles
        self.session_creates = 0

    def get_session(self):
        with self._lock:
            if self._session and self._now() + 60 < self._expiry:
                return self._session, self._expiry
            reply = self._transport(
                "/v1/createSession",
                {"key": self._key},
                {"mapType": "streetview", "language": "en-US", "region": "US"},
            )
            if reply.status != 200 or reply.content_type != "application/json":
                raise AdapterError(502, f"Google session creation failed (HTTP {reply.status}).")
            try:
                data = json.loads(reply.body)
                expiry = int(data.get("expiry", 0))
            except (ValueError, TypeError, UnicodeError):
                raise AdapterError(502, "Google returned unreadable session data.") from None
            token = data.get("session")
            if not isinstance(token, str) or not token or expiry <= self._now() + 60:
                raise AdapterError(502, "Google did not supply a usable Street View session.")
            self._session, self._expiry = token, expiry
            self.session_creates += 1
            return self._session, self._expiry

    def consume_tile_budget(self):
        with self._lock:
            if self.remaining <= 0:
                raise AdapterError(429, "Session tile budget reached. Restart to approve more tiles.")
            self.remaining -= 1

    def make_adapter(self, public_id):
        adapter = TileAdapter(self._key, public_id, max_tiles=10**9, transport=self._transport, now=self._now)
        shared = self

        def ensure_shared():
            token, expiry = shared.get_session()
            if adapter._session != token:
                adapter._session = token
                adapter._expiry = expiry
                adapter._api_id = None
                adapter._manifest = None

        orig_tile = adapter.tile

        def budgeted_tile(z, x, y):
            shared.consume_tile_budget()
            return orig_tile(z, x, y)

        adapter._ensure_session = ensure_shared
        adapter.tile = budgeted_tile
        return adapter


class PanoCache:
    """In-memory cache for a single contributed panorama ID."""

    def __init__(self, adapter):
        self.adapter = adapter
        self._init_lock = threading.Lock()
        self._lock = threading.Lock()
        self.manifest = None
        self.w = self.h = self.tw = self.th = self.top = 0
        self._raw = {}
        self._derived = {}
        self._failed = set()
        self.api_fetches = 0
        self.cache_hits = 0

    def ensure_ready(self):
        if self.manifest is not None:
            return False
        with self._init_lock:
            if self.manifest is not None:
                return False
            m = self.adapter.manifest()
            self.w = m["imageWidth"]
            self.h = m["imageHeight"]
            self.tw = m["tileWidth"]
            self.th = m["tileHeight"]
            self.top = math.ceil(math.log2(self.w / self.tw))
            self.manifest = m
            return True

    def _get_raw(self, z, x, y):
        key = (z, x, y)
        with self._lock:
            if key in self._raw:
                self.cache_hits += 1
                return self._raw[key]
            if key in self._failed:
                raise AdapterError(404, "Tile previously unavailable.")
        try:
            reply = self.adapter.tile(z, x, y)
        except AdapterError:
            with self._lock:
                self._failed.add(key)
            raise
        with self._lock:
            self._raw[key] = reply.body
            self.api_fetches += 1
        return reply.body

    def preview_jpeg(self, req_w=512, req_h=256):
        self.ensure_ready()
        tw = max(64, min(1024, req_w))
        th = max(32, min(512, req_h))
        cache_key = ("preview", tw, th)
        with self._lock:
            if cache_key in self._derived:
                self.cache_hits += 1
                return self._derived[cache_key]
        z0 = self._get_raw(0, 0, 0)
        with Image.open(BytesIO(z0)) as img:
            crop_h = min(img.height, max(1, round(img.width * (self.h / self.w))))
            cropped = img.crop((0, 0, img.width, crop_h))
            if cropped.size != (tw, th):
                cropped = cropped.resize((tw, th), Image.Resampling.LANCZOS)
            data = encode_jpeg(cropped)
        with self._lock:
            self._derived[cache_key] = data
        return data

    def tile_jpeg(self, z, x, y):
        self.ensure_ready()
        if z == 0:
            return self._get_raw(0, 0, 0)
        if z <= self.top:
            cols = math.ceil(self.w / 2**(self.top - z) / self.tw)
            rows = math.ceil(self.h / 2**(self.top - z) / self.th)
            if x >= cols or y >= rows:
                raise AdapterError(404, "Tile outside panorama bounds.")
            return self._get_raw(z, x, y)
        key = (z, x, y)
        with self._lock:
            if key in self._derived:
                self.cache_hits += 1
                return self._derived[key]
        scale = 2 ** (z - self.top)
        parent = self._get_raw(self.top, x // scale, y // scale)
        with Image.open(BytesIO(parent)) as img:
            sw = max(1, img.width // scale)
            sh = max(1, img.height // scale)
            ox = (x % scale) * sw
            oy = (y % scale) * sh
            patch = img.crop((ox, oy, ox + sw, oy + sh)).resize((self.tw, self.th), Image.Resampling.LANCZOS)
            data = encode_jpeg(patch)
        with self._lock:
            self._derived[key] = data
        return data


class MultiPanoManager:
    """LRU cache of contributed panoramas sharing one Street View API session."""

    def __init__(self, session, max_panos=24, on_resolved=None):
        self.session = session
        self.max_panos = max_panos
        self.on_resolved = on_resolved
        self._lock = threading.Lock()
        self._panos = OrderedDict()
        self._unavailable = set()
        self.resolved_count = 0
        self.unavailable_count = 0
        self.total_fetches = 0
        self.total_hits = 0

    def _get_cache(self, pano_id):
        if not ID_PATTERN.fullmatch(pano_id):
            raise AdapterError(400, "Invalid panorama ID format.")
        with self._lock:
            if pano_id in self._unavailable:
                raise AdapterError(404, "Panorama previously unavailable.")
            cache = self._panos.get(pano_id)
            if cache is not None:
                self._panos.move_to_end(pano_id)
                return cache
            cache = PanoCache(self.session.make_adapter(pano_id))
            self._panos[pano_id] = cache
            while len(self._panos) > self.max_panos:
                _, evicted = self._panos.popitem(last=False)
                self.total_fetches += evicted.api_fetches
                self.total_hits += evicted.cache_hits
            return cache

    def _handle_failure(self, pano_id, err):
        msg = str(err)
        if err.status in (400, 404, 409) or "HTTP 404" in msg or "HTTP 400" in msg:
            with self._lock:
                self._unavailable.add(pano_id)
                self._panos.pop(pano_id, None)
                self.unavailable_count += 1

    def _notify_if_new(self, cache):
        with self._lock:
            self.resolved_count += 1
        if self.on_resolved:
            self.on_resolved(cache)

    def preview_jpeg(self, pano_id, req_w=512, req_h=256):
        cache = self._get_cache(pano_id)
        try:
            is_new = cache.ensure_ready()
            if is_new:
                self._notify_if_new(cache)
            return cache.preview_jpeg(req_w, req_h)
        except AdapterError as err:
            self._handle_failure(pano_id, err)
            raise

    def tile_jpeg(self, pano_id, z, x, y):
        cache = self._get_cache(pano_id)
        try:
            is_new = cache.ensure_ready()
            if is_new:
                self._notify_if_new(cache)
            return cache.tile_jpeg(z, x, y)
        except AdapterError as err:
            self._handle_failure(pano_id, err)
            raise

    def totals(self):
        with self._lock:
            fetches = self.total_fetches + sum(c.api_fetches for c in self._panos.values())
            hits = self.total_hits + sum(c.cache_hits for c in self._panos.values())
            return {
                "panos_resolved": self.resolved_count,
                "panos_unavailable": self.unavailable_count,
                "api_fetches": fetches,
                "cache_hits": hits,
                "sessions": self.session.session_creates,
                "budget_left": self.session.remaining,
            }


def serve_multi_bridge(manager, log_fn=None):
    log = log_fn or (lambda *_: None)
    nonce = secrets.token_hex(4)
    prefix = f"/earthvr-local/{nonce}/"
    pid_pat = r"(?P<id>[A-Za-z0-9_-]{16,127})"
    dims = r"w(?P<w>[1-9][0-9]{0,4})-h(?P<h>[1-9][0-9]{0,4})"
    preview_res = (
        re.compile(rf"/p/{pid_pat}={dims}[A-Za-z0-9_-]*"),
        re.compile(rf"/{pid_pat}/{dims}[A-Za-z0-9_-]*/photo\.jpg"),
    )
    esc = re.escape(prefix)
    tile_res = (
        re.compile(rf"{esc}p/{pid_pat}=x(?P<x>[0-9]{{1,3}})-y(?P<y>[0-9]{{1,3}})-z(?P<z>[0-9]{{1,2}})(?P<sfx>-[a-z0-9]+)?"),
        re.compile(rf"{esc}{pid_pat}=x(?P<x>[0-9]{{1,3}})-y(?P<y>[0-9]{{1,3}})-z(?P<z>[0-9]{{1,2}})(?P<sfx>-[a-z0-9]+)?"),
        re.compile(rf"{esc}{pid_pat}/x(?P<x>[0-9]{{1,3}})-y(?P<y>[0-9]{{1,3}})-z(?P<z>[0-9]{{1,2}})(?P<sfx>-[a-z0-9]+)?/photo"),
    )
    lock = threading.Lock()
    stats = {"preview": 0, "tiles": 0, "errors": 0, "unmatched": 0, "unique": set()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            local = f"127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != local:
                self._empty(403)
                return
            for pat in preview_res:
                m = pat.fullmatch(self.path)
                if m:
                    pano_id = m["id"]
                    w, h = int(m["w"]), int(m["h"])
                    try:
                        payload = manager.preview_jpeg(pano_id, w, h)
                    except AdapterError as err:
                        with lock:
                            stats["errors"] += 1
                            e = stats["errors"]
                        code = 404 if (err.status == 404 or "HTTP 404" in str(err)) else (
                            err.status if err.status in (400, 429) else 502
                        )
                        if e <= 25:
                            log(f"PREVIEW_ERROR id={pano_id[:12]}.. http={code} status={err.status}")
                        self._empty(code)
                        return
                    with lock:
                        stats["preview"] += 1
                    self._send_jpeg(payload)
                    return

            for pat in tile_res:
                m = pat.fullmatch(self.path)
                if m:
                    pano_id = m["id"]
                    z, x, y = int(m["z"]), int(m["x"]), int(m["y"])
                    try:
                        payload = manager.tile_jpeg(pano_id, z, x, y)
                    except AdapterError as err:
                        with lock:
                            stats["errors"] += 1
                            e = stats["errors"]
                        code = 404 if (err.status == 404 or "HTTP 404" in str(err)) else (
                            err.status if err.status in (400, 429) else 502
                        )
                        if e <= 25:
                            log(f"TILE_ERROR id={pano_id[:12]}.. z={z} x={x} y={y} http={code} status={err.status}")
                        self._empty(code)
                        return
                    key = (pano_id, z, x, y)
                    with lock:
                        stats["tiles"] += 1
                        stats["unique"].add(key)
                    self._send_jpeg(payload)
                    return

            with lock:
                stats["unmatched"] += 1
                u = stats["unmatched"]
            if u <= 20:
                kind = "tile-prefix" if self.path.startswith(prefix) else "preview-other"
                log(f"UNMATCHED kind={kind} len={len(self.path)}")
            self._empty(404)

        def _empty(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_jpeg(self, payload):
            self.send_response(200)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Type", "image/jpeg")
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    return server, thread, base, base + prefix, stats
