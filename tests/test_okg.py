"""End-to-end tests. They drive the real CLI against a throwaway embedded Postgres.

    python -m unittest discover tests
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HOME = tempfile.mkdtemp(prefix="okg")  # keep it short: Postgres socket paths have a length limit
WORK = pathlib.Path(HOME, "work")
WORK.mkdir()


def okg(*args, agent="a1", role=None, stdin=None, ok=True):
    env = dict(os.environ, OKG_HOME=HOME, OKG_SESSION_ID="s1", OKG_AGENT_ID=agent)
    env.pop("OKG_DATABASE_URL", None)
    if role:
        env["OKG_ROLE"] = role
    r = subprocess.run([sys.executable, "-m", "okg.cli", *map(str, args)], cwd=WORK, env=env,
                       input=stdin, capture_output=True, text=True)
    if ok and r.returncode:
        raise AssertionError(f"okg {args} failed: {r.stdout}{r.stderr}")
    return r.stdout + r.stderr


class OkgTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        okg("new", "project", "Acme API", "--body", "The billing backend.")      # 1
        okg("use", 1)
        okg("new", "region", "Auth: login and tokens", "--in", 1)                # 2
        okg("new", "node", "Keys rotate nightly", "--body", "See [[2]].", "--in", 2)                  # 3
        okg("new", "node", "Cache TTL mirrors rotation", "--body", "Matches [[tracks:3]].", "--in", 2)  # 4
        okg("new", "directive", "Never log raw tokens", "--body", "Mask them. Why: [[3]]", "--in", 1)   # 5

    @classmethod
    def tearDownClass(cls):
        okg("stop")

    def test_nothing_is_shown_twice(self):
        first = okg("show", 3, agent="reader")
        self.assertIn("Keys rotate nightly", first)
        self.assertIn("See [[2]].", first)
        again = okg("show", 3, agent="reader")
        self.assertNotIn("Keys rotate nightly", again)
        self.assertIn("already shown", again)
        self.assertIn("Keys rotate nightly", okg("show", 3, agent="someone-else"))
        okg("forget", agent="reader")  # what the compaction hook does
        self.assertIn("Keys rotate nightly", okg("show", 3, agent="reader"))

    def test_body_spans(self):
        path = WORK / "long.md"
        path.write_text("\n".join(f"line {i}" for i in range(1, 11)))
        out = okg("report", path, "--handle", "Ten lines", "--in", 2)
        id = out.split("node ")[1].split()[0]
        self.assertIn("line 3", okg("show", id, "--lines", "1-4", agent="spans"))
        rest = okg("show", id, agent="spans")
        self.assertNotIn("line 3\n", rest)
        self.assertIn("line 5", rest)

    def test_children_show_directive_bodies(self):
        out = okg("ls", 1, agent="kids")
        self.assertIn("Never log raw tokens", out)
        self.assertIn("Mask them.", out)

    def test_tracks_marks_dirty(self):
        okg("edit", 3, "--body", "Now at 02:00. See [[2]].")
        self.assertIn("4 [node]", okg("dirty"))
        okg("edit", 4, "--clean")
        self.assertIn("nothing is dirty", okg("dirty"))

    def test_rules(self):
        self.assertIn("needs a way to be found", okg("new", "node", "floating", ok=False))
        okg("link", 4, "depends_on", 3)
        self.assertIn("cycle", okg("link", 3, "depends_on", 4, ok=False))
        self.assertIn("unreachable", okg("rm", 1, ok=False))

    def test_limit_makes_a_draft_that_lands_later(self):
        okg("new", "region", "Small", "--in", 1)
        small = okg("search", "Small", "--type", "region").split("\n")[-2].split()[0]
        okg("flag", small, "limit.children_count=1")
        okg("new", "node", "first", "--in", small)
        out = okg("new", "node", "second", "--in", small, ok=False)
        self.assertIn("REJECTED", out)
        draft = out.split("draft ")[1].split(".")[0]
        self.assertIn("0 result(s)", okg("search", "second"))
        self.assertIn("still does not fit", okg("draft", "land", draft, ok=False))
        okg("flag", small, "limit.children_count=2")  # someone made room
        self.assertIn("landed", okg("draft", "land", draft))

    def test_handle_limit(self):
        out = okg("new", "node", "x" * 1100, "--in", 2, ok=False)
        self.assertIn("handle tokens", out)
        draft = out.split("draft ")[1].split(".")[0]
        okg("draft", "drop", draft)

    def test_ontologist_only_recuts(self):
        self.assertIn("ontologist only", okg("new", "node", "no", "--in", 2, role="ontologist", ok=False))
        okg("new", "region", "Tokens", "--in", 2, role="ontologist")

    def test_hooks(self):
        event = {"hook_event_name": "SessionStart", "session_id": "s7", "source": "startup", "cwd": str(WORK)}
        self.assertIn("Acme API", okg("hook", stdin=json.dumps(event)))
        self.assertNotIn("handle: Acme API", okg("hook", stdin=json.dumps(dict(event, source="resume"))))
        self.assertIn("handle: Acme API", okg("hook", stdin=json.dumps(dict(event, source="compact"))))
        pre = {"hook_event_name": "PreToolUse", "agent_id": "sub1", "agent_type": "okg:ontologist",
               "tool_input": {"command": "okg ls"}}
        command = json.loads(okg("hook", stdin=json.dumps(pre)))["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertEqual(command, "export OKG_AGENT_ID=sub1 OKG_ROLE=ontologist; okg ls")


if __name__ == "__main__":
    unittest.main()
