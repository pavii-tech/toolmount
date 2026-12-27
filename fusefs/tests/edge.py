# Added to openai/mcpfs (Apache-2.0); see CHANGES.md.
"""Edge cases of `run` and `search` on a live mount of edge_server.py."""

import ast
import contextlib
import errno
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


CHECK = "Check what changed before running this again.\n"


def report(done="", last="", lost=""):
    """The lines about earlier calls, for lists such as `echo 2, text 1`."""
    parts = []
    if done:
        parts += [f"Already done before this error, and not undone: {done}.", f"Last: {last}."]
    if lost:
        parts += [f"Unknown, may have happened: {lost}."]
    return f"{' '.join(parts)}\n{CHECK}" if parts else ""


def setUpModule():
    global tmp, root, merged
    tmp = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    root = unittest.enterModuleContext(mounted(tmp / "edge mount"))
    merged = unittest.enterModuleContext(mounted(tmp / "merged", named_servers=("alpha", "beta")))


def run(program="", *args, mount=None, **options):
    command = [(mount or root) / "run", *args]
    options = {"capture_output": True, "text": True, "timeout": 60, **options}
    return subprocess.run(command, input=program, **options)


def xattr_name(tool):
    return os.getxattr(tool, "user.mcp.name").decode()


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
        program = """\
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
            """
        result = run(textwrap.dedent(program))
        self.assertEqual((result.stdout, result.returncode), ("3 True\n", 1))
        self.assertRegex(
            result.stderr,
            r"^line 5: raise KeyError\(n\)\nKeyError: 3\n"
            r"Already done before this error, and not undone: echo \d+\. Last: echo\(n=1\)\.\n"
            f"{re.escape(CHECK)}$",
        )


class StopReport(Case):
    """DECISIONS D9: what a program had already done when an error ends it."""

    def check_stop(self, program, *expected, **options):
        """After the program an error ends the run, and `report(*expected)` follows it."""
        program = f"{textwrap.dedent(program).strip()}\n1/0"
        result = run(program, **options)
        error = f"line {len(program.splitlines())}: 1/0\nZeroDivisionError: division by zero\n"
        self.assertEqual((result.stderr, result.returncode), (error + report(*expected), 1))
        return result.stdout

    def last_line(self, program):
        """The first line of the report, where its exact words are left open."""
        result = run(f"{program}\n1/0")
        self.assertEqual(result.returncode, 1)
        lines = result.stderr.split("\n")
        self.assertEqual(lines[1], "ZeroDivisionError: division by zero")
        self.assertEqual("\n".join(lines[3:]), CHECK, result.stderr)
        self.assertTrue(lines[2].isprintable(), ascii(lines[2]))
        return lines[2]

    def test_refusal_after_0_1_and_9_changes(self):
        for count, lines in [
            (0, ""),
            (1, report("act_0 1", "act_0(order='O-0', cents=100)")),
            (9, report("act_0 9", "act_0(order='O-8', cents=100)")),
        ]:
            with self.subTest(count):
                self.check_error(
                    f"for n in range({count}):\n"
                    '    tools.act_0(order=f"O-{n}", cents=100)\n'
                    'tools.act_0(how="refuse")',
                    f'line 3: tools.act_0(how="refuse")\nToolError: refused\n{lines}',
                )

    def test_a_refusal_is_never_counted(self):
        # The words of the server must not make it look like a lost connection.
        self.check_stop(
            """
            for how in "refuse", "rpc":
                for words in "Transport closed", "request timeout after PT5S", "":
                    try:
                        tools.act_1(how=how, words=words)
                        print("no error")
                    except ToolError:
                        pass
            """
        )
        result = run('tools.act_0()\ntools.act_1(how="rpc", words="Transport closed")')
        self.assertRegex(result.stderr, r"\nToolError: Mcp error: .*Transport closed\n")
        self.assertTrue(result.stderr.endswith(f"closed\n{report('act_0 1', 'act_0()')}"))

    def test_a_result_that_looks_like_an_error_is_done(self):
        self.check_stop(
            'tools.echo(error={"message": "Transport closed"}, isError=True)',
            "echo 1",
            "echo(error={'message': 'Transport closed'}, isError=True)",
        )

    def test_calls_that_were_never_sent_are_not_counted(self):
        program = r"""
            sent = SENT
            for name, value in [
                ("missing", 1), ("a%2Fb", 1), ("../search", 1), ("echo", float("nan")),
                ("echo", {1}), ("echo", "\ud800"), ("echo", "x" * (9 << 20)),
            ]:
                try:
                    print("sent", call(name, value=value))
                except (ToolError, ValueError, TypeError, OSError):
                    pass
            try:
                print("sent", tools.echo(**{"\ud800": 1}))
            except ValueError:
                pass
        """
        self.assertEqual(self.check_stop(program.replace("SENT", "None")), "")
        program = program.replace("SENT", "tools.act_0()")
        self.assertEqual(self.check_stop(program, "act_0 1", "act_0()"), "")
        self.check_error(
            'tools.act_0()\ncall("missing")',
            'line 2: call("missing")\nToolError: no tool named missing\n'
            + report("act_0 1", "act_0()"),
        )

    def test_read_only_calls_print_nothing(self):
        self.check_stop("tools.marked()\neach(lambda n: tools.marked(n=n), range(9))")
        self.check_error(
            'tools.marked()\ntools.marked(how="refuse")',
            'line 2: tools.marked(how="refuse")\nToolError: refused\n',
        )
        result = run('tools.marked(how="lose")')
        self.assertRegex(result.stderr, r"^line 1: .*\nToolError: .*\n$")

    def test_read_only_calls_are_left_out_of_a_report(self):
        self.check_stop(
            """
            tools.act_0(n=1)
            tools.marked(n=2)
            try:
                tools.marked(how="lose")
            except ToolError:
                pass
            """,
            "act_0 1",
            "act_0(n=1)",
        )

    def test_only_a_json_true_is_a_read_only_mark(self):
        names = ["marked_false", "marked_null", "marked_empty", "marked_other", "marked_outside"]
        self.assertEqual(os.getxattr(root / "tools/marked", "user.mcp.read_only"), b"true")
        self.assertIn("user.mcp.read_only", os.listxattr(root / "tools/marked"))
        for tool in (root / "tools").iterdir():
            if tool.name != "marked":
                self.assertNotIn("user.mcp.read_only", os.listxattr(tool), tool.name)
        with self.assertRaises(OSError) as caught:
            os.getxattr(root / "tools/act_0", "user.mcp.read_only")
        self.assertEqual(caught.exception.errno, errno.ENODATA)
        self.check_stop(
            f"for name in {names!r}:\n    call(name)",
            ", ".join(f"{name} 1" for name in reversed(names)),
            "marked_outside()",
        )

    def test_a_mark_that_is_not_a_boolean_never_counts_as_read_only(self):
        for number, mark in enumerate(['"true"', "1"]):
            with self.subTest(mark):
                # The MCP library refuses the whole tool list, so there is no mount at all.
                with self.assertRaisesRegex(RuntimeError, "mount failed, daemon exit 1"):
                    with mounted(tmp / f"odd {number}", server_args=("--mark", mark)) as mount:
                        self.assertNotIn(
                            "user.mcp.read_only", os.listxattr(mount / "tools/marked_odd")
                        )

    def test_unknown_alone(self):
        result = run('tools.act_0(how="lose", card="secret")')
        self.assertEqual(result.returncode, 1)
        lines = report(lost="act_0 1")
        self.assertRegex(result.stderr, f"^line 1: .*\nToolError: .*\n{re.escape(lines)}$")
        # The line of the program has the word; the report does not.
        self.assertEqual(result.stderr.count("secret"), 1)

    def test_unknown_together_with_done(self):
        self.check_stop(
            """
            def lose(name):
                try:
                    call(name, how="lose")
                except ToolError:
                    pass
            tools.act_0(n=1)
            lose("act_0")
            lose("act_1")
            lose("act_0")
            tools.act_2(n=2)
            lose("marked")
            """,
            "act_2 1, act_0 1",
            "act_2(n=2)",
            "act_0 2, act_1 1",
        )

    def test_time_limit_is_unknown(self):
        result = run("tools.echo(n=1)\ntools.slow()")
        self.assertEqual(result.returncode, 1)
        lines = report("echo 1", "echo(n=1)", "slow 1")
        self.assertRegex(
            result.stderr, rf"^line 2: tools.slow\(\)\nToolError: .*timeout.*\n{re.escape(lines)}$"
        )

    def test_a_server_that_dies_during_the_call(self):
        mount = mounted(tmp / "dying")
        path = mount.__enter__()
        try:
            result = run('tools.act_0(n=1)\ntools.act_1(how="die")', mount=path)
        finally:
            # The mount may end with an error of its own, as its server is gone.
            with contextlib.suppress(AssertionError):
                mount.__exit__(None, None, None)
        self.assertEqual(result.returncode, 1)
        lines = report("act_0 1", "act_0(n=1)", "act_1 1")
        self.assertRegex(result.stderr, rf"^line 2: .*\nToolError: .*\n{re.escape(lines)}$")

    def test_error_inside_each_counts_every_call_that_started(self):
        result = run(
            """\
done = []
def step(n):
    if n == 5:
        raise KeyError(n)
    tools.nap(n=n, seconds=0.05 + n % 3 / 10)
    done.append(n)
try:
    each(step, range(400))
finally:
    print(len(done))
"""
        )
        count = int(result.stdout)
        self.assertTrue(5 <= count < 399, count)
        self.assertEqual(result.returncode, 1)
        self.assertRegex(
            result.stderr,
            r"^line 4: raise KeyError\(n\)\nKeyError: 5\n"
            rf"Already done before this error, and not undone: nap {count}\. "
            rf"Last: nap\(n=\d+, seconds=[\d.]+\)\.\n{re.escape(CHECK)}$",
        )

    def test_done_unknown_and_refused_inside_each(self):
        result = run(
            """\
def step(n):
    try:
        tools.act_0(how=["work", "lose", "refuse", "rpc"][n % 4])
    except ToolError:
        pass
each(step, range(400))
1/0
"""
        )
        lines = report("act_0 100", "act_0(how='work')", "act_0 100")
        self.assertEqual(
            result.stderr, f"line 7: 1/0\nZeroDivisionError: division by zero\n{lines}"
        )

    def test_calls_from_threads_of_the_program(self):
        self.check_stop(
            """
            import threading
            threads = [threading.Thread(target=tools.act_0) for _ in range(40)]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            """,
            "act_0 40",
            "act_0()",
        )

    def test_a_call_still_running_in_a_thread_is_unknown(self):
        for daemon in True, False:
            with self.subTest(daemon=daemon):
                self.check_stop(
                    f"""
                    import threading, time
                    tools.act_0()
                    late = dict(n=1, seconds=2)
                    threading.Thread(target=tools.nap, kwargs=late, daemon={daemon}).start()
                    time.sleep(0.7)
                    """,
                    "act_0 1",
                    "act_0()",
                    "nap 1",
                )

    def test_an_error_that_ends_only_a_thread_prints_no_report(self):
        result = run(
            "import threading\ntools.act_0()\n"
            "thread = threading.Thread(target=lambda: 1/0)\nthread.start()\nthread.join()"
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("ZeroDivisionError", result.stderr)
        self.assertNotIn("Already done", result.stderr)

    def test_a_caught_error_prints_nothing_and_a_later_one_lists_everything(self):
        program = """
            tools.act_0()
            for how in "refuse", "lose":
                try:
                    tools.act_1(how=how)
                except ToolError:
                    pass
            tools.act_2(n=[1, None])
            print("end")
        """
        self.check(program, "end")
        stdout = self.check_stop(program, "act_2 1, act_0 1", "act_2(n=[1, None])", "act_1 1")
        self.assertEqual(stdout, "end\n")

    def test_ends_without_a_report_are_as_before(self):
        calls = 'tools.act_0()\ntry: tools.act_1(how="lose")\nexcept ToolError: pass\nprint(1)\n'
        for end, stderr, status in [
            ("", "", 0),
            ("import sys; sys.exit()", "", 0),
            ("import sys; sys.exit(3)", "", 3),
            ("import sys; sys.exit('stop')", "stop\n", 1),
            ("import sys; each(lambda n: sys.exit('stop'), [1])", "stop\n", 1),
            ("import sys\ntry: 1/0\nexcept Exception: sys.exit('gave up')", "gave up\n", 1),
        ]:
            with self.subTest(end):
                self.assertEqual(self.check_error(calls + end, stderr, status), "1\n")
        with self.subTest("syntax error"):
            stderr = "line 5: x = = 1\nSyntaxError: invalid syntax\n"
            self.assertEqual(self.check_error(f"{calls}x = = 1", stderr), "")
        with self.subTest("Ctrl-C"):
            result = run(f"{calls}raise KeyboardInterrupt")
            self.assertIn("KeyboardInterrupt", result.stderr)
            self.assertNotIn("Already done", result.stderr)
            self.assertNotIn("Unknown, may", result.stderr)

    def test_closed_pipe_after_calls_is_quiet(self):
        result = subprocess.run(
            ["bash", "-c", '"$1" | head -n 1; exit ${PIPESTATUS[0]}', "bash", root / "run"],
            input="tools.act_0()\nfor n in range(200_000): print(n)",
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual((result.stdout, result.stderr), ("0\n", ""))
        self.assertEqual(result.returncode, 128 + 13)

    def test_errors_that_only_look_like_a_quiet_end(self):
        # The program ran and made a change, so the reasons to stay quiet do not hold.
        for end, stderr in [
            ("raise BrokenPipeError('x')", "BrokenPipeError: x\n"),
            ("compile('x = = 1', 'other', 'exec')", "SyntaxError: invalid syntax\n"),
        ]:
            with self.subTest(end):
                lines = report("act_0 1", "act_0()")
                self.check_error(f"tools.act_0()\n{end}", f"line 2: {end}\n{stderr}{lines}")

    def test_last_used_first_and_cut_after_five(self):
        def program(*numbers):
            return f"for n in {numbers}:\n    call(f'act_{{n}}', n=n)"

        self.check_stop(program(0, 1, 2, 0, 0), "act_0 3, act_2 1, act_1 1", "act_0(n=0)")
        five = "act_4 1, act_3 1, act_2 1, act_1 1, act_0 1"
        self.check_stop(program(*range(5)), five, "act_4(n=4)")
        # A sixth tool that is read-only is not one of the others.
        self.check_stop(f"tools.marked()\n{program(*range(5))}", five, "act_4(n=4)")
        self.check_stop(
            program(*range(6)),
            "act_5 1, act_4 1, act_3 1, act_2 1, act_1 1 and 1 more",
            "act_5(n=5)",
        )
        # N is the number of tools, not of calls.
        self.check_stop(
            program(0, 0, 0, *range(1, 7)),
            "act_6 1, act_5 1, act_4 1, act_3 1, act_2 1 and 2 more",
            "act_6(n=6)",
        )

    def test_the_two_lists_are_cut_separately(self):
        self.check_stop(
            """
            for n in range(7):
                if n < 6:
                    call(f"act_{n}")
                try:
                    call(f"act_{n}", how="lose")
                except ToolError:
                    pass
            """,
            "act_5 1, act_4 1, act_3 1, act_2 1, act_1 1 and 1 more",
            "act_5()",
            "act_6 1, act_5 1, act_4 1, act_3 1, act_2 1 and 2 more",
        )

    def test_a_refused_call_does_not_change_the_order(self):
        self.check_stop(
            """
            tools.act_0()
            tools.act_1()
            try:
                tools.act_0(how="refuse")
            except ToolError:
                pass
            """,
            "act_1 1, act_0 1",
            "act_1()",
        )

    def test_arguments_are_cut_after_120_characters(self):
        for value, shown in [
            ("x" * 112, f"value='{'x' * 112}'"),  # exactly 120
            ("x" * 113, f"value='{'x' * 113}..."),  # 121
            ("名" * 100_000, f"value='{'名' * 113}..."),
            ("\n" * 100, f"value='{(chr(92) + 'n') * 56}{chr(92)}..."),
        ]:
            with self.subTest(len(value)):
                self.check_stop(f"tools.act_0(value={value!r})", "act_0 1", f"act_0({shown})")
        # The cut may also take whole arguments, and the limit is for all of them together.
        self.check_stop(
            f"tools.act_0(a={'x' * 114!r}, b=1)", "act_0 1", f"act_0(a='{'x' * 114}', ...)"
        )

    def test_values_as_python_writes_them(self):
        args = "a='it\\'s', b=None, c=True, d=[1.5, {'e': 'é'}], f='\"'"
        shown = """a="it's", b=None, c=True, d=[1.5, {'e': 'é'}], f='"'"""
        self.check_stop(f"tools.act_0({args})", "act_0 1", f"act_0({shown})")
        self.check_stop("call('act_0', **{'from': 1, 'é': 2})", "act_0 1", "act_0(from=1, é=2)")

    def test_control_characters_in_values_stay_on_one_line(self):
        value = "\n\r\t\x00\x1b[2J\x7f\x85\x9b\u200f\u2028\u202e\u2066'\""
        self.check_stop(f"tools.act_0(v={value!r})", "act_0 1", f"act_0(v={value!r})")
        self.check_stop(f"tools.act_0(v={{{value!r}: 1}})", "act_0 1", f"act_0(v={{{value!r}: 1}})")

    def test_control_characters_in_keys_stay_on_one_line(self):
        for char in "\n\r\t\0\x1b\x7f\x85\x9b\u200f\u2028\u202e\u2066'\"":
            with self.subTest(ascii(char)):
                line = self.last_line(f"call('act_0', **{{{f'ab{char}cd'!r}: 7}})")
                inside = line.partition("Last: act_0(")[2]
                self.assertRegex(inside, r"ab.+cd.*=7\)\.$")
                self.assertIn(char if char in "'\"" else ascii(char)[1:-1], inside)

    def test_arguments_are_shown_as_they_were_sent(self):
        self.check_stop(
            """
            order = {"lines": [1]}
            tools.act_0(order=order)
            order["lines"].append(2)
            order["paid"] = True
            """,
            "act_0 1",
            "act_0(order={'lines': [1]})",
        )

    def test_a_value_that_cannot_be_shown_does_not_break_the_program(self):
        program = """\
class Word(str):
    def __repr__(self):
        BODY
print(tools.echo(value=Word("a")))"""
        for body in "return 'b' + chr(10) + 'c'", "raise OSError":
            with self.subTest(body):
                text = program.replace("BODY", body)
                self.check(text, {"value": "a"})
                self.assertIn("not undone: echo 1. Last: echo(", self.last_line(text))

    def test_a_tool_is_listed_by_its_file_name(self):
        for name in TOOLS:
            if name in ("rpc", "slow", "nap", "sized", "marked") or name.startswith("fail"):
                continue
            files = [f.name for f in (root / "tools").iterdir() if xattr_name(f) == name]
            # `a%2Fb` is a name of two tools; its file name is not.
            used = files[0] if name == "a%2Fb" else name
            with self.subTest(files[0]):
                self.check_stop(f"call({used!r})", f"{files[0]} 1", f"{files[0]}()")
        self.check_stop('call("x:y")\ncall("x%3Ay", n=1)', "x%3Ay 2", "x%3Ay(n=1)")

    def test_the_same_tool_name_on_two_servers(self):
        self.check_stop(
            'call("alpha:dup", n=1)\ncall("beta:dup", n=2)\ncall("beta:dup", n=3)',
            "beta:dup 2, alpha:dup 1",
            "beta:dup(n=3)",
            mount=merged,
        )
        self.check_stop("tools.alpha_only()", "alpha_only 1", "alpha_only()", mount=merged)

    def test_the_read_only_mark_belongs_to_one_server(self):
        for path in "tools/alpha:look", "alpha/tools/look":
            self.assertEqual(os.getxattr(merged / path, "user.mcp.read_only"), b"true")
        for path in "tools/beta:look", "beta/tools/look":
            self.assertNotIn("user.mcp.read_only", os.listxattr(merged / path))
        self.check_stop(
            'call("beta:look")\ncall("alpha:look")', "beta:look 1", "beta:look()", mount=merged
        )

    def test_report_comes_after_the_notes(self):
        self.check_error(
            "tools.act_0()\nerror = ValueError('the cause')\n"
            "error.__notes__ = ['a hint', 'another']\nraise error",
            "line 4: raise error\nValueError: the cause\na hint\nanother\n"
            + report("act_0 1", "act_0()"),
        )

    def test_error_from_a_file(self):
        program = tmp / "stops.py"
        program.write_text("import os\nos.chdir('/')\ntools.act_0(n=1)\n1/0\n")
        self.check_error(
            "",
            "line 4: 1/0\nZeroDivisionError: division by zero\n" + report("act_0 1", "act_0(n=1)"),
            1,
            program,
        )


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
