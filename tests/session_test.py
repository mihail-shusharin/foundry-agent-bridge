"""A bridge that stays up through everything a long session meets: a world reload, a client that
leaves without a word, a page whose timers do not run, and commands nobody came to fetch.

usage: session_test.py <sandbox module dir>
"""
import json
import os
import sys
import time

os.environ["FVTT_BRIDGE_DIR"] = sys.argv[1]
sys.path.insert(0, os.path.join(sys.argv[1], "tools"))
import fvtt  # noqa: E402

results = []


def report(label, ok, detail=""):
    results.append(bool(ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}", flush=True)


def wait_until(predicate, timeout):
    """Returns (seconds waited, did it happen)."""
    started = time.perf_counter()
    while time.perf_counter() - started < timeout:
        if predicate():
            return time.perf_counter() - started, True
        time.sleep(0.05)
    return time.perf_counter() - started, False


def call_until_ok(bridge, timeout, op="status"):
    """Call until it succeeds: returns (seconds, data or None)."""
    started = time.perf_counter()
    deadline = started + timeout
    while time.perf_counter() < deadline:
        remaining = max(1.0, deadline - time.perf_counter())
        try:
            result = bridge.call(op, None, min(remaining, 12.0))
        except (fvtt.TimedOut, fvtt.NotConnected):
            continue
        if result.get("ok"):
            return time.perf_counter() - started, result.get("data")
    return time.perf_counter() - started, None


def age_beacon(ms=150_000):
    """Make the beacon on disk look old, the way it does after a long session."""
    beacon = fvtt.read_beacon()
    beacon["ts"] = int(time.time() * 1000) - ms
    fvtt.write_json(fvtt.beacon_path(), beacon)
    return beacon["nonce"]


FAREWELL_BLOCKED = """
  navigator.sendBeacon = () => false;
  window.fetch = ((real) => (url, options) => String(url).includes("/bye")
    ? Promise.reject(new Error("blocked")) : real(url, options))(window.fetch);
  setTimeout(() => location.reload(), 100); return "reloading";"""

bridge, owns = fvtt.connect(30)
try:
    # ---- A. the world reloads and says goodbye ----------------------------------------------- #
    secs, data = call_until_ok(bridge, 30)
    report("A1 connected", data is not None, f"({secs:.1f}s)")
    nonce = fvtt.read_beacon()["nonce"]
    result = bridge.call("eval", {"code": 'setTimeout(() => location.reload(), 100); return "reloading";'}, 10)
    report("A2 world reload requested from inside", result.get("ok") and result.get("data") == "reloading")
    secs, gone = wait_until(lambda: not bridge.hello.is_set(), 8)
    report("A3 the bridge knows at once that the client left", gone, f"({secs:.2f}s)")
    report("A4 and offers a fresh beacon", fvtt.read_beacon()["nonce"] != nonce)
    secs, data = call_until_ok(bridge, 120)
    report("A5 the next call succeeds after the reload", data is not None, f"({secs:.1f}s)")

    # ---- B. the client leaves without a word, and the beacon has gone stale ------------------- #
    nonce = age_beacon()
    result = bridge.call("eval", {"code": FAREWELL_BLOCKED}, 10)
    report("B1 reload without a farewell requested", result.get("ok"), f"beacon aged 150 s, nonce {nonce[:8]}")
    secs, gone = wait_until(lambda: not bridge.hello.is_set(), 60)
    report("B2 the bridge notices the silence on its own", gone, f"({secs:.1f}s after the page left)")
    report("B3 and renews the stale beacon", fvtt.read_beacon()["nonce"] != nonce)
    secs, data = call_until_ok(bridge, 120)
    report("B4 the returning client is served", data is not None, f"({secs:.1f}s)")

    # ---- C. the page's timers do not run (hidden or covered window) --------------------------- #
    result = bridge.call("eval", {"code": """
      window.__realTimers = {setTimeout, clearTimeout, setInterval, clearInterval};
      window.setTimeout = () => 1; window.clearTimeout = () => {};
      window.setInterval = () => 1; window.clearInterval = () => {};
      return "frozen";"""}, 10)
    report("C1 page timers frozen", result.get("ok") and result.get("data") == "frozen")
    moved = bridge.call("moveToken", {"token": "Goblin", "x": 5, "y": 4, "scene": "Tavern"}, 20)
    report("C2 moveToken still answers at once", moved.get("ok") and (moved["data"]["x"], moved["data"]["y"]) == (5, 4),
           f"({moved.get('ms')} ms in the module)")
    looked = bridge.call("nav", {"x": 3, "y": 2, "zoom": 1}, 20)
    report("C3 nav still comes back", looked.get("ok"), f"({looked.get('ms')} ms in the module, settled={looked.get('data', {}).get('settled')})")
    bridge.stop()                                    # ends the session; the page cannot use a timer to notice
    bridge, owns = fvtt.connect(30)                  # a new bridge with a new nonce
    secs, data = call_until_ok(bridge, 30)
    report("C4 a new bridge is found without page timers", data is not None, f"({secs:.1f}s)")

    # ---- D. a command nobody fetched must not run later --------------------------------------- #
    result = bridge.call("eval", {"code": 'Object.assign(window, window.__realTimers); return "restored";'}, 10)
    report("D0 page timers restored", result.get("ok") and result.get("data") == "restored")
    nonce = age_beacon()
    result = bridge.call("eval", {"code": FAREWELL_BLOCKED}, 10)
    time.sleep(1.0)                                  # the page is gone; the bridge does not know yet
    marker = f"LATE-CHECK-{int(time.time())}"
    started = time.perf_counter()
    try:
        bridge.call("sendChat", {"content": marker}, 3)
        timed_out = False
    except fvtt.TimedOut:
        timed_out = True
    report("D1 a command with no client gives up after its timeout", timed_out, f"({time.perf_counter() - started:.1f}s)")
    secs, data = call_until_ok(bridge, 120)
    report("D2 the client comes back", data is not None, f"({secs:.1f}s)")
    time.sleep(2.0)                                  # give a wrongly kept command every chance to show up
    log = bridge.call("getChatLog", {"limit": 50})
    report("D3 the given-up command never ran later", log.get("ok") and marker not in json.dumps(log.get("data")))
finally:
    if owns:
        try:
            bridge.stop()
        except Exception:
            pass
    # leave the page in a sane state: reload it through whatever bridge is up, or just report
    print("note: reload the game tab to restore its timers")

print(f"\n{sum(results)} checks passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
