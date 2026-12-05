"""End-to-end tests. They drive the real CLI against a throwaway graph.

    python -m unittest discover tests

By default the graph is a temporary SQLite file. To run the same tests against Postgres,
set OKG_TEST_DATABASE_URL to an empty database.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HOME = tempfile.mkdtemp(prefix="okg")
WORK = pathlib.Path(HOME, "work")
WORK.mkdir()


def okg(*args, agent="a1", role=None, stdin=None, ok=True, session="s1"):
    env = dict(os.environ, OKG_HOME=HOME, OKG_SESSION_ID=session, OKG_AGENT_ID=agent)
    env.pop("OKG_DATABASE_URL", None)
    env.pop("OKG_PROJECT", None)
    if os.environ.get("OKG_TEST_DATABASE_URL"):
        env["OKG_DATABASE_URL"] = os.environ["OKG_TEST_DATABASE_URL"]
    if role:
        env["OKG_ROLE"] = role
    r = subprocess.run([sys.executable, "-m", "okg.cli", *map(str, args)], cwd=WORK, env=env,
                       input=stdin, capture_output=True, text=True)
    if ok and r.returncode:
        raise AssertionError(f"okg {args} failed: {r.stdout}{r.stderr}")
    return r.stdout + r.stderr


def new(*args, **kw):
    """Create a node and return its id."""
    return int(okg("new", *args, **kw).split()[1])


class OkgTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project = new("project", "Acme API", "--body", "The billing backend.")
        okg("use", cls.project)
        cls.auth = new("region", "Auth: login and tokens", "--in", cls.project)
        cls.rule = new("constraint", "Never log raw tokens", "--body", "Mask them.", "--in", cls.project)
        out = okg("batch", "-", stdin=f"""
- name: rot
  handle: Keys rotate nightly
  body: See [[@ttl]] and [[{cls.auth}]].
  in: {cls.auth}
- name: ttl
  handle: Cache TTL mirrors rotation
  body: Matches [[tracks:@rot]].
  in: {cls.auth}
""")
        cls.rot, cls.ttl = (int(x.split("=")[1].strip(",")) for x in out.split(":")[1].split())

    def test_nothing_is_shown_twice(self):
        first = okg("show", self.rot, agent="reader")
        self.assertIn("Keys rotate nightly", first)
        self.assertIn(f"See [[{self.ttl}]]", first)
        again = okg("show", self.rot, agent="reader")
        self.assertNotIn("Keys rotate nightly", again)
        self.assertIn("already shown", again)
        self.assertIn("Keys rotate nightly", okg("show", self.rot, agent="someone-else"))
        okg("forget", agent="reader")  # what the compaction hook does
        self.assertIn("Keys rotate nightly", okg("show", self.rot, agent="reader"))

    def test_rules_follow_you_down(self):
        out = okg("show", self.ttl, agent="deep")
        self.assertIn("rules that apply here", out)
        self.assertIn("Mask them.", out)
        self.assertNotIn("Mask them.", okg("show", self.rot, agent="deep"))

    def test_children_show_rule_bodies(self):
        out = okg("ls", self.project, agent="kids")
        self.assertIn("Never log raw tokens", out)
        self.assertIn("Mask them.", out)

    def test_page_holds_back_whole_parts(self):
        okg("type", "add", "/dev/stdin", stdin="limits: {page_chars: 300}")
        try:
            big = new("node", "Big one", "--body", "x" * 400, "--in", self.auth)
            first = okg("show", self.rot, big, agent="pager")
            self.assertIn("page full", first)
            self.assertNotIn("xxxx", first)
            rest = okg("show", self.rot, big, agent="pager") + okg("show", self.rot, big, agent="pager")
            self.assertIn("xxxx", rest)
        finally:
            okg("type", "add", "/dev/stdin", stdin="limits: {page_chars: 24000}")

    def test_versions_and_tracking(self):
        okg("show", self.rot)
        okg("edit", self.rot, "--replace", "See", "Look at")
        self.assertIn(f"tracks {self.rot}", okg("dirty"))
        self.assertIn("+Look at", okg("diff", self.rot))
        self.assertIn("body changed", okg("history", self.rot))
        self.assertIn("See [[", okg("show", f"{self.rot}:1"))
        okg("edit", self.ttl, "--clean")
        self.assertIn("nothing is dirty", okg("dirty"))

    def test_edit_needs_a_current_read(self):
        n = new("node", "Shared note", "--body", "one", "--in", self.auth)
        self.assertIn("since you last read it", okg("edit", n, "--body", "two", agent="stranger", ok=False))
        okg("show", n, agent="stranger")
        okg("edit", n, "--body", "two", agent="stranger")
        self.assertIn("since you last read it", okg("edit", n, "--body", "three", ok=False))  # the author is now stale

    def test_rules(self):
        self.assertIn("needs a way to be found", okg("new", "node", "floating", ok=False))
        a = new("node", "A", "--in", self.auth)
        b = new("node", "B", "--in", self.auth, "--link", f"depends_on:{a}")
        self.assertIn("cycle", okg("link", a, "depends_on", b, ok=False))
        lonely = new("node", "Only child", "--link", f"ref:{a}")
        self.assertIn("unreachable", okg("unlink", lonely, "ref", a, ok=False))

    def test_limit_makes_a_draft_and_recut_relieves_it(self):
        small = new("region", "Small", "--in", self.project)
        okg("flag", small, "limit.children_count=2")
        one, two = new("node", "first", "--in", small), new("node", "second", "--in", small)
        out = okg("new", "node", "third", "--in", small, ok=False)
        self.assertIn("REJECTED", out)
        draft = out.split("draft ")[1].split(".")[0]
        self.assertIn("0 match", okg("find", "third"))
        self.assertIn("still does not fit", okg("draft", "land", draft, ok=False))
        okg("recut", small, "Small: the early ones", one, two, role="ontologist")  # 2 children -> 1 region
        self.assertIn("landed", okg("draft", "land", draft))

    def test_mv_adds_a_parent(self):
        other = new("region", "Other", "--in", self.project)
        n = new("node", "Shared", "--in", self.auth)
        okg("mv", n, "--to", other)
        parents = okg("show", n, "--part", "parents", agent="mv")
        self.assertIn(f"{self.auth} [region]", parents)
        self.assertIn(f"{other} [region]", parents)

    def test_long_report_is_split(self):
        text = "\n".join(f"# Section {i}\n" + "word " * 900 for i in range(1, 5))
        out = okg("report", "-", "--handle", "Long findings", "--in", self.auth, stdin=text)
        self.assertIn("parts", out)
        id = out.split("node ")[1].split(",")[0]
        shown = okg("show", id, agent="rep")
        self.assertIn("Section 3", shown)

    def test_find_route_query(self):
        self.assertIn("Cache TTL", okg("find", "cache", "ttl", agent="f"))
        self.assertIn("Auth: login", okg("route", "rotation", agent="r"))
        out = okg("q", f'({self.project})-[:contains*]->(n:node ~"rotate")', agent="q")
        self.assertIn("Keys rotate nightly", out)
        self.assertIn("Cache TTL", okg("q", f"(a)-[:tracks]->({self.rot}) RETURN a", agent="q2"))

    def test_boundaries(self):
        closed = new("project", "Secret project")
        inside = new("node", "Inside fact", "--in", closed)
        okg("flag", closed, "egress_open=false")
        self.assertIn("egress_open=false", okg("link", self.rot, "ref", inside, ok=False))   # outside -> inside
        okg("link", inside, "ref", self.rot)                                                 # inside may build on outside
        self.assertIn("0 match", okg("find", "Inside", "--all"))                             # and outsiders cannot see in
        self.assertIn("closed to outside", okg("show", inside, ok=False))
        okg("unlink", inside, "ref", self.rot)
        okg("flag", closed, "ingress_open=false")
        self.assertIn("ingress_open=false", okg("link", inside, "ref", self.rot, ok=False))

    def test_ontologist_only_recuts(self):
        self.assertIn("ontologist only", okg("new", "node", "no", "--in", self.auth, role="ontologist", ok=False))
        okg("new", "region", "Tokens", "--in", self.auth, role="ontologist")

    def test_hooks(self):
        event = {"hook_event_name": "SessionStart", "session_id": "s7", "source": "startup", "cwd": str(WORK)}
        self.assertIn("Acme API", okg("hook", stdin=json.dumps(event)))
        self.assertNotIn("handle: Acme API", okg("hook", stdin=json.dumps(dict(event, source="resume"))))
        self.assertIn("handle: Acme API", okg("hook", stdin=json.dumps(dict(event, source="compact"))))
        pre = {"hook_event_name": "PreToolUse", "agent_id": "sub1", "agent_type": "okg:ontologist",
               "tool_input": {"command": "okg ls 3; okg find x"}}
        command = json.loads(okg("hook", stdin=json.dumps(pre)))["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertEqual(command, "okg --agent sub1 --role ontologist ls 3; okg --agent sub1 --role ontologist find x")
        self.assertIn("agent sub1, role ontologist", okg("--agent", "sub1", "--role", "ontologist", "status"))


if __name__ == "__main__":
    unittest.main()
