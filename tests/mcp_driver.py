"""Drives fvtt.py in MCP mode over stdio the way an MCP client would.

usage: mcp_driver.py <fvtt.py> <module dir> <tool> [json arguments]
"""
import json
import subprocess
import sys

fvtt, directory, tool = sys.argv[1], sys.argv[2], sys.argv[3]
arguments = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}

process = subprocess.Popen(
    [sys.executable, fvtt, "--dir", directory, "mcp"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, encoding="utf-8", bufsize=1,
)


def send(message):
    process.stdin.write(json.dumps(message) + "\n")
    process.stdin.flush()


def receive():
    line = process.stdout.readline()
    return json.loads(line) if line.strip() else None


send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
      "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "driver", "version": "0"}}})
print("initialize ->", json.dumps(receive(), ensure_ascii=False)[:400])
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
listing = receive()
names = [t["name"] for t in listing["result"]["tools"]]
print(f"tools/list -> {len(names)} tools: {', '.join(names)}")
send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
print("ping ->", receive())
send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
answer = receive()
blocks = answer["result"]["content"]
summary = "; ".join((f"image {b['mimeType']} ({len(b['data'])} base64 chars)" if b["type"] == "image" else b["text"][:600]) for b in blocks)
print(f"tools/call {tool} -> isError={answer['result'].get('isError', False)} {summary}")
process.stdin.close()
process.wait(timeout=10)
err = process.stderr.read()
print("stderr:", err.strip()[:300] or "(empty)")
