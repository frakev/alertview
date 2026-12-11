"""Fake Alertmanager, Grafana and Zabbix for the end-to-end test.

Usage: python3 -I fakes.py BASE_PORT

Ports, from BASE_PORT:
  +0  control: POST /scenario {"name": "initial"|"changed"} switches what the
      sources serve; POST /down {"source": "am", "down": true} makes one answer
      500; GET / shows the state and the hits per source.
  +1  Alertmanager, basic auth admin:secret.
  +2  Grafana's built-in Alertmanager, bearer graf-token.
  +3  Zabbix 7.0 JSON-RPC under /zabbix, bearer zbx-token. It refuses the 6.0
      parameter names (selectAcknowledges, selectGroups) the way 7.0 does, so
      AlertView's probing is exercised.

Each source checks its credentials and answers 401 without them: a request
that loses its auth header fails the test instead of passing unnoticed.
Standard library only.
"""
import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NOW = int(time.time())
ISO = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 600))
STATE = {"scenario": "initial", "down": set(), "hits": {}}
LOCK = threading.Lock()


def am_alert(fp, name, severity, state="active", silenced_by=(), extra=None):
    labels = {"alertname": name, "severity": severity, "instance": f"{name.lower()}-01", "job": "node"}
    labels.update(extra or {})
    return {
        "labels": labels,
        "annotations": {"summary": f"{name} summary", "description": f"{name} description"},
        "startsAt": ISO,
        "endsAt": "2099-01-01T00:00:00Z",
        "fingerprint": fp,
        "generatorURL": f"http://prometheus.local/graph?g0={name}",
        "status": {"state": state, "silencedBy": list(silenced_by), "inhibitedBy": []},
        "receivers": [{"name": "default"}],
        "updatedAt": ISO,
    }


def am_alerts():
    s = STATE["scenario"]
    alerts = [
        am_alert("am1", "DiskFull", "critical"),
        am_alert("am2", "HighCPU", "warning", state="suppressed", silenced_by=["sil-1"]),
    ]
    if s == "changed":
        alerts = [am_alert("am2", "HighCPU", "warning", state="suppressed", silenced_by=["sil-1"]),
                  am_alert("am3", "MemoryPressure", "critical")]
    return alerts


def am_silences():
    return [{"id": "sil-1", "createdBy": "bob", "comment": "planned maintenance",
             "status": {"state": "active"}, "matchers": [], "startsAt": ISO, "endsAt": "2099-01-01T00:00:00Z"}]


def grafana_alerts():
    a = am_alert("gf1", "LatencyHigh", "warning",
                 extra={"grafana_folder": "Web", "__alert_rule_uid__": "rule-1"})
    a["annotations"]["dashboardUid"] = "dash-1"
    a["annotations"]["panelId"] = "4"
    return [a]


def zabbix(method, params):
    if method == "problem.get":
        if "selectAcknowledges" in params:
            return None, {"code": -32602, "message": "Invalid params.",
                          "data": 'unexpected parameter "selectAcknowledges"'}
        problems = [
            {"eventid": "101", "objectid": "1001", "name": "Zabbix agent unreachable", "severity": "5",
             "clock": str(NOW - 300), "r_clock": "0", "suppressed": "0", "acknowledged": "0",
             "tags": [{"tag": "team", "value": "sre"}]},
            {"eventid": "102", "objectid": "1002", "name": "Disk I/O slow", "severity": "4",
             "clock": str(NOW - 900), "r_clock": "0", "suppressed": "0", "acknowledged": "1",
             "tags": []},
            {"eventid": "103", "objectid": "1003", "name": "Orphaned trigger", "severity": "3",
             "clock": str(NOW - 900), "r_clock": "0", "suppressed": "0", "acknowledged": "0",
             "tags": []},
        ]
        if "selectAcknowledgements" in params:
            problems[1]["acknowledgements"] = [
                {"acknowledgeid": "9", "userid": "7", "clock": str(NOW - 100), "message": "on it"}]
        return problems, None
    if method == "trigger.get":
        if "selectGroups" in params:
            return None, {"code": -32602, "message": "Invalid params.",
                          "data": 'unexpected parameter "selectGroups"'}
        return [
            {"triggerid": "1001", "status": "0", "hosts": [{"name": "srv-01"}], "hostgroups": [{"name": "Linux servers"}]},
            {"triggerid": "1002", "status": "0", "hosts": [{"name": "srv-02"}], "hostgroups": [{"name": "Linux servers"}]},
            {"triggerid": "1003", "status": "1", "hosts": [{"name": "srv-03"}], "hostgroups": [{"name": "Linux servers"}]},
        ], None
    if method == "user.get":
        return [{"userid": "7", "username": "alice", "name": "Alice", "surname": "Martin"}], None
    if method == "apiinfo.version":
        return "7.0.0", None
    return [], None


class Handler(BaseHTTPRequestHandler):
    kind = None

    def log_message(self, *a):
        pass

    def send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authed(self, expected):
        if self.headers.get("Authorization") != expected:
            self.send(401, {"message": "Unauthorized"})
            return False
        return True

    def hit(self):
        with LOCK:
            STATE["hits"][self.kind] = STATE["hits"].get(self.kind, 0) + 1
        if self.kind in STATE["down"]:
            self.send(500, {"message": "boom"})
            return False
        return True

    def do_GET(self):
        if self.kind == "control":
            return self.send(200, {"scenario": STATE["scenario"], "down": sorted(STATE["down"]), "hits": STATE["hits"]})
        if self.kind == "am":
            if not self.authed("Basic " + base64.b64encode(b"admin:secret").decode()) or not self.hit():
                return
            path = self.path.split("?")[0]
            if path == "/api/v2/alerts":
                return self.send(200, am_alerts())
            if path == "/api/v2/silences":
                return self.send(200, am_silences())
        if self.kind == "grafana":
            if not self.authed("Bearer graf-token") or not self.hit():
                return
            path = self.path.split("?")[0]
            if path == "/api/alertmanager/grafana/api/v2/alerts":
                return self.send(200, grafana_alerts())
            if path == "/api/alertmanager/grafana/api/v2/silences":
                return self.send(200, [])
        self.send(404, {"message": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.kind == "control":
            if self.path == "/scenario":
                STATE["scenario"] = body["name"]
            elif self.path == "/down":
                (STATE["down"].add if body["down"] else STATE["down"].discard)(body["source"])
            return self.send(200, {"ok": True})
        if self.kind == "zabbix" and self.path == "/zabbix/api_jsonrpc.php":
            if body.get("method") != "apiinfo.version" and not self.authed("Bearer zbx-token"):
                return
            if not self.hit():
                return
            result, error = zabbix(body.get("method"), body.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": body.get("id", 1)}
            reply["error" if error else "result"] = error or result
            return self.send(200, reply)
        self.send(404, {"message": "not found"})


def serve(port, kind):
    handler = type(f"H_{kind}", (Handler,), {"kind": kind})
    ThreadingHTTPServer(("127.0.0.1", port), handler).serve_forever()


if __name__ == "__main__":
    base = int(sys.argv[1])
    for offset, kind in [(1, "am"), (2, "grafana"), (3, "zabbix")]:
        threading.Thread(target=serve, args=(base + offset, kind), daemon=True).start()
    serve(base, "control")
