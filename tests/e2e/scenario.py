"""End-to-end scenario: a running AlertView against the fakes of fakes.py.

Usage: python3 -I scenario.py BASE_PORT CONFIG_DIR

AlertView listens on BASE_PORT+10 and reads CONFIG_DIR/config.yaml, laid out
like a mounted Kubernetes ConfigMap (config.yaml -> ..data/config.yaml, ..data
a symlink to a versioned directory) and watched with inotify. run.sh sets this
up. Standard library only.
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE_PORT = int(sys.argv[1])
CM = sys.argv[2]
BASE = f"http://127.0.0.1:{BASE_PORT + 10}"
CTRL = f"http://127.0.0.1:{BASE_PORT}"
events = []
results = []


def get(path, headers=None):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()


def api():
    return json.loads(get("/api/alerts")[2])


def control(path, body):
    req = urllib.request.Request(CTRL + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=5).read()


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -> {detail}"), flush=True)


def wait_for(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = pred()
            if v:
                return v
        except (OSError, ValueError, KeyError, StopIteration):
            pass
        time.sleep(0.3)
    return None


def sse():
    """Collects (event, data) pairs; a multi-line data keeps its first line."""
    with urllib.request.urlopen(BASE + "/events", timeout=300) as r:
        name = None
        for raw in r:
            line = raw.decode().rstrip("\n")
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                events.append((name, line.split(":", 1)[1].strip()))
                name = None


def saw(kind, text="", since=0, timeout=5):
    return wait_for(lambda: any(e[0] == kind and text in e[1] for e in events[since:]), timeout)


def swap(version, transform):
    """A ConfigMap update as the kubelet does it: new directory, atomic ..data swap."""
    body = transform(open(os.path.join(CM, "config.yaml")).read())
    os.makedirs(os.path.join(CM, version))
    with open(os.path.join(CM, version, "config.yaml"), "w") as f:
        f.write(body)
    tmp = os.path.join(CM, "..data_tmp")
    os.symlink(version, tmp)
    os.rename(tmp, os.path.join(CM, "..data"))


def by_fp(data):
    return {a["fingerprint"]: a for a in data["alerts"]}


def source(data, name):
    return next(s for s in data["sources"] if s["name"] == name)


# ── 1. The page, its files and headers ─────────────────────────────────────
for path, ctype in [("/", "text/html"), ("/app.js", "javascript"), ("/style.css", "text/css"),
                    ("/theme.js", "javascript"), ("/sw.js", "javascript"),
                    ("/manifest.webmanifest", "manifest"), ("/icons/icon-512.png", "image/png")]:
    status, headers, _ = get(path)
    check(f"GET {path} -> 200 {ctype}", status == 200 and ctype in headers.get("content-type", ""),
          (status, headers.get("content-type")))
try:
    get("/nope")
    check("unknown path -> 404", False, "200")
except urllib.error.HTTPError as e:
    check("unknown path -> 404", e.code == 404, e.code)
_, headers, _ = get("/app.js", headers={"Accept-Encoding": "gzip"})
check("gzip compression", headers.get("content-encoding") == "gzip", headers)
check("security headers", headers.get("x-content-type-options") == "nosniff"
      and headers.get("x-frame-options") == "DENY"
      and headers.get("referrer-policy") == "no-referrer", headers)

threading.Thread(target=sse, daemon=True).start()
time.sleep(0.5)

# ── 2. What the three sources serve, as the API shows it ───────────────────
data = wait_for(lambda: (d := api()) and all(s["status"] == "ok" for s in d["sources"]) and d, 15)
check("all three sources ok", data, data and data["sources"])
a = by_fp(data or {"alerts": []})
check("5 alerts, the problem of a disabled Zabbix trigger dropped",
      len(a) == 5 and "Zabbix:103" not in a, sorted(a))
check("Alertmanager: firing, critical", a.get("AM:am1", {}).get("status") == "firing"
      and a["AM:am1"]["severity"] == "critical", a.get("AM:am1"))
check("Alertmanager: silence comment and author resolved",
      a.get("AM:am2", {}).get("status") == "silenced"
      and a["AM:am2"]["annotations"].get("silence_comment") == "planned maintenance"
      and a["AM:am2"]["annotations"].get("silence_created_by") == "bob", a.get("AM:am2"))
check("Grafana: read through its built-in Alertmanager",
      a.get("Grafana:gf1", {}).get("labels", {}).get("grafana_folder") == "Web", a.get("Grafana:gf1"))
check("Zabbix: severity 5 -> critical, host and host group",
      a.get("Zabbix:101", {}).get("severity") == "critical"
      and a["Zabbix:101"]["labels"].get("host") == "srv-01"
      and a["Zabbix:101"]["labels"].get("hostgroup") == "Linux servers", a.get("Zabbix:101"))
check("Zabbix: acknowledged -> silenced, user name resolved",
      a.get("Zabbix:102", {}).get("status") == "silenced"
      and a["Zabbix:102"]["labels"].get("acknowledged_by") == "Alice Martin"
      and a["Zabbix:102"]["annotations"].get("acknowledgement") == "on it", a.get("Zabbix:102"))
firing = [x["severity"] for x in (data or {"alerts": []})["alerts"] if x["status"] == "firing"]
check("firing alerts sorted by severity", firing[:2] == ["critical", "critical"], firing)

# ── 3. Upstream changes reach the page ─────────────────────────────────────
n = len(events)
control("/scenario", {"name": "changed"})
data = wait_for(lambda: (d := api()) and "AM:am3" in by_fp(d) and d)
check("an alert that appears upstream shows up", data)
check("an alert resolved upstream goes away", data and "AM:am1" not in by_fp(data))
check("the new alert is pushed over SSE", saw("new_alert", "MemoryPressure", n), events[n:])

# ── 4. A source failing is reported, not hidden, and recovers ──────────────
control("/down", {"source": "am", "down": True})
data = wait_for(lambda: (d := api()) and source(d, "AM")["status"] != "ok" and d, 15)
check("a source answering 500 is reported as failing", data, data and data["sources"])
check("the other sources are unaffected", data and source(data, "Grafana")["status"] == "ok"
      and source(data, "Zabbix")["status"] == "ok")
check("no credentials in the error", data and "secret" not in json.dumps(data["sources"]))
control("/down", {"source": "am", "down": False})
check("the source recovers", wait_for(lambda: source(api(), "AM")["status"] == "ok", 15))

# ── 5. ConfigMap updates: each one reloads ─────────────────────────────────
n = len(events)
swap("..v2", lambda s: s.replace('"graf-token"', '"wrong-token"'))
check("ConfigMap swap 1 reloads", saw("config_reloaded", since=n))
data = wait_for(lambda: (d := api()) and source(d, "Grafana")["status"] != "ok" and d, 15)
check("a wrong Grafana token is reported as 401",
      data and "401" in json.dumps(source(data, "Grafana")), data and source(data, "Grafana"))

# Watching the file rather than its directory lost this second swap.
n = len(events)
swap("..v3", lambda s: s.replace('"wrong-token"', '"graf-token"')
     .replace("refresh_interval: 2", "refresh_interval: 3"))
check("ConfigMap swap 2 reloads too", saw("config_reloaded", since=n))
check("the new config is in force", wait_for(
    lambda: (d := api()) and source(d, "Grafana")["status"] == "ok" and d["refresh_interval"] == 3, 15))

n = len(events)
swap("..v4", lambda s: s + "\nnot_an_option: 1\n")
check("an invalid config is refused over SSE", saw("config_error", "does not understand", n), events[n:])
check("the running config is kept", api()["refresh_interval"] == 3 and len(api()["sources"]) == 3)

n = len(events)
with open(os.path.join(CM, "unrelated.txt"), "w") as f:
    f.write("x")
time.sleep(2)
check("another file changing in the directory does not reload",
      not any(e[0] in ("config_reloaded", "config_error") for e in events[n:]), events[n:])

failed = [name for name, ok in results if not ok]
print(f"\nscenario: {len(results) - len(failed)}/{len(results)} checks passed", flush=True)
sys.exit(1 if failed else 0)
