import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

os.environ.pop("CHANGES_S3_BUCKET", None)  # never touch S3 from a test
os.environ.pop("SITE_BUCKET", None)
sys.path.insert(0, str(Path(__file__).parent.parent))

import store  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "changes.db")
    conn = store.connect()
    yield conn
    conn.close()


class Vendor:
    """A small real web server standing in for a vendor's site. It honours ETags like the real ones."""

    def __init__(self):
        self.status, self.body, self.etag, self.modified, self.cut = 200, b"", None, None, False
        vendor = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if (vendor.etag and self.headers.get("If-None-Match") == vendor.etag
                        or vendor.modified and self.headers.get("If-Modified-Since") == vendor.modified):
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(vendor.status)
                if vendor.etag:
                    self.send_header("ETag", vendor.etag)
                if vendor.modified:
                    self.send_header("Last-Modified", vendor.modified)
                self.send_header("Content-Length", str(len(vendor.body)))
                self.end_headers()
                try:
                    self.wfile.write(vendor.body[:len(vendor.body) // 2] if vendor.cut else vendor.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the poller stopped reading, as it should for a huge answer

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/"
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()

    def serve(self, body, etag=None, status=200, modified=None, cut=False):
        self.body = body.encode() if isinstance(body, str) else body
        self.etag, self.status, self.modified, self.cut = etag, status, modified, cut


@pytest.fixture
def vendor():
    v = Vendor()
    yield v
    v.http.shutdown()
    v.http.server_close()
