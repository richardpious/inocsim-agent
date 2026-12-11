"""Minimal fallback HTTP server that serves maintenance.html on port 10000 when run.sh stops."""

import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "maintenance.html")
FALLBACK_HTML = (
    b"<!doctype html><html><body><h1>Page Down Temporarily</h1>"
    b"<p>The server is currently stopped. Please try again shortly.</p></body></html>"
)


def load_html() -> bytes:
    """Load the maintenance HTML payload from disk with a minimal fallback."""
    try:
        with open(HTML_PATH, "rb") as f:
            return f.read()
    except OSError:
        return FALLBACK_HTML


class MaintenanceHandler(BaseHTTPRequestHandler):
    """Serve the temporary downtime page with HTTP 503 for all incoming requests."""

    def _send_maintenance(self, send_body: bool = True) -> None:
        body = load_html()
        self.send_response(503)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Retry-After", "30")
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        self._send_maintenance(send_body=True)

    def do_HEAD(self) -> None:
        self._send_maintenance(send_body=False)

    def do_POST(self) -> None:
        self._send_maintenance(send_body=True)

    def log_message(self, format: str, *args) -> None:
        return


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 10000))
    # Detach from controlling terminal/session signals so the page stays up after run.sh exits.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    server = ReusableThreadingHTTPServer(("0.0.0.0", port), MaintenanceHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

