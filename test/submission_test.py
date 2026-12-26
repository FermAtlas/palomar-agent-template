"""No credentials, network, proof execution or hosted jobs. Only synthetic repositories."""
import hashlib
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/palomar-preflight.yml").read_text()
REPO = "Example/fixture"
ENTRY = "PALOMAR-2026-01-01-000123"
REL = {"maintainer": "I am a responsible author or maintainer",
       "approved": "I have approval from a responsible author or maintainer"}
THEOREMS = ["Example.result" + str(n) for n in range(6)]
PRIVATE = "synthetic-private-only"

# The child's PATH contains no real curl or gh. Unexpected calls are errors.
FAKE = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
cmd = Path(sys.argv[0]).name
args = sys.argv[1:]
assert "private-only" not in str(args)
with open("calls", "a") as f:
    f.write(json.dumps([cmd, *args]) + "\n")
if cmd == "curl":
    assert args[:1] == ["-q"] and "@-" in args and "-L" not in args
    body = json.load(sys.stdin)
    if args[-1] == "https://submit.palomar-registry.org/api/submit":
        Path("sent").write_text(json.dumps(body))
        print('{"pending_secret":"synthetic-private-only","challenge":"fixture123"}')
    else:
        assert args[-1] == "https://submit.palomar-registry.org/api/verify"
        assert body == {"gist_id":"abcdef123","pending_secret":"synthetic-private-only"}
        if os.environ.get("FAIL_VERIFY"):
            print("synthetic-private-only", file=sys.stderr)
            sys.exit(22)
        print('{"access_token":"synthetic-private-only","submission_id":"fixture"}')
    print("200", end="")
elif cmd == "gh":
    assert args[:4] == ["api","--hostname","github.com","-X"]
    if args[4] == "POST":
        data = json.load(sys.stdin)
        if args[5] == "gists":
            assert data == {"public":False,"files":{"palomar.txt":{"content":"fixture123"}}}
            print('{"id":"abcdef123","public":false}')
        else:
            assert args[5] == "repos/Example/fixture/git/refs"
            assert data["ref"] == "refs/tags/palomar-verify-fixture123"
            assert data["sha"] == json.loads(Path("sent").read_text())["commit"]
    else:
        assert args[4] == "DELETE" and args[5] in (
            "repos/Example/fixture/git/refs/tags/palomar-verify-fixture123","gists/abcdef123")
else:
    sys.exit(99)
'''


class Submission(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        tools = self.root / "tools"
        tools.mkdir()
        # System Ruby on macOS queries uname during startup.
        for name in ("python3", "git", "ruby", "dirname", "uname"):
            (tools / name).symlink_to(sys.executable if name == "python3" else shutil.which(name))
        for name in ("gh", "curl"):
            (tools / name).write_text(FAKE)
            (tools / name).chmod(0o700)
        self.env = dict(PATH=str(tools), HOME=str(self.root), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
                        LC_ALL="C", GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://github.com/" + REPO + ".git")
        scripts = self.root / "scripts"
        scripts.mkdir()
        for file in ("submission_card.py", "palomar-submit.sh", "palomar-monitor.py"):
            shutil.copy2(ROOT / "scripts" / file, scripts)
        (self.root / ".gitignore").write_text("/.palomar/\n")
        (self.root / "Challenge.lean").write_bytes(b"fixture only\n")
        (self.root / "comparator.json").write_text(json.dumps(dict(
            challenge_module="Challenge", solution_module="Solution", theorem_names=THEOREMS)))
        (self.root / ".audit-pin").write_text(json.dumps(dict(
            challenge_sha256=self.digest("Challenge.lean"), comparator_sha256=self.digest("comparator.json"),
            same_model_audit=False)))
        (self.root / "CITATION.cff").write_text(
            "title: Archive\nrepository-code: https://github.com/Example/fixture\n"
            "authors:\n  - family-names: Author\n    given-names: Example\n")
        (self.root / ".zenodo.json").write_text(json.dumps(dict(
            title="Archive", creators=[dict(name="Author, Example")], description=PRIVATE)))
        rows = [dict(lean=t, status="proved") for t in THEOREMS]
        rows.append(dict(lean=THEOREMS[2], status="partial"))
        self.metadata = dict(version="v0.4", project=dict(
            name="Registry", authors=["Example Author"], responsible_maintainers=[dict(name="Example Author")]),
            status=dict(scope="At most 12 vertices"), fidelity=dict(divergences="No wiring uniqueness"),
            automation=dict(methods=[dict(method="manual", models=[], prompting_notes=PRIVATE)]),
            alignment=dict(statements=rows), review=dict(notes=PRIVATE), related_formalizations=[dict(id=ENTRY)])
        self.freeze()

    def digest(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True).strip()

    def freeze(self):
        (self.root / "formalization.yaml").write_text(json.dumps(self.metadata))
        self.git("add", ".gitignore", "scripts", ".audit-pin", "formalization.yaml", "CITATION.cff",
                 "comparator.json", ".zenodo.json", "Challenge.lean")
        self.git("commit", "-qm", "synthetic fixture")
        self.sha = self.git("rev-parse", "HEAD")

    def preview(self, *options, ok=True):
        p = subprocess.run(["python3", "-IB", "scripts/submission_card.py", REPO, self.sha, *options],
                           cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, ok, p.stderr)
        for marker in (PRIVATE, ENTRY):
            self.assertNotIn(marker, p.stdout + p.stderr)
        self.assertFalse((self.root / "calls").exists())
        return json.loads(p.stdout) if ok else p.stderr

    def test_card_and_reference(self):
        (self.root / "formalization.yaml").write_text("uncommitted changes")
        full = self.preview()
        ref = self.preview("--reference")
        self.assertEqual(ref, full["reference"])
        self.assertEqual(ref["theorem_names"], THEOREMS)
        self.assertEqual(ref["alignment_rows"], list(range(1, 8)))
        self.assertEqual(ref["commit"], self.sha)
        self.assertNotIn("Author", str(ref))
        self.assertNotIn("authorization_relationship", str(full))
        self.assertEqual(full["Palomar"]["registry_title"], "Registry")
        self.assertEqual(full["Zenodo"]["title"], "Archive")
        self.assertIsNone(full["ORCID"]["all_versions_doi"])
        self.assertEqual(full["Palomar"]["scope"], "At most 12 vertices")
        self.assertEqual(full["Palomar"]["divergences"], "No wiring uniqueness")
        self.assertTrue(full["Palomar"]["identity_lookup"].endswith(
            hashlib.sha256(b"example/fixture\0\0comparator.json").hexdigest() + ".json"))

    def test_pin_drift(self):
        (self.root / "Challenge.lean").write_text("changed")
        self.freeze()
        self.assertIn("pin mismatch", self.preview(ok=False))

    def test_missing_target(self):
        self.metadata["alignment"]["statements"].pop(1)
        self.freeze()
        self.assertIn("alignment row", self.preview(ok=False))

    def test_archive_conflict(self):
        (self.root / ".zenodo.json").write_text('{"title":"wrong"}')
        self.freeze()
        self.assertIn("archive titles", self.preview(ok=False))

    def test_preflight(self):
        # Exercise the actual inline input validation with synthetic GITHUB_OUTPUT.
        inline = textwrap.dedent(WORKFLOW.split("python3 -I - <<'PY'\n")[1].split("\n          PY")[0])
        self.assertNotIn("default:", WORKFLOW)
        self.assertIn("options:\n          - Choose a relationship\n", WORKFLOW)
        out = self.root / "outputs"
        for rel, commit, req, good in [
            (REL["maintainer"], self.sha, "a" * 12, True), (REL["approved"], self.sha, "b" * 12, True),
            ("", self.sha, "a" * 12, False), ("Choose a relationship", self.sha, "a" * 12, False),
            ("approved", self.sha, "a" * 12, False), (REL["approved"] + "\n", self.sha, "a" * 12, False),
            (REL["approved"], "0" * 40, "a" * 12, False), (REL["approved"], self.sha, "short", False),
        ]:
            out.write_text("")
            env = dict(self.env, INPUT_COMMIT=commit, INPUT_REQUEST_ID=req, INPUT_AUTH_REL=rel,
                       GITHUB_OUTPUT=str(out))
            p = subprocess.run(["python3", "-I", "-"], cwd=self.root, env=env,
                               text=True, input=inline, capture_output=True)
            self.assertEqual(p.returncode == 0, good, p.stderr)
            if good:
                fields = dict(line.split("=", 1) for line in out.read_text().splitlines())
                self.assertEqual(json.loads(fields["options_json"]), dict(
                    comparator_config_path="comparator.json", authorization_relationship=rel))
                self.assertEqual(fields["challenge_sha256"], self.digest("Challenge.lean"))
                self.assertRegex(fields["render_request_id"], "^" + req + "[a-f0-9]{20}$")
            else:
                self.assertEqual(out.read_text(), "")

    def fallback(self, args, *, answer=None, fail=False):
        env = dict(self.env, FAIL_VERIFY="yes" if fail else "")
        master, tty = pty.openpty()
        try:
            if answer is not None:
                os.write(master, (answer + "\n").encode())
            p = subprocess.run(["/bin/bash", "scripts/palomar-submit.sh", *args], cwd=self.root, env=env,
                               stdin=tty if answer is not None else subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=15)
        finally:
            os.close(master)
            os.close(tty)
        self.assertNotIn(PRIVATE, p.stdout + p.stderr)
        return p

    def test_explicit_choices_only(self):
        args = [REPO, self.sha, "approved", "new"]
        for values, answer in [(args[:2], ""), (args[:3], ""), (args, None),
                               ([REPO, self.sha, "auto", "new"], "auto"),
                               ([REPO, self.sha, "approved", "old"], "approved"),
                               (["Other/repo", *args[1:]], "approved"),
                               ([REPO, "0"*40, *args[2:]], "approved")]:
            self.assertNotEqual(self.fallback(values, answer=answer).returncode, 0)
        self.assertEqual(self.fallback(args, answer="maintainer").returncode, 0)
        self.assertFalse((self.root / "calls").exists())

    def test_existing_storage_is_protected(self):
        folder = self.root / ".palomar"
        folder.mkdir()
        (folder / "token").write_text(PRIVATE)
        p = self.fallback([REPO, self.sha, "maintainer", "new"], answer="maintainer")
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((self.root / "calls").exists())

    def check_delivery(self, rel, target, fail=False):
        p = self.fallback([REPO, self.sha, rel, target], answer=rel, fail=fail)
        self.assertEqual(p.returncode == 0, not fail, p.stderr)
        self.assertIn(REL[rel], p.stdout)
        sent = json.loads((self.root / "sent").read_text())
        expected = dict(repository=REPO, commit=self.sha,
                        comparator_config_path="comparator.json", authorization_relationship=rel)
        if target != "new":
            expected["existing_id"] = target
        self.assertEqual(sent, expected)
        calls = (self.root / "calls").read_text()
        events = [json.loads(line) for line in calls.splitlines()]
        self.assertEqual([event[-1].split("/")[-1] if event[0] == "curl" else event[5]
                          for event in events], ["submit", "POST", "POST", "verify", "DELETE", "DELETE"])
        self.assertNotIn(PRIVATE, calls)
        receipt = self.root / ".palomar/token"
        if fail:
            self.assertFalse(receipt.exists())
            self.assertIn("Reconcile", p.stderr)
            self.assertTrue(receipt.with_name("intake-pending").is_file())
            self.assertNotEqual(self.fallback([REPO, self.sha, rel, target], answer=rel).returncode, 0)
            self.assertEqual((self.root / "calls").read_text(), calls)
        else:
            self.assertFalse(receipt.with_name("intake-pending").exists())
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(receipt.read_text())["access_token"], PRIVATE)

    def test_maintainer_new(self):
        self.check_delivery("maintainer", "new")

    def test_approved_version(self):
        self.check_delivery("approved", ENTRY)

    def test_ambiguous_delivery_no_retry(self):
        self.check_delivery("approved", "new", fail=True)


if __name__ == "__main__":
    unittest.main()
