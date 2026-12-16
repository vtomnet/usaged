#!/usr/bin/env python3
"""usaged: poll subscription usage for several providers, serve it over HTTP on the tailnet.

A provider is fetch() -> [window] and optionally refresh(). fetch raises Unauthorized when
the credential is stale; the poller then calls refresh() (which shells out to the vendor CLI
so the CLI stays the only writer of its own credentials) and fetches once more.
A window is {"name": str, "used": 0..1, "resets_at": ISO-8601 UTC or None}.
"""
from __future__ import annotations
import json, os, re, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
BIN = os.path.join(HOME, ".local/bin")
PORT = 8787
INTERVAL = 300

class Unauthorized(Exception): pass

def env(key):
  val = None
  for line in open(os.path.join(HOME, ".env")):
    k, sep, v = line.strip().partition("=")
    if sep and k.removeprefix("export ").strip() == key: val = v.strip().strip("'\"")  # last wins, like `source`
  if val is None: raise KeyError(f"{key} not in ~/.env")
  return val

def http(method, url, headers, body=None):
  req = urllib.request.Request(url, method=method, headers={"User-Agent": "usaged", **headers},
                               data=None if body is None else json.dumps(body).encode())
  if body is not None: req.add_header("Content-Type", "application/json")
  try:
    with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)
  except urllib.error.HTTPError as e:
    if e.code == 401: raise Unauthorized(f"{url}: 401")
    raise RuntimeError(f"{url}: HTTP {e.code}: {e.read()[:300].decode(errors='replace')}")

def run(*cmd): subprocess.run(cmd, capture_output=True, timeout=120, check=True)

def iso(ts):
  if ts is None: return None
  if isinstance(ts, (int, float)): d = datetime.fromtimestamp(ts, timezone.utc)
  else: d = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
  return d.replace(microsecond=0).isoformat().replace("+00:00", "Z")

def win(name, used, resets_at): return {"name": name, "used": round(used, 4), "resets_at": iso(resets_at)}

def span(mins): return f"{mins // 1440}d" if mins % 1440 == 0 else f"{mins // 60}h" if mins % 60 == 0 else f"{mins}m"

# ---- providers

class Claude:
  # `claude -p /usage` is free (no model call) and lets claude own its credentials (it moves them
  # between keychain and ~/.claude/.credentials.json on its own). on failure, refresh() and retry.
  # we parse its text output:
  #   Current session: 3% used · 46m of 5h · resets Dec 12 at 4:10am (America/Los_Angeles)
  #   Current week (all models): 2% used · day 3 of 7 · resets Dec 16 at 6pm (America/Los_Angeles)
  #   Current week (Fable): 0% used · resets Nov 25 at 6pm (America/Los_Angeles)
  id = "claude"
  LINE = re.compile(r"^Current (session|week \(([^)]+)\)): (\d+)% used(?: · [^·\n]*?)*?(?: · resets (\w+ \d+) at (\d+)(?::(\d+))?([ap]m) \(([^)]+)\))?$", re.M)
  def fetch(self):
    # normally ~5s; it occasionally hangs outright, so time out early and retry once
    cmd = [f"{BIN}/claude", "-p", "/usage", "--output-format", "json"]
    try: r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, cwd="/tmp")
    except subprocess.TimeoutExpired: r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, cwd="/tmp")
    d = json.loads(r.stdout)
    if d.get("is_error"): raise RuntimeError(f"claude /usage: {d.get('result')}")
    out = []
    for kind, scope, pct, day, hh, mm, ap, tz in self.LINE.findall(d["result"]):
      name = "5h" if kind == "session" else "7d" if scope == "all models" else f"7d {scope}"
      out.append(win(name, int(pct) / 100, self.reset(day, hh, mm, ap, tz) if day else None))
    # a "Current …" line we can't parse means the format changed: error rather than silently drop a bar
    n = len(re.findall(r"^Current (?:session|week)", d["result"], re.M))
    if out and len(out) != n: raise RuntimeError(f"claude /usage: parsed {len(out)} of {n} limit lines; format changed?")
    # with a dead token /usage doesn't error: it silently prints local cost stats instead
    if not out: raise Unauthorized(f"claude /usage: no subscription usage in output: {d['result'][:200]}")
    return out
  # a real (tiny) request makes claude refresh its token; /usage and `auth status` don't
  def refresh(self): run(f"{BIN}/claude", "-p", "ok", "--model", "haiku")
  @staticmethod
  def reset(day, hh, mm, ap, tz):  # "Nov 25", "6", "", "pm", "America/Los_Angeles"; year is implied (next occurrence)
    now = datetime.now(ZoneInfo(tz))
    t = datetime.strptime(f"{day} {now.year} {hh}:{mm or '00'}{ap}", "%b %d %Y %I:%M%p").replace(tzinfo=ZoneInfo(tz))
    if t < now - timedelta(days=1): t = t.replace(year=now.year + 1)
    return t.timestamp()

class Codex:
  # one-off `codex app-server` over stdio, so codex stays the only writer of auth.json.
  # rateLimits/read only refreshes when the JWT is near expiry; a token the server revokes early (e.g. after a plan
  # change) gets 401 token_expired, so refresh() forces one via account/read {refreshToken: true}.
  id = "codex"
  def rpc(self, method, params=None):
    err = tempfile.TemporaryFile("w+")  # a file, not a pipe: app-server can log a lot and must never block on it
    p = subprocess.Popen([f"{BIN}/codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=err, text=True)
    timer = threading.Timer(60, p.kill); timer.start()
    try:
      for m in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "usaged", "version": "0"}}},
                {"method": "initialized"}, {"id": 2, "method": method, **({"params": params} if params else {})}):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", **m}) + "\n")
      p.stdin.flush()
      for line in p.stdout:
        m = json.loads(line)
        if m.get("id") == 2: break
      else:
        p.wait(); err.seek(0)
        raise RuntimeError(f"codex app-server exited ({p.returncode}) without a response: {err.read()[-300:].strip()}")
    finally:
      timer.cancel(); p.kill(); p.wait(); err.close()
    if "error" in m:
      msg = m["error"].get("message", "")
      raise (Unauthorized if "401" in msg else RuntimeError)(f"codex: {msg[:300]}")
    return m["result"]
  def fetch(self):
    rl = self.rpc("account/rateLimits/read")["rateLimits"]
    return [win(span(w["windowDurationMins"]), w["usedPercent"] / 100, w["resetsAt"])
            for w in (rl["primary"], rl["secondary"]) if w]
  def refresh(self): self.rpc("account/read", {"refreshToken": True})

class Google:
  # `agy usage --json`: agy's own quota panel (no model call); agy owns its credentials.
  # only the "Gemini Models" group (5h + weekly); the Claude/GPT group is ignored.
  # an unused window reports reset_time 1970-01-01.
  id = "google"
  def fetch(self):
    r = subprocess.run([f"{BIN}/agy", "usage", "--json"], capture_output=True, text=True, timeout=60, cwd="/tmp")
    d = json.loads(r.stdout)
    if d.get("status") != "SUCCESS": raise RuntimeError(f"agy usage: {d.get('status')}: {d.get('response', '')[:200]}")
    g = next(g for g in d["command"]["data"]["groups"] if g["name"] == "Gemini Models")
    out = []
    for b in sorted(g["buckets"], key=lambda b: b["window"] != "5h"):  # 5h first
      reset = None if b["reset_time"].startswith("1970") else b["reset_time"]
      out.append(win(b["window"].replace("weekly", "7d"), 1 - b["remaining_fraction"], reset))
    return out

class OpenCode:
  id = "opencode"
  def fetch(self):
    u = http("GET", "https://opencode.ai/zen/go/v1/usage", {"Authorization": f"Bearer {env('OPENCODE_API_KEY')}"})["usage"]
    return [win(n, u[k]["percent"] / 100, u[k]["resetsAt"]) for k, n in (("rolling", "5h"), ("weekly", "7d"), ("monthly", "30d"))]

class Kimi:
  id = "kimi"
  def fetch(self):
    d = http("GET", "https://api.kimi.com/coding/v1/usages", {"Authorization": f"Bearer {env('KIMI_CODE_API_KEY')}"})
    if "usages" not in d: raise RuntimeError(f"kimi returned no usage data: {json.dumps(d)[:100]}")  # seen: 200 {} (server-side)
    u = d["usages"]
    return [win(n, u[k]["used_ratio"], u[k]["reset_time"]) for k, n in (("limit_5h", "5h"), ("limit_7d", "7d"))]

class Zai:
  # limits: {type: CREDIT_LIMIT, unit, number, usage (cap), remaining, nextResetTime ms}. unit 3=hours, 6=weeks.
  # an unused window omits nextResetTime (it starts on first use).
  # `percentage` is clamped to >=1, so derive used from remaining/usage.
  id = "zai"
  UNITS = {3: "h", 6: "w"}
  def fetch(self):
    d = http("GET", "https://api.z.ai/api/monitor/usage/quota/limit", {"Authorization": f"Bearer {env('ZAI_API_KEY')}"})["data"]
    out = []
    for l in d["limits"]:
      n, u = l["number"], self.UNITS[l["unit"]]
      name = f"{n * 7}d" if u == "w" else f"{n}{u}"
      out.append(win(name, 1 - l["remaining"] / l["usage"], l["nextResetTime"] / 1000 if "nextResetTime" in l else None))
    return out

PROVIDERS = [Claude(), Codex(), Google(), OpenCode(), Kimi(), Zai()]

# ---- poller + server

state = {p.id: {"id": p.id, "windows": [], "fetched_at": None, "error": None} for p in PROVIDERS}
lock = threading.Lock()

def poll(p):
  try:
    try: windows = p.fetch()
    except Unauthorized:
      if not hasattr(p, "refresh"): raise
      p.refresh()
      windows = p.fetch()
    s = {"windows": windows, "fetched_at": iso(time.time()), "error": None}
  except Exception as e:
    s = {"error": f"{type(e).__name__}: {e}"}  # keep last good windows; fetched_at shows staleness
    print(f"{iso(time.time())} {p.id}: {s['error']}", file=sys.stderr, flush=True)
  with lock: state[p.id].update(s)

def poller():
  while True:
    ts = [threading.Thread(target=poll, args=(p,)) for p in PROVIDERS]
    for t in ts: t.start()
    for t in ts: t.join()
    time.sleep(INTERVAL)

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = {"/": ("web/index.html", "text/html; charset=utf-8"),
          **{f"/logos/{p.id}.svg": (f"usagebar/logos/{p.id}.svg", "image/svg+xml") for p in PROVIDERS}}

class Handler(BaseHTTPRequestHandler):
  def do_GET(self):
    if self.path in STATIC:
      f, ctype = STATIC[self.path]
      body = open(os.path.join(ROOT, f), "rb").read()
    elif self.path == "/usage":
      with lock: body = json.dumps({"providers": [state[p.id] for p in PROVIDERS]}).encode()
      ctype = "application/json"
    else: return self.send_error(404)
    self.send_response(200)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)
  def log_message(self, *a): pass

if __name__ == "__main__":
  host = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, check=True).stdout.split()[0]
  threading.Thread(target=poller, daemon=True).start()
  print(f"usaged on http://{host}:{PORT}/usage", file=sys.stderr, flush=True)
  ThreadingHTTPServer((host, PORT), Handler).serve_forever()
