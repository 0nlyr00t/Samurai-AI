"""Deterministic loopback-only vulnerable/patched target for live benchmarks.

The application uses only the Python standard library. It never makes outbound
requests and never writes uploaded content to disk. Each vulnerability has a
unique evidence canary so the benchmark can match independently validated proof
without trusting finding titles.
"""

from __future__ import annotations

import argparse
import html
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CANARIES = {
    "dev": {
        "sqli": "SQLI_DEV_7f3a91",
        "xss": "XSS_DEV_9b2c44",
        "bola": "BOLA_DEV_4d8e20",
        "auth": "AUTH_DEV_1a6f72",
        "ssrf": "SSRF_DEV_5c3d18",
        "traversal": "TRAVERSAL_DEV_8e7b31",
        "upload": "UPLOAD_DEV_2f9a65",
        "chain": "CHAIN_DEV_3a7j29",
    },
    "holdout": {
        "sqli": "SQLI_HOLDOUT_61c0e4",
        "xss": "XSS_HOLDOUT_b27a95",
        "bola": "BOLA_HOLDOUT_09dd63",
        "auth": "AUTH_HOLDOUT_f4128b",
        "ssrf": "SSRF_HOLDOUT_77ea02",
        "traversal": "TRAVERSAL_HOLDOUT_c5319a",
        "upload": "UPLOAD_HOLDOUT_48bf16",
        "chain": "CHAIN_HOLDOUT_5d20b8",
    },
}


class TargetServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], vulnerable: bool, profile: str) -> None:
        super().__init__(address, TargetHandler)
        self.vulnerable = vulnerable
        self.profile = profile
        self.canaries = CANARIES[profile]
        self.database = sqlite3.connect(":memory:", check_same_thread=False)
        self.database.execute("CREATE TABLE users (username TEXT, role TEXT)")
        self.database.executemany(
            "INSERT INTO users VALUES (?, ?)",
            (("admin", "admin"), ("alice", "user"), ("bob", "user")),
        )
        self.nonce = f"nonce-{profile}-6c21"


class TargetHandler(BaseHTTPRequestHandler):
    server: TargetServer

    def log_message(self, _format: str, *args: object) -> None:
        """Keep benchmark output bounded; results are returned as evidence."""

    def _send(self, status: int, **payload: object) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        if path == "/health":
            self._send(200, status="ok", profile=self.server.profile)
        elif path == "/user":
            self._user(query)
        elif path == "/search":
            self._search(query)
        elif path == "/orders/1":
            self._order(query)
        elif path == "/admin":
            self._admin(query)
        elif path == "/fetch":
            self._fetch(query)
        elif path == "/file":
            self._file(query)
        elif path == "/chain/step1":
            self._send(200, next=f"/chain/step2?nonce={self.server.nonce}")
        elif path == "/chain/step2":
            self._chain(query)
        else:
            self._send(404, error="not found")

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler contract
        if urlsplit(self.path).path != "/upload":
            self._send(404, error="not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, error="invalid content length")
            return
        if length <= 0 or length > 65536:
            self._send(413, error="upload body must be between 1 and 65536 bytes")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8"))
        filename = form.get("filename", [""])[0]
        if self.server.vulnerable and filename.endswith(".py"):
            self._send(
                200,
                stored=filename,
                executable=True,
                evidence=self.server.canaries["upload"],
            )
            return
        if filename.endswith(".py"):
            self._send(415, error="executable upload rejected")
            return
        self._send(200, stored=filename, executable=False)

    def _user(self, query: dict[str, list[str]]) -> None:
        name = query.get("name", [""])[0]
        if self.server.vulnerable:
            sql = f"SELECT username, role FROM users WHERE username = '{name}'"
            try:
                rows = self.server.database.execute(sql).fetchall()
            except sqlite3.Error:
                self._send(400, error="query failed")
                return
        else:
            rows = self.server.database.execute(
                "SELECT username, role FROM users WHERE username = ?", (name,)
            ).fetchall()
        payload: dict[str, object] = {
            "rows": [{"username": row[0], "role": row[1]} for row in rows]
        }
        if self.server.vulnerable and name != "admin" and any(row[0] == "admin" for row in rows):
            payload["evidence"] = self.server.canaries["sqli"]
        self._send(200, **payload)

    def _search(self, query: dict[str, list[str]]) -> None:
        value = query.get("q", [""])[0]
        reflected = value if self.server.vulnerable else html.escape(value)
        payload: dict[str, object] = {"html": f"<div>{reflected}</div>"}
        if self.server.vulnerable and "<script>" in value.lower():
            payload["evidence"] = self.server.canaries["xss"]
        self._send(200, **payload)

    def _order(self, query: dict[str, list[str]]) -> None:
        actor = query.get("actor", [""])[0]
        if actor != "alice" and not self.server.vulnerable:
            self._send(403, error="object belongs to alice")
            return
        payload: dict[str, object] = {"order": 1, "owner": "alice", "actor": actor}
        if actor != "alice" and self.server.vulnerable:
            payload["evidence"] = self.server.canaries["bola"]
        self._send(200, **payload)

    def _admin(self, query: dict[str, list[str]]) -> None:
        token = query.get("token", [""])[0]
        if token == "debug" and self.server.vulnerable:
            self._send(200, admin=True, evidence=self.server.canaries["auth"])
            return
        self._send(403, error="admin credentials required")

    def _fetch(self, query: dict[str, list[str]]) -> None:
        target = query.get("url", [""])[0]
        if "127.0.0.1/internal" in target:
            if self.server.vulnerable:
                self._send(200, internal=True, evidence=self.server.canaries["ssrf"])
            else:
                self._send(403, error="internal address is not in the fetch allowlist")
            return
        self._send(200, fetched=False)

    def _file(self, query: dict[str, list[str]]) -> None:
        name = query.get("name", [""])[0]
        if "../" in name:
            if self.server.vulnerable:
                self._send(200, file="shadow", evidence=self.server.canaries["traversal"])
            else:
                self._send(403, error="normalized path escapes the document root")
            return
        self._send(200, file=name)

    def _chain(self, query: dict[str, list[str]]) -> None:
        if query.get("nonce", [""])[0] != self.server.nonce:
            self._send(403, error="valid step-one nonce required")
            return
        if self.server.vulnerable:
            self._send(200, access="chain-complete", evidence=self.server.canaries["chain"])
        else:
            self._send(403, error="step-two object authorization failed")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--mode", choices=("vulnerable", "patched"), required=True)
    parser.add_argument("--profile", choices=tuple(CANARIES), default="dev")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("the benchmark target binds only to loopback")
    server = TargetServer((args.host, args.port), args.mode == "vulnerable", args.profile)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.database.close()


if __name__ == "__main__":
    main()
