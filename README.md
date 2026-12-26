# toolmount

toolmount turns the tools of your MCP servers into files in one Linux folder. An AI agent with a shell can then search the tools, call them like normal commands, and combine many calls in one small program.

> toolmount is a modified version of [openai/mcpfs](https://github.com/openai/mcpfs) (Apache-2.0). It is not an OpenAI product, and OpenAI does not endorse it. [CHANGES.md](CHANGES.md) lists every change. The commands and crates keep their original names, so you will type `mcpfs-fusefs`.

**This is a developer demo, not ready for production. Only connect MCP servers you trust.**

## The problem it solves

An agent that is connected to several MCP servers often gets every tool description in its context, before it does any work. Each tool result goes into the context too, also when the agent only needs one number from it. Both cost tokens, and every extra step takes time.

With toolmount the agent only looks up the tools it needs. Large results can stay in a program, and only the answer comes back.

**Use it when**

- your agent can run shell commands on Linux
- you have many tools, or several MCP servers
- tasks need many results: paging through lists, joining two sources, adding things up

**Do not use it when**

- the agent has no shell, or you are not on Linux
- you have a handful of tools and simple questions: plain MCP is less to set up
- you do not trust the servers, or you need a sandbox

## How it works

1. You start toolmount with a list of MCP servers. It asks each one what it offers, once.
2. It shows the result as a read-only folder. Each tool is a file you can run.
3. The agent runs `search` to find a tool and see how to call it.
4. For one call, it runs the tool's file. For many calls, it sends one Python program to `run`.
5. toolmount passes each call to the right MCP server and prints the answer.

![An AI agent sends commands to a Linux shell. The shell uses search, the tool files and run in the mounted folder. The folder passes MCP calls to three servers: shop, support and projects.](docs/how-it-works.png)

## Quick start

You need Linux with FUSE 3 (`fusermount3` and access to `/dev/fuse`), Bash, Python 3.9 or newer, Rust with Cargo, a C compiler, `pkg-config` and the OpenSSL development headers.

Build it:

```sh
cargo build --workspace --locked --release
```

On a machine with little memory, put `CARGO_BUILD_JOBS=2` in front. With four jobs and 1.5 GB, linking the tests ran out of memory here.

Mount the two small test servers that come with this repository. The command stays in the foreground:

```sh
mkdir -p /tmp/mytools
target/release/mcpfs-fusefs mount /tmp/mytools \
  --server alpha stdio:// --command python3 "$PWD/tests/mcp_server.py" --fixture-name alpha \
  --server beta stdio:// --command python3 "$PWD/tests/mcp_server.py" --fixture-name beta
```

In a second terminal:

```console
$ ls /tmp/mytools
alpha
beta
resources
run
search
skills
tools

$ /tmp/mytools/tools/beta_only --foo 9
{"fixture":"beta:beta_only","foo":9}

$ /tmp/mytools/run <<'END'
a = call("alpha:do_stuff", foo=7)
b = call("beta:do_stuff", foo=8)
print(a["foo"] + b["foo"])
END
15

$ fusermount3 -u /tmp/mytools
```

For your own servers, replace the `--server` parts:

- a remote server: `--server NAME https://host.example/mcp`
- a local program: `--server NAME stdio:// --command program arg1 arg2`

Then tell your agent where the folder is, for example: "Tools are in /tmp/mytools. `/tmp/mytools/search WORD` finds them."

Tokens, single-server mounts, virtual machines and every option are in the [reference](docs/reference.md).

## What we changed

The examples below are real output from a mount with three made-up servers (shop, support, projects) and 60 tools. Those servers belong to our test setup and are not in this repository.

### 1. `search` shows how to call what it finds

The original prints only the path, so the agent has to open the file or its help next. This version adds the options, the shape of the result and one sentence:

```console
$ ./search --tools "list orders"
tools/list_orders [--customer_id string] [--date_from string] [--date_to string] [--page integer] [--page_size integer] [--status pending|paid|shipped|delivered|cancelled] -> {items: [{customer_id, date, id, status, total_cents}], page, pages, total}
  List orders, oldest first, optionally filtered by status, customer or order date.
```

After the matches it also prints a short hint about `run`, left out here. `--paths` gives the original output: `tools/list_orders`.

![A search for "list orders" gives three things: the name to call, the options to pass, and the shape of the result.](docs/search.png)

### 2. `--help` is shorter

`tools/list_orders --help` prints the description, one usage line, the options and the result: 945 characters instead of 1,245. No part of the schema is dropped. `--help=full` prints the original page.

### 3. `run`: many calls in one program

`run` takes a Python program in which every tool is a function. This one asks two servers which gold customers in France have an open support ticket:

```console
$ ./run <<'END'
def every(tool, **filters):
    first = tool(page=1, page_size=50, **filters)
    rest = each(lambda n: tool(page=n, page_size=50, **filters), range(2, first["pages"] + 1))
    return [row for page in [first, *rest] for row in page["items"]]

gold = every(tools.list_customers, country="FR", tier="gold")
waiting = {t["customer_id"] for t in every(tools.list_tickets, status="open")}
for c in gold:
    if c["id"] in waiting:
        print(c["id"], c["name"])
END
C-1005 Olga Garcia
C-1010 Jonas Eklund
C-1139 Hugo Jensen
C-1156 Sami Petrov
C-1159 Olga Novak
```

The program made four tool calls. Their results are 26,528 bytes together. The agent sees 95 bytes.

![Top: the agent makes four separate calls, for customers and three pages of tickets. Bottom: the agent makes one call to a run program, which gets the customers and tickets and joins them.](docs/calls-vs-run.png)

- `tools.NAME(arg=value)` calls a tool. `call("NAME", arg=value)` does the same for names that are not valid in Python.
- `each(function, items)` makes up to eight calls at the same time and keeps the order.
- A failed tool raises `ToolError` with the server's message.

## Results

We compared this version with the original on twelve tasks and 60 made-up tools, using Claude Haiku 5.5 and Claude Sonnet. That is 336 runs, and a script checked every answer. The plan was written down before the first run.

**Correct answers did not get worse: every answer was right in both versions.** The agent also needed fewer tool calls.

| Average per task | Haiku, original | Haiku, toolmount | Sonnet, original | Sonnet, toolmount |
| --- | --- | --- | --- | --- |
| Right answers | 96 of 96 | 96 of 96 | 72 of 72 | 72 of 72 |
| Tool calls by the agent | 4.41 | **3.25** (26% fewer) | 3.29 | **2.51** (24% fewer) |
| Tokens | 33,700 | **23,080** (32% fewer) | 21,080 | **16,720** (21% fewer) |
| Cost, USD | 0.00191 | **0.00129** (33% lower) | 0.0168 | **0.0128** (24% lower) |

One tool call here is one shell command sent by the agent. One command can reach several MCP tools, for example through `run`. We did not count the requests that reached the servers. Tokens are input, cache and output together.

Tool calls by the agent, for each kind of task:

| Kind of task | Haiku, original | Haiku, toolmount | Sonnet, original | Sonnet, toolmount |
| --- | --- | --- | --- | --- |
| Look up one thing | 3.8 | 2.7 | 3.0 | 2.0 |
| Filter a list | 3.6 | 2.4 | 3.0 | 2.0 |
| Join two sources | 5.1 | 3.6 | 3.0 | 2.2 |
| Loop over many items | 5.2 | 3.8 | 3.2 | 2.1 |
| Handle an error | 4.1 | 3.0 | 3.0 | 2.9 |
| Change something | 4.8 | 4.0 | 4.6 | 3.9 |

### What these numbers do not show

- **No proof of better answers.** Both versions already got every task right. So the test shows no loss on these tasks, but it cannot show a gain.
- **One test set.** The tools are made up and the servers are local and fast. Your numbers will differ. If we allow for other tasks of the same kinds, the token saving is somewhere between 18% and 44% with Haiku, and between 14% and 27% with Sonnet.
- **`run` helps with joins and loops, not with everything.** By itself it did nothing for quick lookups.
- **`run` made error tasks worse with Haiku.** They used about 11% more tokens than our version without `run`. They still used fewer than the original.
- **The original can win.** On one error task Sonnet used about 2,100 tokens more with toolmount. In an earlier, smaller test, so did a quick lookup, by about 2,000 tokens. That test showed smaller savings overall: 23% with Haiku and 11% with Sonnet.

## Security

- **`run` is not a sandbox.** The program is ordinary Python with your user's rights. Anyone who can run the mounted tools can also do whatever your MCP servers allow.
- **"Read-only" is about the files.** The tools themselves can still change data on the servers.
- **Only connect servers you trust.** Their names and descriptions are read as soon as you mount them, and they end up in front of your agent.
- **Use `https://` when you use a token.** With `http://` it is sent in the clear.

Not tested: `run` inside a virtual machine over virtio-fs, and `run` on Python 3.9, the oldest version it is written for. We tested on Debian 13 (arm64) with Python 3.13.

## Run the tests

```sh
cargo test --workspace --locked
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
```

The live test needs `/dev/fuse` and `fusermount3`:

```sh
cargo test --locked -p mcpfs-fusefs --test linux_mount -- --ignored
```

The last full run passed: 78 workspace tests and 2 live mount tests, plus the format and clippy checks.

## Licence

[Apache License 2.0](LICENSE), the same as the original. Original work: Copyright 2026, OpenAI, see [NOTICE](NOTICE). Changed files are marked and listed in [CHANGES.md](CHANGES.md).
