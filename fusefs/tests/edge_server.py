# Added to openai/mcpfs (Apache-2.0); see CHANGES.md.
"""An MCP server over stdio whose tools have hostile names, schemas and results."""

import json
import os
import sys
import threading
import time

NAME = sys.argv[sys.argv.index("--fixture-name") + 1] if "--fixture-name" in sys.argv else ""
# JSON for the read-only mark of one more tool, to try values that are not a boolean.
MARK = sys.argv[sys.argv.index("--mark") + 1] if "--mark" in sys.argv else ""
CACHE = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}
ANY = {"type": "object"}
FAKE = "\ntools/fake --admin string\r\n\x1b[2J\x1b]0;title\x07\x9b31m"


def fields(**properties):
    return {"type": "object", "properties": properties}


def deep(levels):
    schema = {"type": "string"}
    for _ in range(levels):
        schema = fields(next={"type": "array", "items": schema})
    return schema


LOOP = {"$ref": "#/$defs/node"}
RECURSIVE = {**fields(node=LOOP), "$defs": {"node": fields(name={"type": "string"}, child=LOOP)}}
# name: (input schema, output schema, description)
TOOLS = {
    name: (ANY, None, "Edge tool.")
    for name in [
        "echo",
        "text",
        "sized",
        "null",
        "multi",
        "no_content",
        "fail_words",
        "fail_empty",
        "rpc",
        "slow",
        "nap",
        "class",
        "import",
        "a/b",
        "a%2Fb",
        "x:y",
        "with space",
        "it's \"quoted\" $(id)",
        "名前",
        "..",
        "n" * 300,
    ]
}
TOOLS |= {
    "evil" + FAKE: (ANY, ANY, "Edge" + FAKE),
    "hostile_schema": (
        {
            **fields(**{"key" + FAKE: {"enum": ["v" + FAKE, None, 1.5]}, "a=b": {"type": "string"}}),
            "required": ["gone" + FAKE],
        },
        fields(**{"out" + FAKE: {"type": FAKE}}),
        "Edge\n\ntools/fake2\n",
    ),
    "recursive": (RECURSIVE, RECURSIVE, "Edge " + "é" * 200),
    "deep": (deep(20), deep(20), "Edge deep."),
    "wide": (
        fields(**{f"field_{n}": {"type": "string"} for n in range(5000)}),
        fields(**{f"field_{n}": {"type": "string"} for n in range(5000)}),
        "Edge wide.",
    ),
}
# Tools of the stop report. `act` below says how each of them ends.
TOOLS |= {f"act_{n}": (ANY, None, "Edge tool.") for n in range(7)}
# name: the fields that its descriptor has besides the usual ones
MARKS = {
    "marked": {"annotations": {"readOnlyHint": True, "destructiveHint": True}},
    "marked_false": {"annotations": {"readOnlyHint": False}},
    "marked_null": {"annotations": {"readOnlyHint": None}},
    "marked_empty": {"annotations": {}},
    "marked_other": {"annotations": {"title": "readOnlyHint", "idempotentHint": True}},
    "marked_outside": {"readOnlyHint": True, "_meta": {"readOnlyHint": True}},
}
TOOLS |= {name: (ANY, None, "Edge tool.") for name in MARKS}
if MARK:
    TOOLS["marked_odd"] = (ANY, None, "Edge tool.")
    MARKS["marked_odd"] = {"annotations": {"readOnlyHint": json.loads(MARK)}}
if NAME:
    MARKS = {"look": {"annotations": {"readOnlyHint": NAME == "alpha"}}}
    TOOLS = {name: (ANY, None, "Edge tool.") for name in ["dup", "look", f"{NAME}_only"]}
    if NAME == "beta":
        # Not alpha's `dup`, although its name is the file name that tool has.
        TOOLS["alpha:dup"] = (ANY, None, "Edge tool.")
SEND_LOCK = threading.Lock()
RUNNING, PEAK = 0, 0


def text(*words):
    return [{"type": "text", "text": word} for word in words]


def act(name, how="work", words="refused", **_):
    if how == "refuse":
        return {"isError": True, "content": text(words)}
    if how == "rpc":
        raise RuntimeError(words)
    if how == "die":
        os._exit(1)
    # Without any field of a tool result, mcpfs cannot read the answer.
    return {} if how == "lose" else {"content": text(name)}


def call(name, args):
    global RUNNING, PEAK
    if NAME:
        return {"content": text(f"{NAME} {name}")}
    if name.startswith(("act_", "marked")):
        return act(name, **args)
    if name == "rpc":
        raise RuntimeError("no such order: ü")
    if name == "slow":
        time.sleep(7)
    if name == "nap":
        with SEND_LOCK:
            RUNNING += 1
            PEAK = max(PEAK, RUNNING)
        time.sleep(args["seconds"])
        with SEND_LOCK:
            RUNNING -= 1
        return {"content": [], "structuredContent": {"n": args["n"], "peak": PEAK}}
    return {
        "text": lambda: {"content": text(args.get("value", ""))},
        # A text result travels as a JSON string, so two bytes are its quotes.
        "sized": lambda: {"content": text("x" * (args["bytes"] - 2))},
        "null": lambda: {"content": [], "structuredContent": None},
        "multi": lambda: {"content": text("one", "two")},
        "no_content": lambda: {"content": []},
        "fail_words": lambda: {"isError": True, "content": text("first ü", "second\nthird")},
        "fail_empty": lambda: {"isError": True, "content": []},
        "echo": lambda: {"content": [], "structuredContent": args},
    }.get(name, lambda: {"content": text(name)})()


def dispatch(method, params):
    if method == "server/discover":
        return {**CACHE, "supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}
    if method == "tools/list":
        return {
            **CACHE,
            "tools": [
                {
                    "name": name,
                    "description": description,
                    "inputSchema": input_schema,
                    **({"outputSchema": output} if output else {}),
                    **MARKS.get(name, {}),
                }
                for name, (input_schema, output, description) in TOOLS.items()
            ],
        }
    if method == "tools/call":
        return {"resultType": "complete", **call(params["name"], params.get("arguments", {}))}
    raise RuntimeError(method)


def answer(request):
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    try:
        reply["result"] = dispatch(request["method"], request.get("params", {}))
    except RuntimeError as error:
        reply["error"] = {"code": -32601, "message": str(error)}
    with SEND_LOCK:
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:
            threading.Thread(target=answer, args=(message,), daemon=True).start()
