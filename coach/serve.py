"""Coach Woogles local server: serves coach/ and appends answers to data/coach-log.jsonl.

    python3 coach/serve.py   ->  http://localhost:8765
"""
import json, http.server, functools
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE.parent / "data" / "coach-log.jsonl"
# The Woogles dog is Woogles' artwork: read it from the sibling liwords clone, never commit it.
DOG = HERE.parent.parent / "liwords" / "liwords-ui" / "src" / "assets" / "woogles.png"

class H(http.server.SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/log":
            return self.send_error(404)
        rec = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        rec["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        LOG.parent.mkdir(exist_ok=True)
        with LOG.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        self.send_response(204); self.end_headers()

    def do_GET(self):
        if self.path == "/log":
            body = LOG.read_bytes() if LOG.exists() else b""
            self.send_response(200); self.send_header("Content-Type", "text/plain")
            self.end_headers(); self.wfile.write(body); return
        if self.path == "/woogles.png":
            if not DOG.exists():
                return self.send_error(404)
            self.send_response(200); self.send_header("Content-Type", "image/png")
            self.end_headers(); self.wfile.write(DOG.read_bytes()); return
        super().do_GET()

http.server.ThreadingHTTPServer(("127.0.0.1", 8765),
    functools.partial(H, directory=str(HERE))).serve_forever()
