"""Loopback npm registry for exercising the actual CLI without GitHub or Sigstore."""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from threading import Thread
from urllib.parse import unquote, urlsplit


class Registry(HTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}/"
        self.packages = {}
        self.trust = {}
        self.fail_deprecate = False
        self.writes = []
        self.published = []
        self.hidden = {}
        self.lag = 0
        self.conflict = False
        self.duplicate_status = 403
        self.early_wrapper = False
        self.challenge = False
        self.thread = Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def server_close(self):
        self.shutdown()
        self.thread.join()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", "OTP")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @property
    def key(self):
        return unquote(urlsplit(self.path).path).lstrip("/")

    def body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_GET(self):
        key = self.key
        if key == "-/whoami":
            return self.respond({"username": "fixture"})
        if key == "done":
            self.server.challenge = False
            return self.respond({"token": "fixture"})
        if key.endswith("/trust") and self.server.challenge:
            return self.respond({"authUrl": self.server.url + "auth", "doneUrl": self.server.url + "done"}, 401)
        if key.endswith("/trust"):
            return self.respond(self.server.trust.get(key, []))
        if key.endswith("/dist-tags"):
            name = key.removeprefix("-/package/").removesuffix("/dist-tags")
            if name not in self.server.packages:
                return self.respond({"error": "not found"}, 404)
            return self.respond(self.server.packages[name]["dist-tags"])
        if key in self.server.packages:
            if self.server.hidden.get(key):
                self.server.hidden[key] -= 1
                return self.respond({"error": "not found"}, 404)
            return self.respond(self.server.packages[key])
        self.respond({"error": "not found"}, 404)

    def do_POST(self):
        if not self.key.endswith("/trust"):
            return self.respond({}, 404)
        self.server.trust[self.key] = [{**entry, "id": "local"} for entry in self.body()]
        self.server.writes.append("trust")
        self.respond({})

    def do_PUT(self):
        body = self.body()
        if "?" in self.path or "_attachments" not in body:
            if self.server.fail_deprecate:
                self.server.fail_deprecate = False
                return self.respond({"error": "injected failure"}, 403)
            self.server.packages[self.key]["versions"] = body["versions"]
            self.server.writes.append("deprecate")
        else:
            doc = self.server.packages.setdefault(self.key, {
                "name": self.key, "_id": self.key, "_rev": "1", "time": {}, "versions": {}, "dist-tags": {}})
            version, record = next(iter(body["versions"].items()))
            if version in doc["versions"]:
                return self.respond({"error": f"cannot publish over the previously published version(s): {version}"},
                                    self.server.duplicate_status)
            if version != "0.0.0":
                record["dist"]["attestations"] = {"provenance": {"predicateType": "https://slsa.dev/provenance/v1"}}
            doc["versions"][version] = record
            doc["dist-tags"].update(body["dist-tags"])
            doc["time"][version] = datetime.now(timezone.utc).isoformat()
            self.server.writes.append("publish")
            self.server.published.append(self.key)
            if any(self.server.hidden.get(dep) for dep in record.get("optionalDependencies", {})):
                self.server.early_wrapper = True
            self.server.hidden[self.key] = self.server.lag
            if self.server.conflict:
                if self.server.conflict == "corrupt":
                    record["dist"]["integrity"] = "wrong"
                return self.respond({"error": "conflict"}, 409)
        self.respond({"ok": True}, 201)
