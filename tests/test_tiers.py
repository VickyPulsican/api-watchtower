"""Tests for the request tiers. Run: python3 -m unittest discover tests  (stdlib only)."""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import api_watchtower as w  # noqa: E402


def run_evm(code_hex, gas):
    """Tiny EVM for the 9 opcodes of the heavy call: returns (gas used, ok)."""
    code = bytes.fromhex(code_hex[2:])
    st, pc, used = [], 0, 0
    while True:
        op = code[pc]
        if op == 0x63:
            st.append(int.from_bytes(code[pc + 1:pc + 5], "big")); pc += 5; used += 3
        elif op == 0x60:
            st.append(code[pc + 1]); pc += 2; used += 3
        elif op == 0x5b:
            pc += 1; used += 1
        elif op == 0x90:
            st[-1], st[-2] = st[-2], st[-1]; pc += 1; used += 3
        elif op == 0x03:
            a, b = st.pop(), st.pop(); st.append(a - b); pc += 1; used += 3
        elif op == 0x80:
            st.append(st[-1]); pc += 1; used += 3
        elif op == 0x57:
            dest, cond = st.pop(), st.pop(); used += 10
            pc = dest if cond else pc + 1
            if cond:
                assert code[dest] == 0x5b
        elif op == 0xf3:
            return used, used <= gas
        else:
            raise AssertionError(hex(op))
        if used > gas:
            return used, False


class Node(BaseHTTPRequestHandler):
    mode = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        m, md = body["method"], Node.mode
        if m == "eth_blockNumber":
            out = {"result": "0x10"}
        elif m == "eth_getBlockByNumber":
            out = {"result": None} if md.get("nomiddle") else {"result": {"hash": "0xab", "number": "0x10"}}
        else:  # eth_call
            if md.get("cap"):
                out = {"error": {"message": "gas required exceeds allowance (25000000)"}}
            elif md.get("boom"):
                out = {"error": {"message": "execution reverted"}}
            else:
                out = {"result": "0x"}
        data = json.dumps(out).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)


class Tiers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Node)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.args = SimpleNamespace(timeout=5, exclude_503=False, retries=0, retry_delay=0, heavy_gas=25_000_000,
                                   heavy="own", heavy_interval=300, interval=30)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Node.mode = {}

    def test_heavy_code_burns_about_the_asked_gas(self):
        for gas in (5_000_000, 25_000_000, 50_000_000):
            used, ok = run_evm(w.heavy_code(gas), gas)
            self.assertTrue(ok)
            self.assertLess(used, gas - 100_000)      # leaves room for the 53000 create cost and calldata
            self.assertGreater(used, gas * 0.99 - 130_000)

    def test_small_and_middle_must_both_pass(self):
        self.assertEqual(w._probe("evm", self.url, self.args)[:2], (w.OK, 16))
        Node.mode = {"nomiddle": True}
        res, h, err = w._probe("evm", self.url, self.args)
        self.assertEqual(res, w.FAIL)
        self.assertIn("middle", err)

    def test_heavy_ok_capped_and_failed(self):
        self.assertEqual(w.heavy_probe(self.url, self.args)[0], w.OK)
        Node.mode = {"cap": True}
        res, _ms, err = w.heavy_probe(self.url, self.args)
        self.assertEqual(res, w.THROTTLED)
        self.assertTrue(err.startswith("capped"))
        Node.mode = {"boom": True}
        self.assertEqual(w.heavy_probe(self.url, self.args)[0], w.FAIL)

    def test_cycle_stores_heavy_apart_and_export_shows_it(self):
        with tempfile.TemporaryDirectory() as d:
            db = w.open_db(os.path.join(d, "t.sqlite3"))
            a = self.args
            a.observe_interval = 30
            a.stall_seconds = 180
            eps = [("n1", "evm", "evm", self.url)]
            mem = {"hs": {}, "fails": {}}
            w.monitor_problem = lambda timeout=3: ""
            w.cycle(db, eps, a, mem, 1_000_000, ())
            keys = {r[0] for r in db.execute("SELECT DISTINCT ep FROM probes")}
            self.assertEqual(keys, {"n1/evm", "n1/evm#heavy"})
            h = w.heavy_export(db, "n1/evm#heavy", 30, 1_000_100)
            self.assertEqual((h["last"]["state"], h["uptime_7d"], h["runs_7d"]), ("ok", 1.0, 1))
            w.cycle(db, eps, a, mem, 1_000_030, ())  # next cycle: no heavy yet (interval 300 s)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM probes WHERE ep='n1/evm#heavy'").fetchone()[0], 1)
            a.heavy = "off"
            mem["n"] = 9
            w.cycle(db, eps, a, mem, 1_000_300, ())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM probes WHERE ep='n1/evm#heavy'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
