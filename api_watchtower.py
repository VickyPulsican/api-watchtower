#!/usr/bin/env python3
"""API Watchtower: daily downtime-budget monitor for GenesisL1 API nodes (stdlib only, Python 3.8+).

Probes every public endpoint of the configured RPC nodes from the outside, keeps
per-probe history in SQLite, and answers one question: how much of today's
downtime budget is already used, per node and per endpoint?

Budget model (mirrors the registry's daily 99% rule, UTC day):
    daily budget per endpoint   = (1 - threshold) * 86400 s = 864 s (14:24)
    monthly allowance per node  = (1 - threshold) * seconds in the UTC month
                                  (October = 446:24). A node's month usage is the
                                  sum over days of its worst endpoint that day.
    Override the monthly figure with --month-budget-minutes N.

Commands:
    api_watchtower.py run --endpoints endpoints.json      # probe loop + Telegram alerts
    api_watchtower.py report --endpoints endpoints.json   # today's table + month-to-date
    api_watchtower.py report --history  # ... plus every day of the month so far
    api_watchtower.py report --day 2026-10-05
    api_watchtower.py export --endpoints own.json --observe observed.json --out web/status.json

Observer mode: --observe FILE and/or --observe-url URL list OTHER operators' public endpoints (same
format as --endpoints; the URL is re-read every 10 minutes, so adding an operator needs no restart).
They are probed (default every 30 s) and RECORDED only: no Telegram alerts, no budget messages.
`export` turns everything recorded into status.json for the pages in web/.

Request tiers (v1.4): every 30 s cycle sends a SMALL request (block height / status) plus a MIDDLE one (a full
block, so the node must return real data, not only a number); both must pass for the endpoint to count as up.
A HEAVY request (an eth_call that burns --heavy-gas of EVM compute, default 25M) runs every --heavy-interval
(default 300 s) on EVM endpoints, is recorded and shown separately, and does not count toward the downtime budget.

Telegram (optional, otherwise alerts print to stdout):
    export GL1_TG_TOKEN=...   GL1_TG_CHAT=...
"""
import argparse
import base64
import ipaddress
import json
import os
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

FAIL, OK, THROTTLED = 0, 1, 2
LEVELS = (25, 50, 75, 90, 100)  # % of daily budget used that trigger an alert
MONTH_LEVELS = (50, 75, 90, 100)  # % of the monthly allowance used that trigger an alert
UA = "api-watchtower/1.4"
RETENTION_DAYS = 130  # enough for a 3-month period plus margin
PERIOD_LEVELS = (25, 50, 75, 90, 100)  # % of the period allowance that trigger an alert
MIN_COVER = 20 * 3600  # a day only counts (as good or flagged) when we monitored at least 20 h of it
STAGES = ("Listed", "Verified", "Reliable", "Preferred")
HEAVY = "#heavy"  # suffix of the probe key that stores the heavy-tier results of an endpoint
CAP_HINTS = ("exceeds allowance", "gas cap", "out of gas", "exceeds block gas limit", "gas limit")


# ------------------------------------------------------------------ probes
def http(method, url, body=None, headers=None, timeout=10):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(3_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000)


def wss_probe(url, timeout):
    u = urllib.parse.urlparse(url)
    port = u.port or (443 if u.scheme == "wss" else 80)
    sock = socket.create_connection((u.hostname, port), timeout=timeout)
    try:
        if u.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET / HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
               f"Sec-WebSocket-Version: 13\r\nOrigin: https://{u.hostname}\r\n\r\n")
        sock.sendall(req.encode())
        line = sock.recv(256).split(b"\r\n")[0].decode("latin1")
    finally:
        sock.close()
    if " 101 " in line + " ":
        return OK, None, ""
    return FAIL, None, f"ws handshake: {line[:60]}"


def grpc_probe(url, args):
    # gRPC needs HTTP/2; curl is the simplest stdlib-free way. Healthy = "2 415".
    p = subprocess.run(
        ["curl", "-sS", "--http2", "-m", str(args.timeout), "-o", "/dev/null",
         "-w", "%{http_version} %{http_code}", "-X", "POST",
         "-H", "content-type: application/grpc", url],
        capture_output=True, text=True, timeout=args.timeout + 5)
    if p.returncode != 0:
        return FAIL, None, (p.stderr.strip() or f"curl rc={p.returncode}")[:120]
    ver, code = (p.stdout.strip().split() + ["?", "?"])[:2]
    if code == "429" or (code == "503" and args.exclude_503):
        return THROTTLED, None, f"HTTP {code}"
    if ver == "2" and code in ("200", "415"):
        return OK, None, ""
    return FAIL, None, f"http{ver} {code}"


def _probe(kind, url, args):
    if kind == "wss":
        return wss_probe(url, args.timeout)
    if kind == "grpc":
        return grpc_probe(url, args)
    if kind == "evm":
        code, data = http("POST", url,
                          b'{"jsonrpc":"2.0","method":"eth_blockNumber","params":[],"id":1}',
                          {"Content-Type": "application/json"}, args.timeout)
    elif kind == "comet":
        code, data = http("GET", url + "/status", timeout=args.timeout)
    else:  # lcd
        code, data = http("GET", url + "/cosmos/base/node/v1beta1/status", timeout=args.timeout)
    if code == 429 or (code == 503 and args.exclude_503):
        return THROTTLED, None, f"HTTP {code}"
    if code != 200:
        return FAIL, None, f"HTTP {code}"
    j = json.loads(data)
    if kind == "evm":
        h = int(j["result"], 16)
    elif kind == "comet":
        si = j["result"]["sync_info"]
        if si.get("catching_up"):
            return FAIL, None, "catching_up"
        h = int(si["latest_block_height"])
    else:
        h = int(j["height"])
    res, err = _middle(kind, url, args)
    return (res, h if res == OK else None, err)


def _middle(kind, url, args):
    """MIDDLE tier: ask for a whole latest block. A node that only answers the height but cannot
    return real block data is not counted as up."""
    if kind == "evm":
        code, data = http("POST", url,
                          b'{"jsonrpc":"2.0","method":"eth_getBlockByNumber","params":["latest",true],"id":2}',
                          {"Content-Type": "application/json"}, args.timeout)
    elif kind == "comet":
        code, data = http("GET", url + "/block", timeout=args.timeout)
    else:
        code, data = http("GET", url + "/cosmos/base/tendermint/v1beta1/blocks/latest", timeout=args.timeout)
    if code == 429 or (code == 503 and args.exclude_503):
        return THROTTLED, f"middle: HTTP {code}"
    if code != 200:
        return FAIL, f"middle: HTTP {code}"
    j = json.loads(data)
    if kind == "evm":
        blk = j.get("result")
        ok = isinstance(blk, dict) and blk.get("hash") and blk.get("number")
    elif kind == "comet":
        ok = ((j.get("result") or {}).get("block") or {}).get("header", {}).get("height")
    else:
        ok = (j.get("block") or {}).get("header", {}).get("height")
    return (OK, "") if ok else (FAIL, "middle: no block in answer")


def heavy_code(gas):
    """EVM init code that counts down from N and returns: about `gas` units of pure compute, no contract
    and no state needed, so the same call works on any EVM node. One loop turn costs 26 gas."""
    n = max(1, (gas - 120_000) // 26)
    return "0x63" + f"{n:08x}" + "5b600190038060055760006000f3"


def heavy_probe(url, args):
    """HEAVY tier: eth_call that really runs ~heavy_gas of compute. A node whose gas cap or timeout is
    lower than that answers with a limit error: recorded as THROTTLED ("capped"), not as downtime."""
    t = time.monotonic()
    try:
        body = json.dumps({"jsonrpc": "2.0", "method": "eth_call", "id": 3, "params": [
            {"data": heavy_code(args.heavy_gas), "gas": hex(args.heavy_gas)}, "latest"]}).encode()
        code, data = http("POST", url, body, {"Content-Type": "application/json"}, max(args.timeout, 20))
        if code == 429 or (code == 503 and args.exclude_503):
            res, err = THROTTLED, f"HTTP {code}"
        elif code != 200:
            res, err = FAIL, f"HTTP {code}"
        else:
            j = json.loads(data)
            if "error" in j:
                msg = str((j["error"] or {}).get("message", j["error"]))[:100]
                res = THROTTLED if any(c in msg.lower() for c in CAP_HINTS) else FAIL
                err = ("capped: " if res == THROTTLED else "") + msg
            elif isinstance(j.get("result"), str):
                res, err = OK, ""
            else:
                res, err = FAIL, "no result"
    except Exception as e:
        res, err = FAIL, f"{type(e).__name__}: {e}"[:120]
    return res, int((time.monotonic() - t) * 1000), err


def _try(kind, url, args):
    try:
        return _probe(kind, url, args)
    except Exception as e:  # timeout, DNS, TLS, reset, bad JSON ...
        return FAIL, None, f"{type(e).__name__}: {e}"[:120]


def probe(kind, url, args):
    t = time.monotonic()
    res, height, err = _try(kind, url, args)
    # a single slow or lost answer is not downtime: look once more before counting a failure
    for _ in range(args.retries if res == FAIL else 0):
        time.sleep(args.retry_delay)
        r2 = _try(kind, url, args)
        if r2[0] != FAIL:
            res, height, err = r2
            break
    return res, height, err, int((time.monotonic() - t) * 1000)


CONTROL_HOSTS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))


def _dns_works():
    """True when the resolver answers (an NXDOMAIN also proves it works, a timeout does not)."""
    for name in (f"{os.urandom(4).hex()}.example.com", "api.telegram.org"):
        try:
            socket.getaddrinfo(name, 443)
            return True
        except socket.gaierror as e:
            if e.errno == socket.EAI_NONAME:
                return True
        except OSError:
            pass
    return False


def monitor_problem(timeout=3):
    """Empty string when this machine's own network and DNS work; otherwise what is broken.
    If something is, failing probes say nothing about the nodes."""
    def one(h):
        try:
            with socket.create_connection(h, timeout=timeout):
                return True
        except OSError:
            return False
    ex = ThreadPoolExecutor(max_workers=len(CONTROL_HOSTS) + 1)
    try:
        dns = ex.submit(_dns_works)
        conn = [ex.submit(one, h) for h in CONTROL_HOSTS]
        if not any(f.result() for f in conn):
            return "no internet (control hosts unreachable)"
        try:
            ok = dns.result(timeout=timeout + 2)
        except Exception:
            ok = False
        return "" if ok else "DNS resolver not answering"
    finally:
        ex.shutdown(wait=False)


def monitor_online(timeout=3):
    return not monitor_problem(timeout)


def stalled(hs, ep, height, now, limit):
    """True when the height has not moved for more than `limit` seconds."""
    last_h, last_t = hs.get(ep, (None, now))
    if height != last_h:
        hs[ep] = (height, now)
        return False
    return now - last_t > limit


# ---------------------------------------------------------------- storage
def open_db(path, cleanup=True):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA busy_timeout=30000")
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass
    db.executescript("""
        CREATE TABLE IF NOT EXISTS probes(ts INTEGER, ep TEXT, res INTEGER, ms INTEGER,
                                          height INTEGER, err TEXT);
        CREATE INDEX IF NOT EXISTS probes_ep_ts ON probes(ep, ts);
        CREATE TABLE IF NOT EXISTS sent(day TEXT, key TEXT, PRIMARY KEY(day, key));
    """)
    if cleanup:
        db.execute("DELETE FROM probes WHERE ts < ?", (int(time.time()) - RETENTION_DAYS * 86400,))
        db.commit()
    return db


def once(db, day, key):
    try:
        db.execute("INSERT INTO sent(day, key) VALUES(?, ?)", (day, key))
        db.commit()
        return True
    except sqlite3.IntegrityError:
        return False


# ------------------------------------------------------------ budget math
def day_bounds(ts):
    start = ts - ts % 86400
    return start, start + 86400


def day_str(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def mmss(s):
    m, sec = divmod(int(max(s, 0)), 60)
    return f"{m}:{sec:02d}"


def day_stats(db, ep, start, end, interval):
    """(failed seconds, monitored seconds, probe count). Each probe covers the time
    since the previous one, capped at 2 intervals; longer gaps count as unmonitored."""
    rows = db.execute("SELECT ts, res FROM probes WHERE ep=? AND ts>=? AND ts<? ORDER BY ts",
                      (ep, start, end)).fetchall()
    fail = cov = 0
    prev = None
    for ts, res in rows:
        dt = min(ts - prev, 2 * interval) if prev is not None else interval
        cov += dt
        if res == FAIL:
            fail += dt
        prev = ts
    return fail, cov, len(rows)


def icon(pct):
    return "✅" if pct < 50 else "🟡" if pct < 90 else "🟠" if pct < 100 else "🔴"


def allowance(args, seconds):
    """Allowed downtime in whole seconds. Rounded: (1 - 0.99) * 86400 is 864.0000000000007
    in floating point, and truncating that later would print 14:23 instead of 14:24."""
    return round((1 - args.threshold) * seconds)


def month_bounds(ts):
    d = datetime.fromtimestamp(ts, timezone.utc)
    start = datetime(d.year, d.month, 1, tzinfo=timezone.utc)
    end = datetime(d.year + (d.month == 12), d.month % 12 + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def day_fail(db, ep, day, interval, now, cache):
    """(failed seconds, probe count) for one UTC day; finished days are cached."""
    key = (ep, day)
    if cache is not None and key in cache:
        return cache[key]
    fail, _cov, n = day_stats(db, ep, day, day + 86400, interval)
    if cache is not None and day + 86400 <= now:
        cache[key] = (fail, n)
    return fail, n


def usage_by_node(db, eps, args, start, end, ref, cache=None):
    """Per node over [start, end): [(day, worst endpoint fail s)], total, per-endpoint totals.
    Days on which the monitor recorded nothing are skipped (unmonitored, not downtime)."""
    last_day = ref - ref % 86400
    days = range(start, min(end, last_day + 86400), 86400)
    nodes = {}
    for node in dict.fromkeys(e[0] for e in eps):
        names = [e[1] for e in eps if e[0] == node]
        daily, per_ep = [], {n: 0 for n in names}
        for d in days:
            stats = {n: day_fail(db, f"{node}/{n}", d, args.interval, ref, cache) for n in names}
            if max(s[1] for s in stats.values()) == 0:
                continue
            daily.append((d, max(s[0] for s in stats.values())))
            for n, s in stats.items():
                per_ep[n] += s[0]
        nodes[node] = (daily, sum(w for _d, w in daily), per_ep)
    return nodes


def month_data(db, eps, args, ref, cache=None):
    """Month-to-date per node (see usage_by_node)."""
    start, end = month_bounds(ref)
    if args.month_budget_minutes:
        allowed = args.month_budget_minutes * 60
    else:
        allowed = allowance(args, end - start)
    return start, end, allowed, usage_by_node(db, eps, args, start, end, ref, cache)


def add_months(ts, n):
    d = datetime.fromtimestamp(ts, timezone.utc)
    m = d.month - 1 + n
    return int(datetime(d.year + m // 12, m % 12 + 1, d.day, tzinfo=timezone.utc).timestamp())


def period_bounds(db, args, ref):
    """(start, end) of the long period (default 3 months), starting at --period-start
    or, when not given, at the first day the monitor has data for."""
    if args.period_start:
        start = int(datetime.strptime(args.period_start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    else:
        row = db.execute("SELECT MIN(ts) FROM probes").fetchone()
        start = (row[0] or ref) // 86400 * 86400
    d = datetime.fromtimestamp(start, timezone.utc)
    if d.day > 28:  # keep add_months valid
        start = int(datetime(d.year, d.month, 28, tzinfo=timezone.utc).timestamp())
    return start, add_months(start, args.period_months)


def period_data(db, eps, args, ref, cache=None):
    start, end = period_bounds(db, args, ref)
    allowed = allowance(args, end - start)
    return start, end, allowed, usage_by_node(db, eps, args, start, end, ref, cache)


def build_period(db, eps, args, ref, cache=None):
    start, end, allowed, nodes = period_data(db, eps, args, ref, cache)
    total_days = (end - start) // 86400
    elapsed = max(1.0, (min(ref, end) - start) / 86400)
    out = [f"📆 {args.period_months}-month period {day_str(start)} → {day_str(end)} (UTC, {total_days} days): "
           f"allowance per node {mmss(allowed)} min:sec ({(1 - args.threshold) * 100:.2g}%)"]
    for node, (daily, total, _per_ep) in nodes.items():
        pct = total / allowed * 100
        proj = total / elapsed * total_days
        out.append(f"{icon(pct)} {node}: used {mmss(total)} ({pct:.1f}%), remaining {mmss(allowed - total)}; "
                   f"day {elapsed:.0f}/{total_days}, at this pace {mmss(proj)} by the end "
                   f"({proj / allowed * 100:.0f}% of allowance)")
    return "\n".join(out)


def build_month(db, eps, args, ref, history=False, cache=None):
    start, end, allowed, nodes = month_data(db, eps, args, ref, cache)
    label = datetime.fromtimestamp(start, timezone.utc).strftime("%b %Y")
    if args.month_budget_minutes:
        basis = f"custom {args.month_budget_minutes:g} min"
    else:
        basis = f"{(1 - args.threshold) * 100:.2g}% of {(end - start) // 86400} days"
    out = [f"🗓 {label} (UTC) monthly downtime allowance per node: {mmss(allowed)} min:sec ({basis})"]
    for node, (daily, total, per_ep) in nodes.items():
        pct = total / allowed * 100
        out.append(f"{icon(pct)} {node}: used {mmss(total)} ({pct:.1f}%), remaining {mmss(allowed - total)}")
        if history:
            for d, w in daily:
                tag = " (so far)" if d + 86400 > ref else ""
                out.append(f"   {day_str(d)[5:]}  down {mmss(w):>6}   uptime {100 - w / 864:.2f}%{tag}")
            out.append("   per endpoint: " + ", ".join(f"{n} {mmss(s)}" for n, s in per_ep.items()))
    return "\n".join(out)


def build_report(db, eps, args, start):
    allowed = allowance(args, 86400)
    now = int(time.time())
    per_node = {}
    for node, name, _kind, _url in eps:
        fail, cov, n = day_stats(db, f"{node}/{name}", start, start + 86400, args.interval)
        per_node.setdefault(node, []).append((name, fail, cov, n))
    out = [f"📊 {day_str(start)} UTC  |  budget per endpoint: {mmss(allowed)} "
           f"({args.threshold * 100:.2f}% uptime)"]
    for node, items in per_node.items():
        name, fail, _cov, _n = max(items, key=lambda x: x[1])
        pct = fail / allowed * 100
        out.append(f"\n{icon(pct)} {node}: worst endpoint '{name}' down {mmss(fail)} of "
                   f"{mmss(allowed)} ({pct:.0f}% used), left {mmss(allowed - fail)}")
        for name, fail, _cov, n in items:
            out.append(f"   {name:<5} down {mmss(fail):>6}   used {fail / allowed * 100:5.1f}%   probes {n}")
        elapsed = min(now, start + 86400) - start
        cov = items[0][2]
        if elapsed > 600 and cov < 0.9 * elapsed:
            out.append(f"   ⚠ monitor covered only {cov / elapsed * 100:.0f}% of the day "
                       f"(gaps = monitor was off, not counted as downtime)")
    if start <= now < start + 86400:
        out.append(f"\n⏳ {mmss(start + 86400 - now)} left in this UTC day (resets 00:00 UTC)")
    return "\n".join(out)


# ------------------------------------------------------------------ alerts
PENDING = []  # (utc time text, chunk) alerts that failed to send; retried every cycle


def _send(token, chat, chunk):
    data = urllib.parse.urlencode({"chat_id": chat, "text": chunk}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                               data=data, timeout=15).read()
        return True
    except Exception as e:
        print("telegram send failed:", e, file=sys.stderr, flush=True)
        return False


def flush_pending():
    token, chat = os.environ.get("GL1_TG_TOKEN"), os.environ.get("GL1_TG_CHAT")
    if not token or not chat:
        return
    while PENDING:
        when, chunk = PENDING[0]
        if not _send(token, chat, f"⏱ delayed alert (first tried {when} UTC)\n{chunk}"):
            return  # still offline: keep the rest, try again next cycle
        PENDING.pop(0)


def tg(text):
    token, chat = os.environ.get("GL1_TG_TOKEN"), os.environ.get("GL1_TG_CHAT")
    if not token or not chat:
        print(text, flush=True)
        return
    flush_pending()
    prefix = os.environ.get("GL1_TG_PREFIX", "").strip()  # e.g. "[probe-1]" to tell monitors apart
    if prefix:
        text = f"{prefix} {text}"
    chunks, cur = [], ""
    for line in text.split("\n"):  # Telegram caps messages at 4096 chars
        if len(cur) + len(line) + 1 > 3800 and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for chunk in chunks:
        chunk = chunk.rstrip()
        if PENDING or not _send(token, chat, chunk):
            PENDING.append((time.strftime("%H:%M:%S", time.gmtime()), chunk))
            del PENDING[:-50]  # keep at most the newest 50


def make_alerts(db, eps, args, mem, now, outcomes):
    msgs = []
    allowed = allowance(args, 86400)
    start, _ = day_bounds(now)
    day = day_str(now)
    down, up = {}, {}
    for (node, name, _k, _u), res, err in outcomes:
        ep = f"{node}/{name}"
        f = mem["fails"].get(ep, 0)
        if res == FAIL:
            f += 1
            if f == 2:  # two consecutive failures = real outage, not a blip
                down.setdefault(node, []).append(f"{name} ({err})")
        elif res == OK:
            if f >= 2:
                up.setdefault(node, []).append(f"{name} (~{mmss(f * args.interval)})")
            f = 0
        mem["fails"][ep] = f
    nodes = list(dict.fromkeys(e[0] for e in eps))
    worst = {}
    for node in nodes:
        worst[node] = max(day_stats(db, f"{e[0]}/{e[1]}", start, start + 86400, args.interval)[0]
                          for e in eps if e[0] == node)
    mstart, _mend, mallowed, mnodes = month_data(db, eps, args, now, mem.setdefault("daycache", {}))
    for node, items in down.items():
        msgs.append(f"🔴 {node} DOWN: " + ", ".join(items))
    for node, items in up.items():
        w = worst[node]
        mt = mnodes[node][1]
        msgs.append(f"✅ {node} back up: " + ", ".join(items) +
                    f"\nToday worst endpoint: down {mmss(w)} of {mmss(allowed)}, left {mmss(allowed - w)}"
                    f"\nMonth: used {mmss(mt)} of {mmss(mallowed)}, remaining {mmss(mallowed - mt)}")
    mkey = datetime.fromtimestamp(mstart, timezone.utc).strftime("%Y-%m")
    for node in nodes:
        total = mnodes[node][1]
        mpct = total / mallowed * 100
        crossed = [lv for lv in MONTH_LEVELS if mpct >= lv and once(db, mkey, f"{node}:m{lv}")]
        if crossed:
            msgs.append(f"{icon(mpct)} {node}: {crossed[-1]}% of the MONTH downtime allowance used "
                        f"({mmss(total)} / {mmss(mallowed)}), remaining {mmss(mallowed - total)}")
    pstart, _pend, pallowed, pnodes = period_data(db, eps, args, now, mem.setdefault("daycache", {}))
    pkey = "period-" + day_str(pstart)
    for node in nodes:
        ptotal = pnodes[node][1]
        ppct = ptotal / pallowed * 100
        crossed = [lv for lv in PERIOD_LEVELS if ppct >= lv and once(db, pkey, f"{node}:p{lv}")]
        if crossed:
            msgs.append(f"{icon(ppct)} {node}: {crossed[-1]}% of the {args.period_months}-MONTH downtime allowance used "
                        f"({mmss(ptotal)} / {mmss(pallowed)}), remaining {mmss(pallowed - ptotal)}")
    for node in nodes:
        pct = worst[node] / allowed * 100
        crossed = [lv for lv in LEVELS if pct >= lv and once(db, day, f"{node}:{lv}")]
        if crossed:
            lv = crossed[-1]
            tail = ("🚩 over budget: this endpoint would be flagged for today"
                    if lv >= 100 else f"left {mmss(allowed - worst[node])}")
            msgs.append(f"{icon(pct)} {node}: {lv}% of today's downtime budget used "
                        f"({mmss(worst[node])} / {mmss(allowed)}), {tail}")
    if now - start >= 300:
        prev = start - 86400
        if once(db, day_str(prev), "summary"):
            if db.execute("SELECT 1 FROM probes WHERE ts>=? AND ts<? LIMIT 1", (prev, start)).fetchone():
                msgs.append("Daily summary\n" + build_report(db, eps, args, prev) + "\n\n" +
                            build_month(db, eps, args, prev, cache=mem["daycache"]) + "\n\n" +
                        build_period(db, eps, args, prev, cache=mem["daycache"]))
    return msgs


# --------------------------------------------------------------- main loop
def cycle(db, eps, args, mem, now, observed=()):
    """Probe own endpoints every cycle and observed ones every `observe_every` cycles.
    Returns outcomes for OWN endpoints only: observed ones are recorded, never alerted."""
    n = mem["n"] = mem.get("n", -1) + 1
    every = max(1, round(args.observe_interval / args.interval))
    targets = [(e, True) for e in eps] + ([(e, False) for e in observed] if n % every == 0 else [])
    out, rows = [], []
    if not targets:
        return out
    with ThreadPoolExecutor(max_workers=min(len(targets), 32)) as ex:
        futs = [(e, own, ex.submit(probe, e[2], e[3], args)) for e, own in targets]
        for e, own, fut in futs:
            res, h, err, ms = fut.result()
            ep = f"{e[0]}/{e[1]}"
            if res == OK and h is not None and stalled(mem["hs"], ep, h, now, args.stall_seconds):
                res, err = FAIL, "height stalled"
            rows.append((now, ep, res, ms, h, err))
            if own:
                out.append((e, res, err))
    why = monitor_problem() if any(r[2] == FAIL for r in rows) else ""
    if why:
        # our own network is down: record nothing, count no downtime, send no node alerts
        print(f"monitor network down at {now} ({why}): cycle skipped, not counted", file=sys.stderr, flush=True)
        return [(e, THROTTLED, "monitor offline") for e, _res, _err in out]
    # write only after all probes finished, so the DB lock is held for milliseconds, not seconds
    db.executemany("INSERT INTO probes VALUES(?,?,?,?,?,?)", rows)
    db.commit()
    heavy_pass(db, eps, observed, args, n, now)
    return out


def heavy_pass(db, eps, observed, args, n, now):
    """HEAVY tier, every --heavy-interval, EVM endpoints only. Own endpoints by default; other operators'
    endpoints only with --heavy all (a heavy call is real load on someone else's node)."""
    if args.heavy == "off" or n % max(1, round(args.heavy_interval / args.interval)) != 0:
        return
    targets = [e for e in list(eps) + (list(observed) if args.heavy == "all" else []) if e[2] == "evm"]
    if not targets:
        return
    with ThreadPoolExecutor(max_workers=min(len(targets), 8)) as ex:
        futs = [(e, ex.submit(heavy_probe, e[3], args)) for e in targets]
        rows = []
        for e, fut in futs:
            res, ms, err = fut.result()
            rows.append((now, f"{e[0]}/{e[1]}{HEAVY}", res, ms, None, err))
    if any(r[2] == FAIL for r in rows) and monitor_problem():
        return  # our own network is down: not the nodes' fault
    db.executemany("INSERT INTO probes VALUES(?,?,?,?,?,?)", rows)
    db.commit()


# ---------------------------------------------------------- observed list
KINDS = ("evm", "comet", "lcd", "wss", "grpc")
MAX_OBSERVED = 300


def host_is_public(host):
    """False for loopback, private, link-local and other non-public addresses (a listed URL must never
    make this machine probe its own network)."""
    for _fam, _t, _p, _c, sa in socket.getaddrinfo(host, None):
        ip = ipaddress.ip_address(sa[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def valid_rows(rows, public_only=False):
    """Keep well-formed [node, name, kind, url] rows, skip (and report) the rest."""
    out = []
    for r in list(rows)[:MAX_OBSERVED]:
        try:
            node, name, kind, url = [str(x).strip() for x in r]
            u = urllib.parse.urlparse(url)
            ok = (node and name and "/" not in node + name and kind in KINDS and u.hostname
                  and u.scheme in ("http", "https", "ws", "wss"))
            if not ok:
                raise ValueError("bad row")
            if public_only and not host_is_public(u.hostname):
                raise ValueError("host is not public")
            out.append((node, name, kind, url))
        except Exception as e:
            print(f"observed list: skipped {str(r)[:80]} ({e})", file=sys.stderr, flush=True)
    return out


def load_observed(args, own=()):
    """Other operators' endpoints: the --observe file plus the public list at --observe-url.
    If the URL cannot be fetched, the last good copy (next to the database) is used."""
    rows = []
    if args.observe:
        rows += valid_rows(json.load(open(args.observe)))
    if args.observe_url:
        cache = args.db + ".observed.json"
        try:
            with urllib.request.urlopen(urllib.request.Request(args.observe_url, headers={"User-Agent": UA}),
                                        timeout=15) as r:
                data = json.loads(r.read(1_000_000))
            got = valid_rows(data, public_only=not args.allow_private_hosts)
            with open(cache, "w") as f:
                json.dump(got, f)
        except Exception as e:
            print(f"observed list: cannot fetch {args.observe_url} ({e}), using the last good copy",
                  file=sys.stderr, flush=True)
            try:
                got = valid_rows(json.load(open(cache)), public_only=not args.allow_private_hosts)
            except Exception:
                got = []
        rows += got
    taken = {f"{e[0]}/{e[1]}" for e in own}
    seen, out = set(), []
    for e in rows:
        k = f"{e[0]}/{e[1]}"
        if k not in taken and k not in seen:
            seen.add(k)
            out.append(e)
    return out


def run(args, eps, observed=()):
    db = open_db(args.db)
    mem = {"hs": {}, "fails": {}}
    last_load = time.time()
    while True:
        t0 = time.time()
        now = int(t0)
        flush_pending()
        if (args.observe or args.observe_url) and not args.once and t0 - last_load >= args.reload_seconds:
            observed, last_load = load_observed(args, eps), t0  # picks up added/removed operators
        outcomes = cycle(db, eps, args, mem, now, observed)
        if eps:
            for m in make_alerts(db, eps, args, mem, now, outcomes):
                tg(m)
        if args.once:
            return
        time.sleep(max(1.0, args.interval - (time.time() - t0)))


# ------------------------------------------------------------------ export
def stage_of(monitored, uptime30, flagged30, days_since_flag):
    """Listed < Verified < Reliable < Preferred (rules are documented in the README)."""
    if monitored >= 28 and uptime30 is not None and uptime30 >= 0.999 and flagged30 == 0:
        return "Preferred"
    if (monitored >= 14 and uptime30 is not None and uptime30 >= 0.99
            and (days_since_flag is None or days_since_flag >= 7)):
        return "Reliable"
    if monitored >= 7:
        return "Verified"
    return "Listed"


def heavy_export(db, key, interval, now):
    """Heavy-tier summary of one EVM endpoint (None when it was never run): last result and 7-day pass rate.
    Capped answers (node limit lower than --heavy-gas) are counted apart, they are not failures."""
    n, ok, capped = db.execute("SELECT COUNT(*), COALESCE(SUM(res=?),0), COALESCE(SUM(res=?),0) FROM probes "
                               "WHERE ep=? AND ts>=?", (OK, THROTTLED, key, now - 7 * 86400)).fetchone()
    row = db.execute("SELECT ts, res, ms, err FROM probes WHERE ep=? ORDER BY ts DESC LIMIT 1", (key,)).fetchone()
    if not row:
        return None
    ts, res, ms, err = row
    state = "ok" if res == OK else "capped" if res == THROTTLED else "fail"
    judged = n - capped
    return {"last": {"ts": ts, "state": state, "ms": ms, "error": err or None},
            "runs_7d": n, "capped_7d": capped,
            "uptime_7d": round(ok / judged, 5) if judged else None}


def endpoint_export(db, node, name, kind, url, interval, args, now, lo):
    """One endpoint: 30-day bars, stage, and the raw per-day (down s, covered s) table."""
    ep = f"{node}/{name}"
    today = now - now % 86400
    budget = allowance(args, 86400)
    daily = {d: day_stats(db, ep, d, d + 86400, interval) for d in range(lo, today + 86400, 86400)}
    days, fail30, cov30, fail7, cov7 = [], 0, 0, 0, 0
    monitored = flagged30 = 0
    last_flag = None
    for i in range(29, -1, -1):
        d = today - i * 86400
        fail, cov, n = daily[d]
        full = cov >= MIN_COVER or (d == today and cov > 0)
        flagged = cov >= MIN_COVER and fail > budget
        if cov:
            fail30, cov30 = fail30 + fail, cov30 + cov
            if i < 7:
                fail7, cov7 = fail7 + fail, cov7 + cov
        if cov >= MIN_COVER:
            monitored += 1
        if flagged:
            flagged30 += 1
            last_flag = d
        days.append({"day": day_str(d), "down_s": fail if cov else None, "probes": n,
                     "monitored": full, "flagged": flagged})
    up30 = round(1 - fail30 / cov30, 5) if cov30 else None
    up7 = round(1 - fail7 / cov7, 5) if cov7 else None
    row = db.execute("SELECT ts, res, ms, height, err FROM probes WHERE ep=? ORDER BY ts DESC LIMIT 1",
                     (ep,)).fetchone()
    last = None
    if row:
        ts, res, ms, h, err = row
        fresh = now - ts <= max(3 * interval, 180)
        state = ("up" if res == OK else "throttled" if res == THROTTLED else "down") if fresh else "stale"
        last = {"ts": ts, "state": state, "ms": ms, "height": h, "error": err or None}
    avg = db.execute("SELECT AVG(ms) FROM probes WHERE ep=? AND res=? AND ts>=?",
                     (ep, OK, now - 86400)).fetchone()[0]
    days_since = (today - last_flag) // 86400 if last_flag is not None else None
    heavy = heavy_export(db, ep + HEAVY, interval, now) if kind == "evm" else None
    item = {"name": name, "kind": kind, "url": url,
            "stage": stage_of(monitored, up30, flagged30, days_since),
            "uptime_7d": up7, "uptime_30d": up30, "monitored_days": monitored, "flagged_days_30d": flagged30,
            "avg_ms_24h": int(avg) if avg is not None else None, "last": last, "days": days}
    if heavy:
        item["heavy"] = heavy
    return item, {d: (v[0], v[1]) for d, v in daily.items()}


def windows(db, args, now):
    """The four judging windows (UTC): today, last 7 days, this month, the long period (default 3 months)."""
    today = now - now % 86400
    ms, me = month_bounds(now)
    ps, pe = period_bounds(db, args, now)
    return {"today": (today, today + 86400), "7d": (today - 6 * 86400, today + 86400),
            "month": (ms, me), "period": (ps, pe)}


def summarize(daily, wins, args, now):
    """Judge one endpoint (or a node, see below) against the downtime allowance of each window.
    `daily` maps day start -> (down seconds, covered seconds). Days with nothing recorded are
    unmonitored, not downtime. flagged_days = days over the daily budget (the registry's adverse days)."""
    today = now - now % 86400
    day_budget = allowance(args, 86400)
    out = {}
    for key, (ws, we) in wins.items():
        allowed = (round(args.month_budget_minutes * 60) if key == "month" and args.month_budget_minutes
                   else allowance(args, we - ws))
        down = cov_s = mon = flagged = 0
        elapsed = 0
        for d in range(ws, min(we, today + 86400), 86400):
            elapsed += 1
            f, c = daily.get(d, (0, 0))
            if c:
                down, cov_s, mon = down + f, cov_s + c, mon + 1
            if c >= MIN_COVER and f > day_budget:
                flagged += 1
        out[key] = {"start": day_str(ws), "end": day_str(we - 86400), "days_total": (we - ws) // 86400,
                    "days_elapsed": elapsed, "days_monitored": mon, "allowed_s": allowed, "down_s": down,
                    "used_pct": round(down / allowed * 100, 1) if allowed else None,
                    "uptime": round(1 - down / cov_s, 5) if cov_s else None,
                    "flagged_days": flagged,
                    "status": "no data" if not mon else ("exceeded" if down > allowed else "within")}
    return out


def build_export(db, groups, args, now):
    today = now - now % 86400
    wins = windows(db, args, now)
    lo = min(wins["period"][0], wins["month"][0], today - 29 * 86400)
    nodes = []
    for group, eps, interval in groups:
        for node in dict.fromkeys(e[0] for e in eps):
            items, dailies = [], []
            for e in eps:
                if e[0] != node:
                    continue
                item, daily = endpoint_export(db, e[0], e[1], e[2], e[3], interval, args, now, lo)
                item["summary"] = summarize(daily, wins, args, now)
                items.append(item)
                dailies.append(daily)
            # a node's day is as bad as its worst endpoint that day (same model as the alert bot)
            node_daily = {d: (max(x[d][0] for x in dailies), max(x[d][1] for x in dailies)) for d in dailies[0]}
            lowest = min(items, key=lambda x: STAGES.index(x["stage"]))["stage"]
            nodes.append({"node": node, "group": group, "stage": lowest,
                          "summary": summarize(node_daily, wins, args, now), "endpoints": items})
    return {"schema": "api-watchtower/status-v2",
            "generated": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tool": UA, "probe": args.probe_name,
            "method": {"target_uptime": args.threshold, "own_interval_s": args.interval,
                       "observed_interval_s": args.observe_interval, "min_monitored_hours_per_day": MIN_COVER // 3600,
                       "daily_budget_s": allowance(args, 86400), "stages": list(STAGES),
                       "tiers": {"small": "block height or status", "middle": "a whole latest block",
                                 "heavy": "eth_call of about %d gas, every %d s, EVM only, not in the budget"
                                          % (args.heavy_gas, args.heavy_interval)},
                       "windows": {k: [day_str(v[0]), day_str(v[1] - 86400)] for k, v in wins.items()}},
            "nodes": nodes}


def export(args, eps, observed):
    db = open_db(args.db, cleanup=False)
    data = build_export(db, [("own", eps, args.interval), ("observed", observed, args.observe_interval)],
                        args, int(time.time()))
    text = json.dumps(data, indent=1, ensure_ascii=False)
    if not args.out:
        print(text)
        return
    tmp = args.out + ".tmp"
    with open(tmp, "w") as f:
        f.write(text + "\n")
    os.replace(tmp, args.out)  # atomic: the page never sees a half-written file
    print(f"wrote {args.out}: {len(data['nodes'])} nodes")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["run", "report", "export"])
    p.add_argument("--db", default=os.path.expanduser("~/api_watchtower.sqlite3"))
    p.add_argument("--interval", type=int, default=30, help="seconds between probe cycles")
    p.add_argument("--threshold", type=float, default=0.995, help="daily uptime target")
    p.add_argument("--stall-seconds", type=int, default=180)
    p.add_argument("--timeout", type=int, default=10)
    p.add_argument("--exclude-503", action="store_true",
                   help="treat HTTP 503 as throttled (not downtime). Default counts it as downtime (safer).")
    p.add_argument("--endpoints", help="JSON file: [[node, name, kind, url], ...] your OWN endpoints (alerts + budget)")
    p.add_argument("--observe", help="JSON file, same format: OTHER operators' public endpoints (record only, no alerts)")
    p.add_argument("--observe-url", help="URL of a public JSON list in the same format, re-read every "
                   "--reload-seconds (added to --observe; hosts must be public)")
    p.add_argument("--reload-seconds", type=int, default=600, help="how often run re-reads the observed list")
    p.add_argument("--allow-private-hosts", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--observe-interval", type=int, default=30,
                   help="seconds between probes of observed endpoints (default 30, same as your own)")
    p.add_argument("--heavy", choices=["own", "all", "off"], default="own",
                   help="heavy tier (eth_call burning --heavy-gas): own endpoints (default), all (also observed, "
                        "real load on other operators' nodes) or off")
    p.add_argument("--heavy-interval", type=int, default=300, help="seconds between heavy requests (default 300)")
    p.add_argument("--heavy-gas", type=int, default=25_000_000,
                   help="gas the heavy eth_call burns (default 25M, the usual node cap; use 50M if your nodes allow it)")
    p.add_argument("--out", help="export: write status.json here (default: print)")
    p.add_argument("--probe-name", default="probe-1", help="export: label of this probe in status.json")
    p.add_argument("--once", action="store_true", help="run a single cycle and exit")
    p.add_argument("--day", help="report for YYYY-MM-DD (UTC)")
    p.add_argument("--month-budget-minutes", type=float, default=None,
                   help="monthly downtime allowance per node in minutes "
                        "(default: (1 - threshold) of the month, e.g. 446:24 for October)")
    p.add_argument("--retries", type=int, default=1,
                   help="re-probe a failed endpoint this many times before counting it as down")
    p.add_argument("--retry-delay", type=float, default=4.0, help="seconds between a failure and its retry")
    p.add_argument("--period-months", type=int, default=3, help="length of the long period (default 3)")
    p.add_argument("--period-start", help="YYYY-MM-DD start of the long period (default: first day with data)")
    p.add_argument("--history", action="store_true", help="report: list every day of the month so far")
    args = p.parse_args()
    if not args.endpoints and not args.observe and not args.observe_url:
        p.error("give --endpoints FILE (your own nodes) and/or --observe FILE / --observe-url URL "
                "(see the *.example.json files)")
    if args.cmd == "report" and not args.endpoints:
        p.error("report needs --endpoints FILE")
    eps = [tuple(e) for e in json.load(open(args.endpoints))] if args.endpoints else []
    observed = load_observed(args, eps)
    clash = {f"{e[0]}/{e[1]}" for e in eps} & {f"{e[0]}/{e[1]}" for e in observed}
    if clash:
        p.error(f"same node/name in both lists: {sorted(clash)[:3]}")
    if args.cmd == "run":
        run(args, eps, observed)
    elif args.cmd == "export":
        export(args, eps, observed)
    else:
        db = open_db(args.db, cleanup=False)
        if args.day:
            start = int(datetime.strptime(args.day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
            ref = start
        else:
            ref = int(time.time())
            start, _ = day_bounds(ref)
        print(build_report(db, eps, args, start) + "\n\n" +
              build_month(db, eps, args, ref, history=args.history) + "\n\n" +
              build_period(db, eps, args, ref))


if __name__ == "__main__":
    main()
