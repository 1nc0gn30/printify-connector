"""
HTTP & REST API Server for Printify Connector
Port 8115 — Zero external runtime dependencies (100% Python Standard Library)
Provides REST endpoints and serves dark-glassmorphic frontend.
"""

import json
import os
import sys
from http import HTTPStatus
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

from .artwork_auditor import audit_artwork_dimensions
from .catalog import (
    BLUEPRINTS,
    PRINT_PROVIDERS,
    get_blueprint,
    get_provider,
    list_blueprints,
    list_providers,
)
from . import __version__
from .margin_engine import calculate_multi_channel_margins, calculate_shipping_rates

_TRUSTED_HOSTS = ("127.0.0.1", "localhost", "::1")
_MAX_BODY_BYTES = 1_048_576  # 1 MiB cap on JSON request bodies.


class _BadRequest(Exception):
    """Malformed request (bad Content-Length or JSON body) → HTTP 400."""


class _BodyTooLarge(Exception):
    """Oversized request body → HTTP 413."""


def _is_trusted_host(value) -> bool:
    """True only for loopback Host headers (DNS-rebinding guard)."""
    if not value:
        return False
    import ipaddress as _ip
    host = str(value).split("@")[-1].split(",")[0].strip()
    if host.startswith("["):
        hostname = host[1:].split("]")[0]
    else:
        try:
            return _ip.ip_address(host).is_loopback
        except ValueError:
            hostname = host.split(":")[0].strip().lower()
    return hostname in _TRUSTED_HOSTS


def _parse_float(value, default, minimum=None, maximum=None, name="parameter"):
    """Bounded float parsing (raises _BadRequest on garbage)."""
    if value is None or value == "":
        return default
    try:
        number = float(value)
    except (ValueError, TypeError):
        raise _BadRequest(f"Invalid {name}: must be a number")
    if minimum is not None:
        number = max(number, minimum)
    if maximum is not None:
        number = min(number, maximum)
    return number


def _parse_int(value, default, minimum=None, maximum=None, name="parameter"):
    """Bounded int parsing (raises _BadRequest on garbage)."""
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise _BadRequest(f"Invalid {name}: must be an integer")
    if minimum is not None:
        number = max(number, minimum)
    if maximum is not None:
        number = min(number, maximum)
    return number


def _is_local_origin(origin) -> bool:
    """Browser Origin check. No Origin header = non-browser client (CLI/agent): allowed.
    Otherwise only http(s)://localhost / 127.0.0.1 / [::1] pages may call this API, so a
    random website can't drive the local server from the user's browser (CSRF)."""
    if not origin:
        return True
    from urllib.parse import urlparse
    try:
        u = urlparse(origin)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and u.hostname in ("localhost", "127.0.0.1", "::1")


def _cors_origin(handler) -> str:
    origin = handler.headers.get("Origin")
    return origin if origin and _is_local_origin(origin) else "http://127.0.0.1"



class PrintifyRequestHandler(SimpleHTTPRequestHandler):
    """Handles static files from public/ and JSON API endpoints."""

    server_version = "Printify"
    sys_version = ""

    def __init__(self, *args, **kwargs):
        # Set directory to the package public folder
        public_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "public"
        )
        super().__init__(*args, directory=public_dir, **kwargs)

    def _deny_non_loopback_host(self) -> bool:
        """Reject DNS-rebinding style Host headers with 403. True when denied."""
        if not _is_trusted_host(self.headers.get("Host", "")):
            self._send_json({"error": "Forbidden: non-loopback Host header"}, status=HTTPStatus.FORBIDDEN)
            return True
        return False

    def _send_security_headers(self) -> None:
        """Loopback-hardened security headers on every response.

        No X-Frame-Options on purpose: it cannot express an allowlist and
        SAMEORIGIN would break the first-party Studio embed on :3000. The
        CSP frame-ancestors allowlist below is the enforced policy.
        """
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        # NOTE: script/style 'unsafe-inline' covers this page's own first-party
        # init script + presentational attributes (audited: no eval, no remote
        # code, no external fetches — all scripts same-origin). Google Fonts
        # allowlisted for the JetBrains Mono / Space Grotesk webfonts.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "img-src 'self' data: blob:; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "connect-src 'self' http://127.0.0.1:* http://localhost:*; "
            "frame-ancestors 'self' http://127.0.0.1:3000 http://localhost:3000 http://127.0.0.1:* http://localhost:*; "
            "base-uri 'self'; "
            "object-src 'none'",
        )

    def end_headers(self) -> None:
        self._send_security_headers()
        super().end_headers()

    def _read_json_body(self):
        """Read and parse JSON request body (1 MiB cap; errors raise)."""
        raw_len = (self.headers.get("Content-Length", "0") or "0").split(",")[0].strip()
        try:
            content_len = int(raw_len) if raw_len else 0
        except ValueError:
            raise _BadRequest("Invalid Content-Length")
        if content_len < 0:
            raise _BadRequest("Invalid Content-Length")
        if content_len > _MAX_BODY_BYTES:
            raise _BodyTooLarge("Payload Too Large")
        if content_len == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(content_len).decode("utf-8", errors="replace"))
        except json.JSONDecodeError as e:
            raise _BadRequest(f"Invalid JSON payload: {e}")
        return data if isinstance(data, dict) else {}

    def _send_json(self, data, status=HTTPStatus.OK):
        """Serialize and send JSON response with standard CORS headers."""
        payload = json.dumps(data, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", _cors_origin(self))
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self):
        """Handle CORS pre-flight requests."""
        if self._deny_non_loopback_host():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", _cors_origin(self))
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        """Handle GET requests for static assets and API queries."""
        if self._deny_non_loopback_host():
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)

        # Health & Status
        if path in ("/health", "/api/health"):
            return self._send_json({
                "status": "healthy",
                "service": "printify-connector",
                "version": __version__,
                "port": self.server.server_address[1],
                "apiConfigured": bool(os.environ.get("PRINTIFY_API_TOKEN")),
                "engine": "Python Standard Library (Zero External Dependencies)",
                "creator": "1nc0gn30 (@1nc0gn30)"
            })

        if path == "/api/stats":
            return self._send_json({
                "service": "printify-connector",
                "status": "online",
                "port": self.server.server_address[1],
                "blueprintsCount": len(BLUEPRINTS),
                "providersCount": len(PRINT_PROVIDERS),
                "premiumDiscountPct": 20.0,
                "supportedChannels": ["Etsy", "Shopify", "Direct Web3"],
                "creator": "1nc0gn30 (@1nc0gn30)"
            })

        # Blueprints Catalog
        if path == "/api/blueprints":
            category = query.get("category", [None])[0]
            items = list_blueprints(category)
            return self._send_json({
                "success": True,
                "count": len(items),
                "blueprints": items
            })

        # Single Blueprint Detail
        if path.startswith("/api/blueprints/"):
            bp_id = path.split("/")[-1]
            bp = get_blueprint(bp_id)
            if bp:
                return self._send_json({"success": True, "blueprint": bp})
            return self._send_json({"error": f"Blueprint '{bp_id}' not found"}, status=HTTPStatus.NOT_FOUND)

        # Print Providers Catalog
        if path == "/api/providers":
            country = query.get("country", [None])[0]
            providers = list_providers(country)
            return self._send_json({
                "success": True,
                "count": len(providers),
                "providers": providers
            })

        # Single Provider Detail
        if path.startswith("/api/providers/"):
            provider_id = path.split("/")[-1]
            prov = get_provider(provider_id)
            if prov:
                return self._send_json({"success": True, "provider": prov})
            return self._send_json({"error": f"Provider '{provider_id}' not found"}, status=HTTPStatus.NOT_FOUND)

        # Fallback to serving static files from public/
        return super().do_GET()

    def do_POST(self):
        """Handle POST calculation and auditing requests."""
        if self._deny_non_loopback_host():
            return
        if not _is_local_origin(self.headers.get("Origin")):
            _body = b'{"error": "cross-origin request blocked"}'
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(_body)))
            self.end_headers()
            self.wfile.write(_body)
            return
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        # Read JSON body safely (1 MiB cap; errors raise)
        try:
            body = self._read_json_body()
        except _BodyTooLarge as e:
            return self._send_json({"error": str(e)}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        except _BadRequest as e:
            return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)

        # Margin Calculation
        if path == "/api/margins":
            try:
                bp_id = body.get("blueprintId", "bella_canvas_3001")
                retail_price = _parse_float(body.get("retailPrice", 28.00), 28.00, 0, 1e9, "retailPrice")
                shipping_charged = _parse_float(body.get("shippingCharged", 4.99), 4.99, 0, 1e9, "shippingCharged")
                is_premium = bool(body.get("hasPrintifyPremium", False))
                target_margin = _parse_float(body.get("targetMarginPct", 40.0), 40.0, 0, 100, "targetMarginPct")
            except _BadRequest as e:
                return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)

            try:
                res = calculate_multi_channel_margins(
                    blueprint_id=bp_id,
                    retail_price=retail_price,
                    shipping_charged=shipping_charged,
                    has_printify_premium=is_premium,
                    target_margin_pct=target_margin
                )
            except ValueError as e:
                return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
            return self._send_json({"success": True, "calculation": res})

        # Artwork DPI & Dimension Auditor
        if path == "/api/audit":
            try:
                bp_id = body.get("blueprintId", "bella_canvas_3001")
                width_px = _parse_int(body.get("widthPx", 4500), 4500, 1, 30000, "widthPx")
                height_px = _parse_int(body.get("heightPx", 5100), 5100, 1, 30000, "heightPx")
                file_name = body.get("fileName", "design.png")
                file_size_bytes = _parse_int(body.get("fileSizeBytes", 4 * 1024 * 1024), 4 * 1024 * 1024, 0, 1_000_000_000, "fileSizeBytes")
            except _BadRequest as e:
                return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)

            try:
                audit = audit_artwork_dimensions(
                    blueprint_id=bp_id,
                    width_px=width_px,
                    height_px=height_px,
                    file_name=file_name,
                    file_size_bytes=file_size_bytes
                )
            except ValueError as e:
                return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
            return self._send_json({"success": True, "audit": audit})

        # Shipping Rates
        if path == "/api/shipping":
            bp_id = body.get("blueprintId", "bella_canvas_3001")
            destination = body.get("destination", "US")
            is_express = bool(body.get("isExpress", False))

            try:
                rates = calculate_shipping_rates(bp_id, destination, is_express)
            except ValueError as e:
                return self._send_json({"error": str(e)}, status=HTTPStatus.BAD_REQUEST)
            return self._send_json({"success": True, "shipping": rates})

        # Generate Printify Order / Product Creation Payload
        if path == "/api/create-payload":
            bp_id = body.get("blueprintId", "bella_canvas_3001")
            provider_id = body.get("printProviderId", "monster_digital")
            title = body.get("title", "Sovereign Archetype Graphic Tee")
            description = body.get("description", "Premium print-on-demand garment manufactured with eco-friendly water-based inks.")
            tags = body.get("tags", ["graphic tee", "minimalist", "vintage"])
            image_url = body.get("imageUrl", "https://example.com/artwork.png")

            bp = get_blueprint(bp_id)
            if not bp:
                return self._send_json({"error": f"Unknown blueprint: {bp_id}"}, status=HTTPStatus.NOT_FOUND)

            payload = {
                "title": title,
                "description": description,
                "blueprint_id": bp.get("id"),
                "print_provider_id": provider_id,
                "variants": [
                    {
                        "id": f"{bp.get('id')}_s_black",
                        "price": 2800,  # in cents
                        "is_enabled": True
                    },
                    {
                        "id": f"{bp.get('id')}_m_black",
                        "price": 2800,
                        "is_enabled": True
                    },
                    {
                        "id": f"{bp.get('id')}_l_black",
                        "price": 2800,
                        "is_enabled": True
                    },
                    {
                        "id": f"{bp.get('id')}_xl_black",
                        "price": 2800,
                        "is_enabled": True
                    }
                ],
                "print_areas": [
                    {
                        "variant_ids": [f"{bp.get('id')}_s_black", f"{bp.get('id')}_m_black", f"{bp.get('id')}_l_black", f"{bp.get('id')}_xl_black"],
                        "placeholders": [
                            {
                                "position": "front",
                                "images": [
                                    {
                                        "id": "upload_placeholder_id",
                                        "x": 0.5,
                                        "y": 0.5,
                                        "scale": 1.0,
                                        "angle": 0,
                                        "src": image_url
                                    }
                                ]
                            }
                        ]
                    }
                ],
                "tags": tags
            }
            return self._send_json({"success": True, "printify_payload": payload})

        return self._send_json({"error": f"Path not found: {path}"}, status=HTTPStatus.NOT_FOUND)


def run_server(port=8115, host="127.0.0.1"):
    """Start the Printify Connector HTTP daemon."""
    server_address = (host, port)
    httpd = HTTPServer(server_address, PrintifyRequestHandler)
    print(f"Printify Connector listening on http://{host}:{httpd.server_address[1]}")
    print(f"   • Endpoints: /api/stats, /api/blueprints, /api/providers, /api/margins, /api/audit")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[!] Shutting down Printify Connector server gracefully...")
        httpd.server_close()
