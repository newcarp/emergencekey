#!/usr/bin/env python3
"""Serve EmergenceKey over HTTPS (self-signed).
HTTP cert-install port is mainly for iPhone/iPad profile download.

Copy .env.example → .env and set HOST (and optional EXTRA_SANS).
"""
from __future__ import annotations

import html
import http.server
import ipaddress
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CERT_DIR = ROOT / ".certs"
CERT = CERT_DIR / "cert.pem"
KEY = CERT_DIR / "key.pem"
SANS_STAMP = CERT_DIR / "sans.txt"

# The only paths the HTTPS server answers. Everything else in this folder
# (.git, .env, .certs, backups) stays private.
PAGE_PATHS = {"/", "/index.html"}
RENEW_BEFORE_S = 30 * 24 * 3600
SOCKET_TIMEOUT_S = 15  # TLS handshake, and any later silence


def die(msg: str) -> None:
    sys.exit(f"serve.py: {msg}")


def load_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip()
        quoted = re.match(r"""(["'])(.*?)\1\s*(?:#.*)?$""", val)
        # Unquoted: a "#" at the start or after a space begins a comment.
        val = quoted.group(2) if quoted else re.sub(r"(^|\s)#.*$", "", val)
        out[key.strip()] = val.strip()
    return out


def is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return "%" not in value  # a scoped fe80::1%eth0 cannot go in a cert
    except ValueError:
        return False


def is_hostname(value: str) -> bool:
    return bool(re.fullmatch(r"(\*\.)?[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?", value))


def host_san(host: str) -> str:
    return f"IP:{host}" if is_ip(host) else f"DNS:{host}"


def build_sans(host: str, extra: str) -> list[str]:
    sans = [host_san(host), "IP:127.0.0.1", "DNS:localhost"]
    for part in extra.split(","):
        item = part.strip()
        if not item:
            continue
        if is_ip(item) or is_hostname(item):
            item = host_san(item)
        else:
            kind, _, value = item.partition(":")
            kind = kind.upper()
            if not ((kind == "IP" and is_ip(value)) or (kind == "DNS" and is_hostname(value))):
                die(f".env: EXTRA_SANS entry {item!r} is not an IP or hostname "
                    "(use IP:1.2.3.4 or DNS:name)")
            item = f"{kind}:{value}"
        if item not in sans:
            sans.append(item)
    return sans


def read_port(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name) or str(default)
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535:
        die(f".env: {name} must be a port number from 1 to 65535, not {raw!r}")
    return int(raw)


def cert_problem(stamp: str) -> str:
    """Why the saved cert cannot be used, or '' if it is fine."""
    if not (CERT.exists() and KEY.exists() and SANS_STAMP.exists()):
        return "no saved certificate"
    if SANS_STAMP.read_text(encoding="utf-8").strip() != stamp:
        return "HOST or EXTRA_SANS changed"
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(CERT), str(KEY))
    except (ssl.SSLError, OSError):
        return "saved certificate is unreadable"
    check = subprocess.run(
        ["openssl", "x509", "-in", str(CERT), "-noout", "-checkend", str(RENEW_BEFORE_S)],
        capture_output=True,
    )
    return "certificate expired or expires within 30 days" if check.returncode else ""


def ensure_cert(sans: list[str]) -> None:
    stamp = ",".join(sans)
    try:
        why = cert_problem(stamp)
        if not why:
            return
        replacing = CERT.exists()
        CERT_DIR.mkdir(exist_ok=True)
        # Build in a private temp dir so a failed run leaves the old pair alone.
        with tempfile.TemporaryDirectory(dir=CERT_DIR) as tmp:
            new_key, new_cert = Path(tmp) / "key.pem", Path(tmp) / "cert.pem"
            made = subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
                    "-days", "365", "-nodes",
                    "-keyout", str(new_key), "-out", str(new_cert),
                    "-subj", "/CN=EmergenceKey",
                    "-addext", "subjectAltName=" + stamp,
                ],
                capture_output=True, text=True,
            )
            if made.returncode:
                lines = made.stderr.strip().splitlines() or ["unknown error"]
                die(f"openssl could not make a certificate: {lines[-1]}")
            new_key.chmod(0o600)
            os.replace(new_key, KEY)
            os.replace(new_cert, CERT)
        SANS_STAMP.write_text(stamp + "\n", encoding="utf-8")
    except FileNotFoundError as err:
        if err.filename != "openssl":
            raise
        die("openssl not found; install it and try again")
    print(f"cert   new certificate made ({why})")
    if replacing:
        print("cert   iPhone / iPad: install and trust the new one, the old one no longer works")


class Server(http.server.ThreadingHTTPServer):
    def __init__(self, port: int, handler, ipv6: bool, ctx: ssl.SSLContext | None = None):
        self.address_family = socket.AF_INET6 if ipv6 else socket.AF_INET
        self.ctx = ctx
        super().__init__(("::" if ipv6 else "0.0.0.0", port), handler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:  # answer IPv4 as well
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    # Runs in the connection's own thread, so a client that stalls in the TLS
    # handshake holds up nobody else and is dropped after the timeout.
    def finish_request(self, request, client_address):
        conn = request
        try:
            request.settimeout(SOCKET_TIMEOUT_S)
            if self.ctx:
                conn = self.ctx.wrap_socket(request, server_side=True)
            super().finish_request(conn, client_address)
        except (ssl.SSLError, TimeoutError, ConnectionError):
            pass  # silent, impatient, or not speaking TLS
        finally:
            if conn is not request:
                self.shutdown_request(conn)


class AppHandler(http.server.SimpleHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT_S

    def log_message(self, fmt, *args):
        print("[https] " + (fmt % args))

    def send_head(self):  # GET and HEAD both come through here
        if self.path.split("?", 1)[0] not in PAGE_PATHS:
            self.send_error(404)
            return None
        return super().send_head()

    def translate_path(self, path):
        return str(ROOT / "index.html")


def make_install_handler(page_url: str):
    link = html.escape(page_url)

    class InstallHandler(http.server.BaseHTTPRequestHandler):
        timeout = SOCKET_TIMEOUT_S

        def log_message(self, fmt, *args):
            print("[http]  " + (fmt % args))

        def do_GET(self):
            if self.path.split("?", 1)[0] in {"/emergencekey.cer", "/emergencekey.crt", "/cert.pem"}:
                data = CERT.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/x-x509-ca-cert")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            page = f"""<!DOCTYPE html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EmergenceKey cert</title>
<body style="font:16px sans-serif;background:#0b0d10;color:#e8edf5;padding:24px;line-height:1.45">
<h1 style="color:#3dffa8">Then open HTTPS</h1>
<p>iPhone / iPad: tap <a href="/emergencekey.cer" style="color:#6cb6ff">emergencekey.cer</a> → Settings → Profile Downloaded → Install.
Then Settings → General → About → <b>Certificate Trust Settings</b> → enable EmergenceKey.</p>
<p>Android / desktop: skip the cert and open HTTPS below; continue past the warning. The .cer is optional if you want it trusted.</p>
<p>After that open:</p>
<p><a href="{link}" style="color:#3dffa8">{link}</a></p>
</body>"""
            data = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return InstallHandler


def main() -> None:
    env = load_env(ROOT / ".env")
    host = (env.get("HOST") or "127.0.0.1").strip("[]")
    if not (is_ip(host) or is_hostname(host)):
        die(f".env: HOST must be an IP address or hostname, not {host!r}")
    https_port = read_port(env, "HTTPS_PORT", 8000)
    http_port = read_port(env, "HTTP_PORT", 8080)
    if https_port == http_port:
        die(".env: HTTPS_PORT and HTTP_PORT must be different")
    ipv6 = is_ip(host) and ":" in host
    url_host = f"[{host}]" if ipv6 else host
    page_url = f"https://{url_host}:{https_port}/"

    ensure_cert(build_sans(host, env.get("EXTRA_SANS", "")))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(CERT), str(KEY))
    try:
        httpd = Server(http_port, make_install_handler(page_url), ipv6)
        httpsd = Server(https_port, AppHandler, ipv6, ctx)
    except OSError as err:
        die(f"cannot listen on ports {http_port} and {https_port}: {err.strerror}")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print(f"HTTPS  {page_url}")
    print(f"cert   http://{url_host}:{http_port}/emergencekey.cer")
    if not (ROOT / ".env").is_file():
        print("tip    copy .env.example → .env and set HOST to your LAN IP")
    httpsd.serve_forever()


if __name__ == "__main__":
    main()
