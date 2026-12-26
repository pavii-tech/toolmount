# Added to openai/mcpfs (Apache-2.0); see CHANGES.md.
"""Edge cases of `run` and `search` on a live mount of edge_server.py."""

import ast
import json
import os
import re
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from edge_server import TOOLS
from mounted import mounted

CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def setUpModule():
    global tmp, root, merged
    tmp = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    root = unittest.enterModuleContext(mounted(tmp / "edge mount"))
    merged = unittest.enterModuleContext(mounted(tmp / "merged", named_servers=("alpha", "beta")))


def run(program="", *args, mount=None, **options):
    command = [(mount or root) / "run", *args]
    options = {"capture_output": True, "text": True, "timeout": 60, **options}
    return subprocess.run(command, input=program, **options)


def search(*args, mount=None):
    return subprocess.check_output([(mount or root) / "search", *args], timeout=20).decode()


class Case(unittest.TestCase):
    maxDiff = 2000

    def check(self, program, expected, **options):
        """The program must print the expected value, as Python shows it."""
        result = run(textwrap.dedent(program), **options)
        self.assertEqual((result.stderr, result.returncode), ("", 0))
        self.assertEqual(result.stdout, f"{expected}\n")

    def check_error(self, program, stderr, status=1, *args):
        result = run(textwrap.dedent(program), *args)
        self.assertEqual((result.stderr, result.returncode), (stderr, status))
        return result.stdout


class Results(Case):
    def test_kinds_of_result(self):
        self.check(
            """
            words = [tools.multi(), tools.no_content(), tools.null(), tools.text(value="")]
            print([[block["text"] for block in words[0]], *words[1:]])
            """,
            [["one", "two"], [], None, ""],
        )

    def test_text_that_looks_like_json_stays_text(self):
        self.check('print(repr(tools.text(value="[1]")))', repr("[1]"))

    def test_values_survive_the_round_trip(self):
        value = {
            "text": "é 🐎 \u2028 \x00 \x1b \" \\ \r\n",
            "numbers": [2**53 + 1, 2**64 - 1, -(2**63), 0.1, 1e300],
            "name": "a parameter of call",
            "self": None,
            "class": {"": [True, []]},
        }
        self.check(
            f"value = {value!r}\nprint(call('echo', **value) == value == tools.echo(**value))", True
        )

    def test_unicode_in_program_and_output_without_a_utf8_locale(self):
        self.check(
            'print(tools.text(value="é 🐎 名前"))',
            "é 🐎 名前",
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            encoding="utf-8",
        )

    def test_arguments_around_one_and_two_frames(self):
        # 4092 bytes of JSON fill one frame exactly.
        self.check(
            """
            import json
            overhead = len(json.dumps({"value": ""}))
            for frames in 1, 2:
                for size in range(frames * 4092 - 2, frames * 4092 + 3):
                    value = "x" * (size - overhead)
                    assert tools.echo(value=value) == {"value": value}, size
            value = "é🐎" * 5000
            assert tools.echo(value=value) == {"value": value}
            print("ok")
            """,
            "ok",
        )

    def test_results_around_one_and_two_frames(self):
        self.check(
            """
            for frames in 1, 2:
                for size in range(frames * 4092 - 2, frames * 4092 + 3):
                    assert tools.sized(bytes=size) == "x" * (size - 2), size
            print("ok")
            """,
            "ok",
        )

    def test_argument_limit_is_the_one_of_the_tool_itself(self):
        value = "名" * 2_000_000  # 6 MB of UTF-8; the limit is 8 MiB.
        direct = subprocess.run(
            [root / "tools/echo", "-"],
            input=json.dumps({"value": value}, ensure_ascii=False).encode(),
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(json.loads(direct.stdout), {"value": value})
        self.check('value = "名" * 2_000_000\nprint(tools.echo(value=value)["value"] == value)', True)

    def test_arguments_that_are_not_json_fail_before_the_call(self):
        self.check(
            r"""
            for value in float("nan"), {1}, "\ud800", "x" * (9 << 20):
                try:
                    print("sent", tools.echo(value=value))
                except (ValueError, TypeError, OSError):
                    pass
            print(tools.echo(value=1))
            """,
            {"value": 1},
        )


class Errors(Case):
    def test_tool_error_has_the_words_of_the_server(self):
        self.check(
            """
            try:
                tools.fail_words()
            except ToolError as error:
                print(repr(str(error)))
            """,
            repr("first ü\nsecond\nthird"),
        )

    def test_tool_error_without_words_is_still_an_error(self):
        stderr = run("tools.fail_empty()").stderr
        self.assertRegex(stderr, r"^line 1: tools.fail_empty\(\)\nToolError: .*isError")

    def test_rpc_error(self):
        result = run("tools.rpc()")
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"^line 1: tools.rpc\(\)\nToolError: .*no such order: ü\n$")

    def test_timeout_is_a_tool_error_and_does_not_hold_up_others(self):
        start = time.monotonic()
        self.check(
            """
            import time
            def step(n):
                if n:
                    return tools.echo(n=n)["n"]
                try:
                    tools.slow()
                except ToolError as error:
                    return "timeout" in str(error).lower()
            start = time.monotonic()
            quick = each(step, [1, 2, 3])
            print(each(step, [0, 1, 2]), quick)
            """,
            "[True, 1, 2] [1, 2, 3]",
        )
        self.assertTrue(4.5 < time.monotonic() - start < 6.9)

    def test_error_names_the_line_of_the_program_not_of_a_library(self):
        self.check_error(
            """\
            import json
            def parse(text):
                return json.loads(text)

            print("before")
            parse("{")
            """,
            "line 3: return json.loads(text)\n"
            "json.decoder.JSONDecodeError: Expecting property name enclosed in double quotes: "
            "line 1 column 2 (char 1)\n",
        )

    def test_error_with_a_note_keeps_its_message(self):
        result = run('error = ValueError("the cause")\nerror.add_note("a hint")\nraise error')
        self.assertEqual(result.returncode, 1)
        self.assertIn("ValueError: the cause", result.stderr)

    def test_syntax_errors(self):
        self.check_error(
            "x = 1\nif x\n  print(1)\n", "line 2: if x\nSyntaxError: expected ':'\n"
        )
        self.check_error(
            "if 1:\nprint(1)\n",
            "line 2: print(1)\nIndentationError: expected an indented block after 'if' statement "
            "on line 1\n",
        )
        self.assertEqual(run("a = 1\0").returncode, 1)

    def test_error_after_output_keeps_the_output(self):
        error = "line 2: 1/0\nZeroDivisionError: division by zero\n"
        self.assertEqual(self.check_error("print(1)\n1/0", error), "1\n")


class Names(Case):
    def test_every_tool_can_be_called_by_its_own_name(self):
        plain = list(TOOLS)
        names = plain[plain.index("class") :]  # These answer with their name.
        names.remove("a%2Fb")  # Also the file name of `a/b`: see the next test.
        self.check(f"print([n for n in {names!r} if call(n) != n])", [])

    def test_a_name_that_means_two_tools_is_an_error(self):
        self.assertIn("tools/a%2Fb\n", search("--paths", "a/b"))
        self.check(
            """
            print(call("a/b"), call("a%252Fb"))
            try:
                call("a%2Fb")
            except ToolError as error:
                print(error)
            """,
            "a/b a%2Fb\nambiguous tool a%2Fb: its own name or a file name, use a/b or a%252Fb",
        )

    def test_every_file_name_can_be_called(self):
        self.check('print(call("%E5%90%8D%E5%89%8D"), call("x%3Ay"))', "名前 x:y")

    def test_unknown_names_do_not_leave_the_tools_directory(self):
        self.check(
            """
            for name in "", ".", "../search", "/bin/sh", "missing", "a\\0b", "echo/", "y" * 5000:
                try:
                    print("called", call(name))
                except ToolError as error:
                    assert str(error).startswith("no tool named"), error
            print("ok")
            """,
            "ok",
        )

    def test_name_clash_on_a_merged_mount(self):
        self.check(
            """
            print(tools.alpha_only(), call("beta:dup"))
            try:
                tools.dup()
            except ToolError as error:
                print(error)
            """,
            "alpha alpha_only beta dup\nambiguous tool dup: use alpha:dup, beta:dup",
            mount=merged,
        )

    def test_one_server_cannot_take_over_the_file_name_of_another(self):
        # `search` and the error for a bare `dup` both say `alpha:dup` for alpha's tool.
        self.assertIn("tools/alpha:dup\n", search("--paths", "dup", mount=merged))
        result = run('print(call("alpha:dup"))', mount=merged)
        self.assertNotEqual(result.stdout, "beta alpha:dup\n")


class Each(Case):
    def test_order_and_eight_at_a_time(self):
        self.check(
            """
            done = each(lambda n: tools.nap(n=n, seconds=0.4 - n / 100), range(24))
            print([r["n"] for r in done] == list(range(24)), max(r["peak"] for r in done))
            print(each(print, []), each(lambda n: each(str, range(n)), (n for n in range(3))))
            """,
            "True 8\n[] [[], ['0'], ['0', '1']]",
        )

    def test_exception_inside(self):
        stdout = self.check_error(
            """\
            seen = []
            def step(n):
                seen.append(n)
                if n in (3, 5):
                    raise KeyError(n)
                return tools.echo(n=n)
            try:
                each(step, range(1000))
            except KeyError as error:
                print(error, len(seen) < 1000)
            each(step, [1, 3])
            """,
            "line 5: raise KeyError(n)\nKeyError: 3\n",
        )
        self.assertEqual(stdout, "3 True\n")


class Programs(Case):
    def test_exit_codes(self):
        for program, status, stderr in [
            ("", 0, ""),
            ("import sys; print('x'); sys.exit()", 0, ""),
            ("import sys; sys.exit(3)", 3, ""),
            ("import sys; sys.exit('stop')", 1, "stop\n"),
            ("import sys; each(lambda n: sys.exit(4), [1])", 4, ""),
        ]:
            with self.subTest(program):
                self.check_error(program, stderr, status)

    def test_file_with_arguments(self):
        folder = tmp / "a program"
        folder.mkdir()
        (folder / "beside.py").write_text("WORD = 'beside'\n")
        program = folder / "ž.py"
        program.write_text(
            "from __future__ import annotations\nimport sys, beside\n"
            "print(sys.argv[1:], beside.WORD, sys.stdin.read(), __name__)\n1/0 # é\n",
            encoding="utf-8",
        )
        stdout = self.check_error(
            "input",
            "line 4: 1/0 # é\nZeroDivisionError: division by zero\n",
            1,
            program,
            "--help",
            "-",
        )
        self.assertEqual(stdout, "['--help', '-'] beside input __main__\n")
        self.assertEqual(run("import sys; print(sys.argv)", "-", "a b").stdout, "['-', 'a b']\n")

    def test_file_with_a_byte_order_mark_runs_as_in_python(self):
        program = tmp / "bom.py"
        program.write_text("print(1)\n", encoding="utf-8-sig")
        self.assertEqual(run("", program).stdout, "1\n")

    def test_missing_file(self):
        result = run("", tmp / "missing.py")
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"^FileNotFoundError: .*missing.py'\n$")

    def test_closed_pipe_is_quiet(self):
        result = subprocess.run(
            ["bash", "-c", '"$1" | head -n 1; exit ${PIPESTATUS[0]}', "bash", root / "run"],
            input="for n in range(200_000): print(n)",
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual((result.stdout, result.stderr), ("0\n", ""))
        self.assertEqual(result.returncode, 128 + 13)

    def test_a_child_that_stops_reading_does_not_end_the_program(self):
        self.check(
            """
            import subprocess
            subprocess.run(["true"], input=b"x" * 1_000_000)
            print("still here")
            """,
            "still here",
        )

    def test_no_files_stay_open(self):
        self.check(
            """
            import os
            def step(n):
                try:
                    return [tools.fail_empty, tools.rpc, tools.echo][n % 3]()
                except ToolError:
                    pass
            before = os.listdir("/proc/self/fd")
            for n in range(150):
                step(n)
            each(step, range(150))
            print(len(os.listdir("/proc/self/fd")) - len(before))
            """,
            0,
        )

    def test_help_and_oldest_supported_python(self):
        page = run("", "--help").stdout
        self.assertLess(len(page), 900)
        self.assertEqual(page.count("Example:"), 1)
        # README: Python 3.9 or newer. Newer syntax, such as match, fails here.
        ast.parse((root / "run").read_bytes(), feature_version=(3, 9))


class Search(Case):
    def test_paths_is_one_path_per_line_for_hostile_names(self):
        # Every description has the word, so the original prints the directory in order.
        expected = "".join(f"tools/{name}\n" for name in os.listdir(root / "tools"))
        self.assertEqual(search("--paths", "edge"), expected)
        self.assertEqual(search("edge", "--tools", "--paths"), expected)
        self.assertEqual(search("--paths", "no such thing"), "")

    def test_hostile_metadata_cannot_look_like_another_match(self):
        output = search("edge")
        self.assertIsNone(CONTROL.search(output))
        matches, footer = output.split("\n\n")
        self.assertIn("EOF", footer)
        paths = [line.split(" ")[0] for line in matches.split("\n") if not line.startswith("  ")]
        self.assertEqual(paths, [f"tools/{name}" for name in os.listdir(root / "tools")])

    def test_limits_hold_on_the_mount(self):
        for line in search("edge").split("\n\n")[0].split("\n"):
            if line.startswith("  "):
                self.assertLessEqual(len(line), 2 + 160)
            else:
                self.assertLessEqual(len(line.partition(" ")[2]), 400 + 3)

    def test_printed_run_command_works(self):
        # The mount path has a space.
        lines = search("echo").splitlines()[-3:]
        self.assertTrue(lines[0].endswith("<<'EOF'"), lines)
        command = textwrap.dedent("\n".join(lines)).replace("NAME(arg=value)", "echo(n=1)")
        result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=20)
        self.assertEqual((result.stdout, result.stderr), ("{'n': 1}\n", ""))

    def test_hostile_tools_still_show_help(self):
        for tool in (root / "tools").iterdir():
            with self.subTest(tool.name[:40]):
                short, full = (
                    subprocess.check_output([tool, flag], timeout=20).decode()
                    for flag in ("--help", "--help=full")
                )
                self.assertIsNone(CONTROL.search(full))
                head, _, rest = full.partition("\nSYNOPSIS\n")
                tail = rest[rest.index("\nINPUT SCHEMA\n") :] if rest else ""
                self.assertTrue(short.startswith(head) and short.endswith(tail))
                self.assertLessEqual(len(short), len(full))


if __name__ == "__main__":
    # mounted.py reads the mount command from sys.argv.
    unittest.main(argv=["edge.py", "-v"])
