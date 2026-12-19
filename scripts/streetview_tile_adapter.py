"""Local adapter for documented Google Street View Tiles, keyed by original panorama identity."""
from dataclasses import dataclass
import argparse
import base64
import getpass
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

API_HOST = "https://tile.googleapis.com"
GREAT_KILLS = "CIHM0ogKEICAgID4nPPu9QE"
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,127}", re.ASCII)
TILE_PATH = re.compile(r"/v1/tile/([0-5])/(\d{1,2})/(\d{1,2})", re.ASCII)

class AdapterError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

@dataclass(frozen=True)
class Reply:
    status: int
    content_type: str
    body: bytes

def typed_reference(public_id):
    if not ID_PATTERN.fullmatch(public_id):
        raise ValueError("Expected a plain contributed panorama ID.")
    payload = public_id.encode("ascii")
    wire = bytes((8, 10, 18, len(payload))) + payload
    return base64.urlsafe_b64encode(wire).decode("ascii").replace("=", ".")

def matched_identity(actual, expected):
    if not isinstance(actual, str):
        return False
    if actual == expected:
        return True
    encoded = actual.rstrip(".=")
    try:
        found = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        wanted = typed_reference(expected).replace(".", "=")
        return found == base64.urlsafe_b64decode(wanted)
    except ValueError:
        return False

def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None

def make_transport():
    transport_state = threading.local()

    def send(path, params, body=None, max_bytes=1024 * 1024):
        if not hasattr(transport_state, "opener"):
            transport_state.opener = build_opener(NoRedirect)
        encoded = None if body is None else json.dumps(body).encode("utf-8")
        headers = {} if body is None else {"Content-Type": "application/json"}
        url = API_HOST + path + "?" + urlencode(params)
        try:
            with transport_state.opener.open(Request(url, data=encoded, headers=headers), timeout=15) as response:
                payload = response.read(max_bytes + 1)
                if len(payload) > max_bytes:
                    raise AdapterError(502, "Google response exceeded the adapter limit.")
                return Reply(response.status, response.headers.get_content_type(), payload)
        except HTTPError as error:
            with error:
                return Reply(error.code, "", b"")
        except (URLError, OSError):
            raise AdapterError(502, "Could not reach the Google Map Tiles API.") from None
    return send

class LocalHTTPServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(8)
        return connection, address

class TileAdapter:
    """A single-target live renderer session. Google IDs and credentials stay inside."""

    def __init__(self, key, public_id, max_tiles=64, transport=None, now=time.time):
        self.public_id = public_id
        self.reference = typed_reference(public_id)
        self._key = key
        self._transport = transport or make_transport()
        self._now = now
        self._session = None
        self._expiry = 0
        self._api_id = None
        self._manifest = None
        self._lock = threading.Lock()
        self.remaining = max_tiles

    def _json(self, path, params, body=None):
        reply = self._transport(path, params, body)
        if reply.status != 200:
            raise AdapterError(502, f"Google returned HTTP {reply.status} for {path.rsplit('/', 1)[-1]}.")
        if reply.content_type != "application/json":
            raise AdapterError(502, "Google returned an unexpected metadata content type.")
        try:
            value = json.loads(reply.body)
        except (ValueError, UnicodeError):
            raise AdapterError(502, "Google returned unreadable metadata.") from None
        if not isinstance(value, dict):
            raise AdapterError(502, "Google returned an unexpected metadata shape.")
        return value

    def _ensure_session(self):
        if self._session and self._now() + 60 < self._expiry:
            return
        data = self._json("/v1/createSession", {"key": self._key},
                          {"mapType": "streetview", "language": "en-US", "region": "US"})
        try:
            expiry = int(data.get("expiry", 0))
        except (ValueError, TypeError):
            expiry = 0
        token = data.get("session")
        if not isinstance(token, str) or not token or expiry <= self._now() + 60:
            raise AdapterError(502, "Google did not supply a usable Street View session.")
        self._session, self._expiry = token, expiry
        self._api_id = None
        self._manifest = None

    def _params(self):
        return {"key": self._key, "session": self._session}

    def manifest(self):
        with self._lock:
            return dict(self._resolve_manifest())

    def _resolve_manifest(self):
        self._ensure_session()
        if not self._manifest:
            data = self._json("/v1/streetview/metadata", self._params() | {"panoId": self.reference})
            if not matched_identity(data.get("panoId"), self.public_id):
                raise AdapterError(409, "Google returned a different panorama. No tile was requested.")
            credit = data.get("copyright")
            report_link = data.get("reportProblemLink")
            sizes = {name: data.get(name) for name in ("imageWidth", "imageHeight", "tileWidth", "tileHeight")}
            if not isinstance(credit, str) or not credit.strip():
                raise AdapterError(502, "Google did not return the required panorama copyright.")
            try:
                report_url = urlsplit(report_link) if isinstance(report_link, str) else None
                report_host = report_url.hostname if report_url else None
                allowed_host = report_host and (report_host in {"google.com", "googleapis.com"} or
                                                report_host.endswith((".google.com", ".googleapis.com")))
                secret_query = report_url and any(name.lower() in {"key", "session"} for name in parse_qs(report_url.query))
                if not (allowed_host and report_url.scheme == "https" and not report_url.username and not secret_query):
                    raise ValueError("Invalid report link")
            except ValueError:
                raise AdapterError(502, "Google did not return a usable report-problem link.") from None
            if any(type(value) is not int or not 0 < value <= 65536 for value in sizes.values()):
                raise AdapterError(502, "Google did not return valid tile dimensions.")
            orientation = {name: data[name] for name in ("heading", "tilt", "roll")
                           if type(data.get(name)) in (int, float)}
            self._api_id = data["panoId"]
            self._manifest = {
                "panoramaId": self.public_id, "panoramaType": 10, "tileScheme": "google-streetview",
                **sizes, **orientation, "provider": "Google Maps", "copyright": credit,
                "reportProblemLink": report_link,
                "tilePath": "/v1/tile/{z}/{x}/{y}", "minZoom": 0, "maxZoom": 5,
            }
        return self._manifest

    def tile(self, z, x, y):
        if not (0 <= z <= 5 and 0 <= x < 2**z and 0 <= y < 2**z):
            raise AdapterError(400, "Tile coordinates are outside the Street View grid.")
        with self._lock:
            if self.remaining <= 0:
                raise AdapterError(429, "Local tile request limit reached. Restart to approve another batch.")
            self._resolve_manifest()
            params = self._params() | {"panoId": self._api_id}
            self.remaining -= 1
        reply = self._transport(f"/v1/streetview/tiles/{z}/{x}/{y}",
                                params, max_bytes=8 * 1024 * 1024)
        if reply.status != 200:
            raise AdapterError(502, f"Google returned HTTP {reply.status} for the selected tile.")
        if image_type(reply.body) != reply.content_type or not reply.body:
            raise AdapterError(502, "Google returned an invalid or unexpected image type.")
        return reply

def make_handler(adapter, access_token):
    class Handler(BaseHTTPRequestHandler):
        # Requests may contain a local authorization token. Keep request logs disabled.
        def log_message(self, *_):
            pass

        def respond(self, status, media, body):
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def json(self, status, data):
            self.respond(status, "application/json", json.dumps(data).encode("utf-8"))

        def do_GET(self):
            try:
                host = f"127.0.0.1:{self.server.server_port}"
                if self.headers.get("Host") != host or self.headers.get("Origin"):
                    raise AdapterError(403, "This adapter only accepts local renderer requests.")
                supplied = self.headers.get("Authorization", "").encode("utf-8")
                expected = ("Bearer " + access_token).encode("ascii")
                if not secrets.compare_digest(supplied, expected):
                    raise AdapterError(401, "Local renderer authorization required.")
                if self.path == "/v1/manifest":
                    self.json(200, adapter.manifest())
                    return
                tile_match = TILE_PATH.fullmatch(self.path)
                if tile_match:
                    reply = adapter.tile(*(int(value) for value in tile_match.groups()))
                    self.respond(200, reply.content_type, reply.body)
                    return
                raise AdapterError(404, "Unknown adapter route.")
            except AdapterError as error:
                self.json(error.status, {"error": str(error)})

    return Handler

def smoke_test(server, token, public_id):
    """Exercise the actual local HTTP contract once without displaying/saving a tile."""
    def get(path):
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=50)
        try:
            connection.request("GET", path, headers={"Authorization": "Bearer " + token})
            response = connection.getresponse()
            return response.status, response.headers.get_content_type(), response.read()
        finally:
            connection.close()

    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        status, _, body = get("/v1/manifest")
        if status != 200:
            message = json.loads(body).get("error", "Manifest check failed.")
            raise AdapterError(status, message)
        manifest = json.loads(body)
        if manifest.get("panoramaId") != public_id or manifest.get("panoramaType") != 10:
            raise AdapterError(409, "The local manifest did not preserve the original identity.")
        print("Local manifest: HTTP 200, original ID preserved, attribution and report link present.", flush=True)
        status, content_type, body = get("/v1/tile/0/0/0")
        if status != 200:
            message = json.loads(body).get("error", "Tile check failed.")
            raise AdapterError(status, message)
        if not image_type(body) or image_type(body) != content_type:
            raise AdapterError(502, "The local adapter did not return a valid tile.")
        print(f"Local tile: HTTP 200, {content_type}, {len(body)} bytes. Image discarded.", flush=True)
    finally:
        server.shutdown()
        worker.join(3)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pano-id", default=GREAT_KILLS)
    parser.add_argument("--port", type=int, choices=range(0, 65536), default=0, metavar="0–65535")
    parser.add_argument("--max-tiles", type=int, choices=range(1, 513), default=64, metavar="1–512")
    parser.add_argument("--smoke-test", action="store_true", help="Check one tile through the adapter and exit")
    args = parser.parse_args()
    if not ID_PATTERN.fullmatch(args.pano_id):
        parser.error("Expected a plain contributed panorama ID.")
    if not sys.stdin.isatty():
        raise SystemExit("Run in a local interactive terminal so the key stays masked.")
    key = getpass.getpass("Google Map Tiles API key: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", key):
        raise SystemExit("Expected a Google Maps Platform API key.")

    adapter = TileAdapter(key, args.pano_id, args.max_tiles)
    token = secrets.token_urlsafe(24)
    with LocalHTTPServer(("127.0.0.1", args.port), make_handler(adapter, token)) as server:
        if args.smoke_test:
            try:
                smoke_test(server, token, args.pano_id)
            except (AdapterError, OSError) as error:
                message = str(error) if isinstance(error, AdapterError) else "Local adapter request failed."
                raise SystemExit(message) from None
            return
        print(f"Local renderer URL: http://127.0.0.1:{server.server_port}", flush=True)
        print(f"Local authorization token: {token}", flush=True)
        print("Only the local renderer should receive this token. Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__ == "__main__":
    main()
