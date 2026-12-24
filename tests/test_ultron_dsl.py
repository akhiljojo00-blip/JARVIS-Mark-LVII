"""tests/test_ultron_dsl.py — Tests for core.ultron.dsl."""
from __future__ import annotations

import unittest

from core.ultron.dsl import Command, StreamSplitter, iter_stream, parse_line


class TestDslParser(unittest.TestCase):
    def test_valid_commands(self):
        self.assertEqual(parse_line('open "Calculator"'), Command("open", {"target": "Calculator"}, 'open "Calculator"'))
        self.assertEqual(parse_line('open "https://example.com"').args, {"target": "https://example.com"})
        self.assertEqual(parse_line("click #12").args, {"id": 12})
        self.assertEqual(parse_line('click "Clear (Button)" right').args, {"name": "Clear", "right": True})
        self.assertEqual(parse_line('click "Add" near "Row 2" double').args, {"name": "Add", "near": "Row 2", "double": True})
        self.assertEqual(parse_line('point "heart icon"').args, {"target": "heart icon"})
        self.assertEqual(parse_line('type #3 "hello \\"world\\"" clear submit').args,
                         {"id": 3, "text": 'hello "world"', "clear": True, "submit": True})
        self.assertEqual(parse_line("press Ctrl + Shift + T").args, {"keys": "ctrl+shift+t"})
        self.assertEqual(parse_line("scroll down 5").args, {"direction": "down", "amount": 5})
        self.assertEqual(parse_line("scroll up").args, {"direction": "up", "amount": 3})
        self.assertEqual(parse_line("wait 9000").args, {"ms": 3000})
        self.assertEqual(parse_line('say "Opening it."').args, {"text": "Opening it."})
        self.assertEqual(parse_line('done "Result is 42."').args, {"summary": "Result is 42."})

    def test_rejects_prose_and_malformed(self):
        for bad in (
            "",
            "I will now open Calculator for you.",
            "open the door please",
            "click",
            "click nowhere",
            'type ""',
            'type "unclosed',
            "press totally_not_a_key",
            "scroll sideways 3",
            "wait abc",
            "delete everything",
            'open "file:///C:/Windows/System32/cmd.exe"',
            'open "javascript:alert(1)"',
            'open "notepad & whoami"',
            'open "ms-msdt:/id PCWDiagnostic"',
            '<tool_call><invoke name="open">',
            'click "OK" <function_calls>',
        ):
            self.assertIsNone(parse_line(bad), f"Should reject: {bad!r}")

    def test_backtick_wrapped_command(self):
        cmd = parse_line("`press enter`")
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd.verb, "press")
        self.assertEqual(cmd.args, {"keys": "enter"})


class TestStreamSplitter(unittest.TestCase):
    def test_incremental_partial_lines(self):
        s = StreamSplitter()
        self.assertEqual(s.feed("cli"), [])
        self.assertEqual(s.feed("ck #"), [])
        evs = s.feed("4\nty")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].kind, "command")
        self.assertEqual(evs[0].value.verb, "click")
        self.assertEqual(evs[0].value.args, {"id": 4})
        evs2 = s.feed('pe "hi"\n')
        self.assertEqual(len(evs2), 1)
        self.assertEqual(evs2[0].value.args, {"text": "hi"})
        self.assertEqual(s.finish(), [])

    def test_multiline_type_across_arbitrary_splits(self):
        reply = 'type "line 1\nline 2\nline 3"\npress enter\n'
        for size in (1, 3, 7, 100):
            chunks = [reply[i:i + size] for i in range(0, len(reply), size)]
            evs = [e for e in iter_stream(iter(chunks)) if e.kind == "command"]
            self.assertEqual(len(evs), 2)
            self.assertEqual(evs[0].value.args, {"text": "line 1\nline 2\nline 3"})
            self.assertEqual(evs[1].value.args, {"keys": "enter"})

    def test_unclosed_multiline_type_rejected(self):
        evs = list(iter_stream(iter(['type "one\ntwo\n', "press enter"])))
        self.assertEqual([e.kind for e in evs], ["rejected"])

    def test_prose_separated_and_markup_leak_muted(self):
        evs = list(iter_stream(iter([
            "Checking the screen now.\n",
            'open "Notepad"\n',
            "Now calling <tool_call>secret</tool_call>\n",
            'click #1\n',
        ])))
        self.assertEqual(evs[0].kind, "prose")
        self.assertEqual(evs[1].kind, "command")
        self.assertEqual(evs[2].kind, "rejected")
        self.assertEqual(len(evs), 3)  # click #1 after leak must be dropped


if __name__ == "__main__":
    unittest.main()
