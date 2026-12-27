#!/usr/bin/env python3
# Added to openai/mcpfs (Apache-2.0); see CHANGES.md.
"""Run one Python program that calls the tools of this mcpfs mount."""

import fcntl
import json
import os
import select
import signal
import sys
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

# Linux ioctl numbers of the invocation ABI. See ioctl/src/lib.rs.
APPEND, RUN, NEXT = 0x50004D70, 0x4D71, 0x90004D72
FRAME = 4096
TOOLS = os.path.join(os.path.dirname(os.path.realpath(__file__)), "tools")
HELP = """usage: run [FILE | -] [ARG...]

Run a Python program that calls the tools of this mount. Reads stdin by default.

  tools.NAME(**args)     call a tool; returns parsed JSON, or str for text
  call("NAME", **args)   the same, for any tool name
  each(function, items)  run up to 8 at a time; returns results in order
  ToolError              raised when a tool fails

Print only what you need. Same rights as running the tools: not a sandbox.

Example:
  run <<'EOF'
  orders = tools.list_orders(status="paid")["items"]
  full = each(lambda o: tools.get_order(id=o["id"]), orders)
  print(sum(o["total_cents"] for o in full))
  EOF"""

# What the program has done, for the report when it stops. Tools are kept as their files.
LOCK = threading.Lock()
SENT = {}  # calls without a known outcome, oldest first: token -> tool
DONE = {}  # tool -> (successes, arguments of the last one), the latest success at the end


class ToolError(Exception):
    pass


def tool_name(path):
    try:
        return os.getxattr(path, "user.mcp.name").decode()
    except OSError:
        return None


def find(name):
    """Accept a file name in tools/ or the server's own name for a tool."""
    # A merged mount has server directories. There a file name says which server is meant.
    with os.scandir(os.path.dirname(TOOLS)) as root:
        merged = any(e.is_dir() and e.name not in ("resources", "skills", "tools") for e in root)
    path = os.path.join(TOOLS, name)
    plain = "/" not in name and name not in ("", ".", "..") and os.path.isfile(path)
    if plain and (merged or tool_name(path) == name):
        return path
    matches = [entry.path for entry in os.scandir(TOOLS) if tool_name(entry.path) == name]
    if plain and matches:  # one tool's own name is another tool's file name
        other, file = tool_name(path), os.path.basename(matches[0])
        raise ToolError(f"ambiguous tool {name}: its own name or a file name, use {other} or {file}")
    if len(matches) == 1:
        return matches[0]
    if plain and not matches:
        return path
    found = ", ".join(sorted(os.path.basename(match) for match in matches))
    raise ToolError(f"ambiguous tool {name}: use {found}" if found else f"no tool named {name}")


def call(name, /, **args):
    data = json.dumps(args, allow_nan=False, ensure_ascii=False).encode()
    path, token = find(name), object()
    with open(path, "rb", buffering=0) as tool:
        for start in range(0, len(data), FRAME - 4):
            chunk = data[start : start + FRAME - 4]
            frame = len(chunk).to_bytes(4, "little") + chunk
            fcntl.ioctl(tool, APPEND, bytearray(frame.ljust(FRAME, b"\0")))
        with LOCK:
            SENT[token] = path
        while True:
            try:
                # An integer argument makes Python release the GIL while the tool runs.
                status = fcntl.ioctl(tool, RUN, 0)
                break
            except BlockingIOError:  # virtio-fs runs a limited number of calls at once
                time.sleep(0.05)
        result = bytearray()
        frame = bytearray(FRAME)
        while True:
            fcntl.ioctl(tool, NEXT, frame)
            length = int.from_bytes(frame[:4], "little")
            if not length:
                break
            result += frame[4 : 4 + length]
    value = json.loads(result)
    if status != 2:
        with LOCK:
            del SENT[token]
            DONE[path] = (DONE.pop(path, (0,))[0] + 1, data)
        return value
    # A tool's own error or a server's refusal changed nothing. Other errors leave that open.
    if "error" not in value or value["error"]["message"].startswith("Mcp error: "):
        with LOCK:
            del SENT[token]
    if "error" in value:
        raise ToolError(value["error"]["message"])
    words = [block["text"] for block in value.get("content", []) if block.get("type") == "text"]
    raise ToolError("\n".join(words) or json.dumps(value))


def each(function, items):
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(function, items))


class Tools:
    def __getattr__(self, name):
        return lambda **args: call(name, **args)


def stdout_closed():
    poller = select.poll()
    poller.register(1, 0)  # errors and hang-ups are reported without being asked for
    return any(events & (select.POLLERR | select.POLLHUP) for _, events in poller.poll(0))


def writes(path):
    try:
        return os.getxattr(path, "user.mcp.read_only") != b"true"
    except OSError:
        return True


def names(counts):
    words = [f"{os.path.basename(path)} {count}" for path, count in counts.items()]
    more = f" and {len(words) - 5} more" if len(words) > 5 else ""
    return ", ".join(words[:5]) + more


def report():
    """Say what was already done, so that running the program again does not repeat it."""
    with LOCK:
        sent, done = list(SENT.values()), list(DONE.items())
    done = {path: entry for path, entry in reversed(done) if writes(path)}
    unknown = Counter(filter(writes, reversed(sent)))
    parts = []
    if done:
        path, (_, data) = next(iter(done.items()))
        items = json.loads(data).items()
        text = ", ".join(f"{repr(key)[1:-1]}={value!r}" for key, value in items)
        text = text[:120] + "..." if len(text) > 120 else text
        counts = names({path: count for path, (count, _) in done.items()})
        parts.append(f"Already done before this error, and not undone: {counts}.")
        parts.append(f"Last: {os.path.basename(path)}({text}).")
    if unknown:
        parts.append(f"Unknown, may have happened: {names(unknown)}.")
    if parts:
        print(" ".join(parts), file=sys.stderr)
        print("Check what changed before running this again.", file=sys.stderr)


def main():
    args = sys.argv[1:] or ["-"]
    if args[0] in ("-h", "--help"):
        print(HELP)
        return
    filename, source = "<stdin>", ""
    scope = dict(__name__="__main__", tools=Tools(), call=call, each=each, ToolError=ToolError)
    sys.argv = args
    # Imports resolve as they do for `python3 FILE`, not from the mount root.
    sys.path[0] = "" if args[0] == "-" else os.path.dirname(os.path.abspath(args[0]))
    try:
        try:
            if args[0] == "-":
                source = sys.stdin.read()
            else:
                filename = args[0]
                scope["__file__"] = os.path.abspath(filename)
                with open(filename, encoding="utf-8-sig") as file:
                    source = file.read()
            exec(compile(source, filename, "exec", dont_inherit=True), scope)
        finally:
            if sys.stdout and not sys.stdout.closed:
                sys.stdout.flush()  # a closed pipe shows up here, not at exit
    except Exception as error:
        if isinstance(error, BrokenPipeError) and stdout_closed():
            # Our reader went away: end as other Unix tools do, without a traceback.
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGPIPE)
        trace = traceback.extract_tb(error.__traceback__)
        lines = [frame.lineno for frame in trace if frame.filename == filename]
        if isinstance(error, SyntaxError) and error.filename == filename:
            lines = [error.lineno]
        if lines:
            text = "".join(source.split("\n")[lines[-1] - 1 : lines[-1]]).strip()
            print(f"line {lines[-1]}: {text}", file=sys.stderr)
        # Notes would otherwise take the place of the error's own line.
        notes = getattr(error, "__notes__", [])
        if notes:
            del error.__notes__
        print(traceback.format_exception_only(type(error), error)[-1].rstrip(), file=sys.stderr)
        for note in notes:
            print(note, file=sys.stderr)
        report()
        sys.exit(1)


main()
