"""Scripted local stdio peer for protocol and lifecycle tests; never a production backend."""

import json
import sys


def read():
    headers = {}
    while line := sys.stdin.buffer.readline():
        if line == b"\r\n":
            break
        key, value = line.decode().split(":", 1)
        headers[key.lower()] = value.strip()
    if not headers:
        raise EOFError
    return json.loads(sys.stdin.buffer.read(int(headers["content-length"])))


def send(value):
    raw = json.dumps({"jsonrpc": "2.0", **value}, ensure_ascii=False).encode()
    sys.stdout.buffer.write(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
    sys.stdout.buffer.flush()


mode, root = "ok", ""
try:
    while True:
        message = read()
        method = message.get("method")
        if method == "initialize":
            mode = message["params"]["initializationOptions"].get("mode", "ok")
            root = message["params"]["rootUri"]
            send({"id": 900, "method": "workspace/applyEdit", "params": {"edit": {}}})
            denied = read()
            if "error" not in denied:
                raise RuntimeError("write request must be refused")
            send(
                {
                    "id": message["id"],
                    "result": {"capabilities": {"referencesProvider": mode != "unsupported"}},
                }
            )
        elif method == "textDocument/references":
            if mode == "crash":
                sys.exit(3)
            if mode == "timeout":
                continue
            if mode == "malformed":
                sys.stdout.buffer.write(b"Content-Length: -1\r\n\r\n")
                sys.stdout.buffer.flush()
                continue
            send(
                {
                    "id": message["id"],
                    "result": [
                        {
                            "uri": root + "/use.py",
                            "range": {
                                "start": {"line": 0, "character": 0},
                                "end": {"line": 0, "character": 4},
                            },
                        }
                    ],
                }
            )
        elif method == "shutdown":
            send({"id": message["id"], "result": None})
        elif method == "exit":
            break
except EOFError:
    pass
