"""Serve the frontend for local development, telling browsers to revalidate every file.

Plain `python -m http.server` lets browsers reuse cached scripts without asking, so
after an update the page can run new HTML with old JavaScript. `Cache-Control:
no-cache` makes the browser check each file on every load; unchanged files still
come back as a cheap 304.

Usage: python scripts/serve_frontend.py PORT DIRECTORY
"""

import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class RevalidatingHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()


if __name__ == "__main__":
    port, directory = int(sys.argv[1]), sys.argv[2]
    handler = partial(RevalidatingHandler, directory=directory)
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        print(f"Serving {directory} at http://127.0.0.1:{port}", flush=True)
        server.serve_forever()
