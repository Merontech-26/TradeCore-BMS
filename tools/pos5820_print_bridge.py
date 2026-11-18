#!/usr/bin/env python3
"""Loopback TSPL/ESC-POS test bridge for local CUPS printer queues."""

from __future__ import annotations

import argparse
import hmac
import json
import math
import secrets
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


MAX_BODY_BYTES = 16_384
MAX_LABEL_WIDTH_MM = 50
MAX_LABEL_HEIGHT_MM = 100


def _finite_mm(value: Any, label: str, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be a number.")
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g} mm.")
    return number


def _valid_ean13(value: str) -> bool:
    if len(value) != 13 or not value.isdigit():
        return False
    digits = [int(char) for char in value]
    check = (10 - sum(digits[i] * (1 if i % 2 == 0 else 3) for i in range(12)) % 10) % 10
    return check == digits[12]


def build_tspl(payload: dict[str, Any]) -> bytes:
    """Create a single TSPL label; requested copy counts are never accepted."""
    width = _finite_mm(payload.get("width_mm"), "Label width", 10, MAX_LABEL_WIDTH_MM)
    height = _finite_mm(payload.get("height_mm"), "Label height", 10, MAX_LABEL_HEIGHT_MM)
    barcode = str(payload.get("barcode") or "").strip()
    if not barcode or len(barcode) > 128:
        raise ValueError("Barcode must contain 1–128 printable ASCII characters.")
    if any(ord(char) < 32 or ord(char) > 126 or char in {'"', "\\"} for char in barcode):
        raise ValueError("This TSPL bridge accepts printable ASCII barcode data without quotes or backslashes.")

    kind = "EAN13" if _valid_ean13(barcode) else "128"
    encoded_barcode = barcode[:12] if kind == "EAN13" else barcode
    bar_height = min(12.0, height - 9.0)
    bar_y = max(6.0, height - bar_height - 3.0)
    available_width = width - 5.0
    if kind == "EAN13":
        estimated_width = 95 * 0.25
    else:
        # Conservative Code 128-B upper estimate at two printer dots per module.
        estimated_width = (11 * len(barcode) + 35) * 0.25
    if estimated_width > available_width:
        raise ValueError("Barcode is too wide for this label at the supported print resolution.")

    clean_name = " ".join(str(payload.get("product_name") or "").split())
    clean_name = clean_name.replace('"', "'").replace("\\", "")
    clean_name = clean_name.encode("ascii", "replace").decode("ascii")[:80]
    width_text = f"{width:g}"
    height_text = f"{height:g}"
    text_x = 2.5 * 8
    text_y = 2.0 * 8
    barcode_x = max(2.0, (width - estimated_width) / 2) * 8
    commands = [
        f"SIZE {width_text} mm,{height_text} mm",
        "GAP 2 mm,0 mm",
        "DIRECTION 1",
        "CLS",
    ]
    if clean_name:
        commands.append(f'TEXT {text_x:.0f},{text_y:.0f},"0",0,1,1,"{clean_name}"')
    commands.extend([
        f'BARCODE {barcode_x:.0f},{bar_y * 8:.0f},"{kind}",{bar_height * 8:.0f},0,0,2,4,"{encoded_barcode}"',
        "PRINT 1,1",
        "",
    ])
    return "\r\n".join(commands).encode("ascii")


def origin_is_allowed(origin: str, allowed_origins: set[str]) -> bool:
    return origin in allowed_origins


def token_is_valid(authorization: str, bridge_token: str) -> bool:
    supplied_token = authorization.removeprefix("Bearer ").strip()
    return hmac.compare_digest(supplied_token, bridge_token)


def build_escpos_test_receipt() -> bytes:
    """Return one fixed, non-user-controlled ESC/POS test receipt."""
    return b"\x1b@\x1ba\x01TradeCore test print\nLocal CUPS bridge\n\n\x1dV\x00"


def submit_raw_tspl(lp_path: str, printer_queue: str, data: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [lp_path, "-d", printer_queue, "-o", "raw"],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
        check=True,
    )


def list_printer_queues(lpstat_path: str | None) -> list[str]:
    """Return locally configured CUPS queues without invoking a shell."""
    if not lpstat_path:
        return []
    try:
        result = subprocess.run(
            [lpstat_path, "-p"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    queues = []
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "printer":
            queue = fields[1]
            if queue not in queues:
                queues.append(queue)
    return queues


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "TradeCorePOS5820Bridge/1.0"

    def _write_json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._write_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _write_cors_headers(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin in self.server.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _origin_allowed(self) -> bool:
        return origin_is_allowed(self.headers.get("Origin", ""), self.server.allowed_origins)

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib HTTP handler API
        if not self._origin_allowed():
            self.send_error(403, "Origin not allowed")
            return
        self.send_response(204)
        self.send_header("Cache-Control", "no-store")
        self._write_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - stdlib HTTP handler API
        if self.path != "/printers":
            self._write_json(404, {"ok": False, "error": "Unknown bridge route."})
            return
        if not self._origin_allowed():
            self._write_json(403, {"ok": False, "error": "This TradeCore origin is not allowed by the local bridge."})
            return
        if not token_is_valid(self.headers.get("Authorization", ""), self.server.bridge_token):
            self._write_json(401, {"ok": False, "error": "Bridge token is missing or incorrect."})
            return

        queues = list_printer_queues(self.server.lpstat_path) or list(self.server.printer_queues)
        if self.server.printer_queue not in queues:
            queues.insert(0, self.server.printer_queue)
        self._write_json(200, {
            "ok": True,
            "printers": queues,
            "default_printer": self.server.printer_queue,
        })

    def do_POST(self) -> None:  # noqa: N802 - stdlib HTTP handler API
        if self.path not in {"/print", "/print-escpos-test"}:
            self._write_json(404, {"error": "Unknown bridge route."})
            return
        if not self._origin_allowed():
            self._write_json(403, {"error": "This TradeCore origin is not allowed by the local bridge."})
            return
        authorization = self.headers.get("Authorization", "")
        if not token_is_valid(authorization, self.server.bridge_token):
            self._write_json(401, {"error": "Bridge token is missing or incorrect."})
            return
        if self.headers.get_content_type() != "application/json":
            self._write_json(415, {"error": "Send application/json."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = MAX_BODY_BYTES + 1
        if length <= 0 or length > MAX_BODY_BYTES:
            self._write_json(413, {"error": "Request size is invalid."})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object.")
            printer_queue = str(payload.get("printer") or self.server.printer_queue).strip()
            allowed_queues = set(list_printer_queues(self.server.lpstat_path) or self.server.printer_queues)
            allowed_queues.add(self.server.printer_queue)
            if printer_queue not in allowed_queues:
                raise ValueError("Selected printer is not an installed CUPS queue.")
            data = build_escpos_test_receipt() if self.path == "/print-escpos-test" else build_tspl(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            self._write_json(400, {"error": str(error)})
            return

        try:
            result = submit_raw_tspl(self.server.lp_path, printer_queue, data)
        except (OSError, subprocess.SubprocessError) as error:
            self._write_json(502, {"error": f"CUPS print queue failed: {error}"})
            return
        queue_result = result.stdout.decode("utf-8", "replace").strip()
        message = ("One ESC/POS test receipt was accepted by the local print queue." if self.path == "/print-escpos-test" else "One TSPL label was accepted by the local print queue.")
        self._write_json(200, {"ok": True, "message": queue_result or message})

    def log_message(self, format: str, *args: Any) -> None:
        # Do not log barcode values, authentication tokens, or request bodies.
        print(f"[{self.log_date_time_string()}] {format % args}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a loopback raw-TSPL printer bridge.")
    parser.add_argument("--printer", required=True, help="CUPS printer queue name (configured for raw TSPL).")
    parser.add_argument(
        "--allow-origin",
        action="append",
        required=True,
        help="Exact TradeCore web origin, such as https://tradecore.merontech.co.tz (repeatable).",
    )
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    lp_path = shutil.which("lp")
    if not lp_path:
        parser.error("The CUPS 'lp' command is required. Install/configure a CUPS raw printer queue first.")
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be between 1024 and 65535.")

    server = ThreadingHTTPServer(("127.0.0.1", args.port), BridgeHandler)
    server.allowed_origins = {origin.rstrip("/") for origin in args.allow_origin}
    server.bridge_token = secrets.token_urlsafe(24)
    server.printer_queue = args.printer
    server.lpstat_path = shutil.which("lpstat")
    server.lp_path = lp_path
    server.printer_queues = list_printer_queues(server.lpstat_path)
    if server.printer_queue not in server.printer_queues:
        server.printer_queues.insert(0, server.printer_queue)
    print("TradeCore local printer bridge listening on http://127.0.0.1:%d" % args.port)
    print("Allowed origins: " + ", ".join(sorted(server.allowed_origins)))
    print("Bridge token (paste once into Barcode Print Studio): " + server.bridge_token)
    print("Stop with Ctrl+C. Only one label is sent for each request.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping POS-5820 bridge.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
