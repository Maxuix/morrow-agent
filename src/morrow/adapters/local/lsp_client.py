"""Bounded stdio LSP client. Only synchronization and references leave this process.

The caller supplies an isolated source mirror and explicitly installed servers.
No package runner, shell, project command, applyEdit or executeCommand is used.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time
from collections import deque
from pathlib import Path

from morrow.core.domain import canonical_json_bytes
from morrow.core.semantic_code import SemanticUnavailable

MAX_FRAME = 8 * 1024 * 1024


class LspClient:
    def __init__(self, node, script, root: Path, *, settings, options, timeout=15.0):
        self.root, self.settings, self.timeout = root, settings, timeout
        self.options = options
        self.argv = (str(node), str(script), "--stdio")
        self.process = None
        self.buffer = bytearray()
        self.outgoing = deque()
        self.replies = {}
        self.serial = 0
        self.capabilities = {}
        self.opened = {}
        self.deadline = 0.0
        self.cancelled = None

    def _check(self):
        if self.cancelled is not None and self.cancelled.is_set():
            raise SemanticUnavailable("cancelled")
        if time.monotonic() >= self.deadline:
            raise SemanticUnavailable("timeout")
        if self.process is None or self.process.poll() is not None:
            raise SemanticUnavailable("server_exited")

    def _queue(self, message):
        raw = canonical_json_bytes({"jsonrpc": "2.0", **message})
        if len(raw) > MAX_FRAME or len(self.outgoing) >= 128:
            raise SemanticUnavailable("protocol_budget")
        self.outgoing.append(memoryview(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw))

    def _receive(self):
        while b"\r\n\r\n" in self.buffer:
            split = self.buffer.index(b"\r\n\r\n")
            if split > 4096:
                raise SemanticUnavailable("protocol_budget")
            headers = self.buffer[:split].decode("ascii").split("\r\n")
            lengths = [
                int(h.split(":", 1)[1]) for h in headers if h.lower().startswith("content-length:")
            ]
            if len(lengths) != 1 or not 0 <= lengths[0] <= MAX_FRAME:
                raise SemanticUnavailable("protocol_budget")
            end = split + 4 + lengths[0]
            if len(self.buffer) < end:
                break
            message = json.loads(self.buffer[split + 4 : end])
            del self.buffer[:end]
            if not isinstance(message, dict):
                raise SemanticUnavailable("protocol")
            if "method" in message and "id" in message:
                if message["method"] == "workspace/configuration":
                    entries = message.get("params", {}).get("items", [])
                    if not isinstance(entries, list) or len(entries) > 100:
                        raise SemanticUnavailable("protocol_budget")
                    values = []
                    for entry in entries:
                        value = self.settings
                        for part in entry.get("section", "").split("."):
                            value = value.get(part, {}) if part else value
                        values.append(value)
                    self._queue({"id": message["id"], "result": values})
                else:
                    self._queue(
                        {
                            "id": message["id"],
                            "error": {
                                "code": -32601,
                                "message": "Read-only client does not support this request",
                            },
                        }
                    )
            elif "id" in message:
                if message["id"] != self.serial:
                    continue
                self.replies[message["id"]] = message
        if len(self.buffer) > MAX_FRAME + 4096:
            raise SemanticUnavailable("protocol_budget")

    def _io(self):
        self._check()
        read = self.process.stdout.fileno()
        write = self.process.stdin.fileno()
        readable, writable, _ = select.select([read], [write] if self.outgoing else [], [], 0.05)
        if read in readable:
            chunk = os.read(read, 65536)
            if not chunk:
                raise SemanticUnavailable("server_exited")
            self.buffer.extend(chunk)
            self._receive()
        if write in writable and self.outgoing:
            value = self.outgoing[0]
            size = os.write(write, value[:65536])
            if size == len(value):
                self.outgoing.popleft()
            else:
                self.outgoing[0] = value[size:]

    def _flush(self):
        while self.outgoing:
            self._io()

    def notify(self, method, params):
        self._queue({"method": method, "params": params})
        self._flush()

    def request(self, method, params):
        if method not in {
            "initialize",
            "shutdown",
            "textDocument/references",
            "textDocument/definition",
        }:
            raise SemanticUnavailable("unsupported_method")
        self.serial += 1
        identifier = self.serial
        self._queue({"id": identifier, "method": method, "params": params})
        while identifier not in self.replies:
            self._io()
        response = self.replies.pop(identifier)
        if "error" in response:
            raise SemanticUnavailable(
                "unsupported_references" if method == "textDocument/references" else "server_error"
            )
        return response.get("result")

    def start(self, cancelled=None):
        self.cancelled = cancelled
        self.deadline = time.monotonic() + self.timeout
        if cancelled is not None and cancelled.is_set():
            raise SemanticUnavailable("cancelled")
        if self.process is not None:
            self._check()
            return
        if os.name != "posix":
            raise SemanticUnavailable("unsupported_platform")
        # Deliberately omit the user's environment, PATH, PYTHONPATH and credentials.
        # Servers use Node's absolute executable; no interpreter/package discovery.
        self.process = subprocess.Popen(
            self.argv,
            cwd=self.root,
            env={"HOME": str(self.root), "PATH": "/nonexistent", "LANG": "C.UTF-8"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)
        result = self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": self.root.as_uri(),
                "workspaceFolders": [{"uri": self.root.as_uri(), "name": "source-mirror"}],
                "capabilities": {
                    "general": {"positionEncodings": ["utf-16"]},
                    "workspace": {"configuration": True},
                    "textDocument": {"synchronization": {"didSave": True}},
                },
                "initializationOptions": self.options,
            },
        )
        if not isinstance(result, dict):
            raise SemanticUnavailable("protocol")
        self.capabilities = result.get("capabilities", {})
        if self.capabilities.get("positionEncoding", "utf-16") != "utf-16":
            raise SemanticUnavailable("unsupported_encoding")
        self.notify("initialized", {})
        self.notify("workspace/didChangeConfiguration", {"settings": self.settings})

    def sync(self, changed, deleted, target):
        events = [{"uri": (self.root / path).as_uri(), "type": 2} for path in changed]
        events.extend({"uri": (self.root / path).as_uri(), "type": 3} for path in deleted)
        for start in range(0, len(events), 100):
            self.notify("workspace/didChangeWatchedFiles", {"changes": events[start : start + 100]})
        for path in deleted:
            if path in self.opened:
                self.notify(
                    "textDocument/didClose", {"textDocument": {"uri": (self.root / path).as_uri()}}
                )
                del self.opened[path]
        for path in dict.fromkeys((*self.opened, *changed, target)):
            if path in deleted or (path in self.opened and path not in changed):
                continue
            uri = (self.root / path).as_uri()
            text = (self.root / path).read_text(encoding="utf-8-sig")
            version = self.opened.get(path, 0) + 1
            if path not in self.opened:
                language = (
                    "python"
                    if path.endswith(".py")
                    else "typescriptreact"
                    if path.endswith(".tsx")
                    else "javascript"
                    if path.endswith((".js", ".jsx"))
                    else "typescript"
                )
                self.notify(
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": uri,
                            "languageId": language,
                            "version": version,
                            "text": text,
                        }
                    },
                )
            else:
                self.notify(
                    "textDocument/didChange",
                    {
                        "textDocument": {"uri": uri, "version": version},
                        "contentChanges": [{"text": text}],
                    },
                )
            self.opened[path] = version

    def references(self, target, position):
        if not self.capabilities.get("referencesProvider"):
            raise SemanticUnavailable("unsupported_references")
        result = self.request(
            "textDocument/references",
            {
                "textDocument": {"uri": (self.root / target).as_uri()},
                "position": position,
                "context": {"includeDeclaration": False},
            },
        )
        if result is None:
            raise SemanticUnavailable("incomplete_references")
        if not isinstance(result, list) or len(result) > 10_000:
            raise SemanticUnavailable("reference_budget")
        return result

    def close(self):
        process = self.process
        if process is None:
            return
        try:
            self.cancelled = None
            self.deadline = time.monotonic() + 1.0
            if process.poll() is None:
                self.request("shutdown", None)
                self.notify("exit", {})
                process.wait(timeout=0.5)
        except (SemanticUnavailable, OSError, ValueError, subprocess.TimeoutExpired):
            pass
        self.process = None
        # Closing the owned process group also drains tsserver children after a crash.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                break
            except PermissionError:
                if process.poll() is None:
                    process.kill()
                break
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=0.5)
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()
