# Changes from openai/mcpfs

This project is a modified version of [openai/mcpfs](https://github.com/openai/mcpfs), commit
`48b359f`, 1 December 2026. This list is the notice of changed files that the Apache License 2.0
asks for in section 4(b). Changed and added source files also say so at the top.

## What behaves differently

- `search` prints each tool's options, the shape of its result and the first sentence of its
  description. `--paths` gives the original output, one path per line.
- A tool's `--help` is shorter. `--help=full` prints the original page.
- New: `run`, in the root of every mount that has tools. It runs one Python program that can call
  many tools. A server named `run` gets the `~server-` prefix, as other reserved names do.
- When a `run` program stops on an error, `run` says which calls were already made. Tool files
  that their server marks as read-only have the attribute `user.mcp.read_only`.
- `search` and `--help` show line separators and direction controls as escapes.

## Changed files

- `vfs/src/search.rs`, `vfs/src/tool.rs`, `vfs/src/tool.sh`: the new `search` and `--help` output.
- `vfs/src/tool/help.rs`: visibility, and escapes for control characters.
- `vfs/src/tree.rs`, `vfs/src/session.rs`: add `run` to the mount and reserve its name.
  `tree.rs` also sets `user.mcp.read_only`.
- `README.md`: new. The original text moved to `docs/reference.md` and was updated.

## Added files

- `vfs/src/run.py`: the `run` command.
- `vfs/src/tool/signature.rs`: the one-line tool signatures.
- `fusefs/tests/edge.py`, `fusefs/tests/edge_server.py`: edge cases on a live mount with hostile tools.
- `docs/`: the diagrams, their Excalidraw sources and the reference.
- `CHANGES.md`: this list.

## Changed tests

- `vfs/src/tool/tests.rs`: `manual_formats_input_and_output_as_text`,
  `script_starts_with_readable_metadata_comments` and `literal_metadata_and_missing_output` now use
  `--help=full`. New unit tests were added here and in `vfs/src/search.rs`.
- `fusefs/tests/mounted.py`: `run_search` passes `--paths`, root listings expect `run`, and there are
  new live checks of `run`.
- `fusefs/tests/linux_mount.rs`: also runs the edge cases.
- `virtiofs/tests/vhost_user.rs`: the root listing expects `run`.

## Names that did not change

The commands (`mcpfs`, `mcpfs-fusefs`, `mcpfs-virtiofs`), the crates, the environment variables and
the `user.mcp.*` attributes keep their original names.
