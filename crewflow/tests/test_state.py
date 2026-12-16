import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / "scripts/state.py"


class StateCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        shutil.copyfile(SKILL / "assets/project/entry.md", self.root / "AGENTS.md")
        agents = self.root / ".agents"
        (agents / "scripts").mkdir(parents=True)
        (agents / "handoffs/.drafts").mkdir(parents=True)
        self.write_json(
            agents / "sessions.json",
            {"schema": 1, "project_root": str(self.root), "roles": {"product": "p1", "developer": "d1", "tester": "t1"}, "requirements": {}},
        )
        self.write_json(
            agents / "state.json",
            {
                "schema": 1,
                "project_root": str(self.root),
                "revision": 0,
                "history_start_revision": 0,
                "history": [],
                "status": "active",
                "branch": "main",
                "phase": "P1",
                "batch": "B1",
                "task": "T1",
                "baseline": "PRD-1",
                "write_owner": "p1",
                "allowed_paths": ["docs/"],
                "pending_transfer": None,
                "last_message": None,
                "review_snapshot": None,
                "documents": {},
            },
        )
        self.draft = self.root / ".agents/handoffs/.drafts/m-1.json"
        self.write_draft()

    def tearDown(self):
        self.temporary.cleanup()

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2), encoding="utf-8")

    def read_json(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def write_draft(self, **overrides):
        draft = {
            "message_id": "m-1",
            "type": "development task",
            "sender_session": "p1",
            "recipient_role": "developer",
            "recipient_session": "d1",
            "project_root": str(self.root),
            "branch": "main",
            "phase": "P1",
            "batch": "B1",
            "task": "T1",
            "baseline": "PRD-1",
            "allowed_paths": ["src/", "docs/development/"],
            "target_status": "active",
            "logic_summary": "Implement the approved behavior.",
            "instructions": "Run the required self-check and report back.",
        }
        draft.update(overrides)
        self.write_json(self.draft, draft)

    def cli(self, *arguments):
        return [sys.executable, str(SCRIPT), "--project-root", str(self.root), *arguments]

    def run_cli(self, *arguments, expected=0):
        result = subprocess.run(
            self.cli(*arguments),
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def transfer(self, expected=0):
        return self.run_cli("transfer", "--user-approved", "--actor-session", "p1", "--expected-revision", "0", "--draft", ".agents/handoffs/.drafts/m-1.json", expected=expected)

    def test_outbound_approval_precedes_freeze(self):
        path = self.root / ".agents/state.json"
        before = path.read_bytes()
        result = self.run_cli("transfer", "--actor-session", "p1", "--expected-revision", "0", "--draft", str(self.draft), expected=2)
        self.assertIn("--user-approved", result.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / ".agents/handoffs/m-1.json").exists())

    def test_transfer_emits_routable_prompt_but_not_delivery(self):
        result = self.transfer()
        payload = json.loads(result.stdout.splitlines()[-1])
        pending = self.read_json(self.root / ".agents/state.json")["pending_transfer"]
        self.assertEqual(payload["threadId"], pending["recipient_session"])
        for field in ("handoff_path", "handoff_sha256", "sender_session", "message_id"):
            self.assertIn(pending[field], payload["prompt"])
        self.assertIn("revision 1", payload["prompt"])
        self.assertIn("m-1", self.run_cli("validate").stdout)

    def test_return_without_approval(self):
        bindings = self.root / ".agents/sessions.json"
        sessions = self.read_json(bindings)
        sessions["requirements"]["REQ-1"] = "r1"
        self.write_json(bindings, sessions)
        for sender in ("d1", "t1", "r1"):
            with self.subTest(sender=sender):
                path = self.root / ".agents/state.json"
                state = self.read_json(path)
                state["write_owner"] = sender
                self.write_json(path, state)
                self.write_draft(message_id=sender, sender_session=sender, recipient_role="product", recipient_session="p1", allowed_paths=["docs/plan/"])
                result = self.run_cli("transfer", "--actor-session", sender, "--expected-revision", "0", "--draft", str(self.draft))
                self.assertEqual(json.loads(result.stdout.splitlines()[-1])["threadId"], "p1")
                self.run_cli("claim", "--session", "p1", "--message-id", sender, "--expected-revision", "1")
                self.assertEqual(self.read_json(path)["write_owner"], "p1")
                self.write_json(path, state)

    def test_legacy_and_future_entries_block_writes(self):
        entry = self.root / "AGENTS.md"
        original = entry.read_text()
        for marker in ("", "<!-- crewflow:api=99 -->"):
            entry.write_text(original.replace("<!-- crewflow:api=1 -->", marker))
            self.transfer(expected=2)
            self.assertFalse((self.root / ".agents/state.lock").exists())
            self.assertEqual(self.read_json(self.root / ".agents/state.json")["revision"], 0)

    def test_role_edit_invalidates_loaded_version(self):
        copy = self.root / "skill"
        for name in ("SKILL.md", "scripts/state.py", "assets/messages.md", "references/roles/developer.md"):
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SKILL / name, copy / name)
        command = self.cli("check", "--session", "d1")
        command[1] = str(copy / "scripts/state.py")
        version = subprocess.check_output(command, text=True, timeout=10).split()[1]
        with (copy / "references/roles/developer.md").open("a", encoding="utf-8") as role:
            role.write("\n新增开发约束\n")
        result = subprocess.run([*command, "--loaded-version", version], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("重新读取", result.stdout)

    def test_version_change_and_unknown_session(self):
        self.run_cli("check", "--session", "unknown", expected=2)
        self.run_cli("check", "--session", "p1", "--loaded-version", "old", expected=3)
        version = self.run_cli("check", "--session", "p1").stdout.split()[1]
        self.run_cli("check", "--session", "p1", "--loaded-version", version, "--finish")
        self.assertFalse((self.root / ".agents/state.lock").exists())

    def test_finish_after_followup_requires_return(self):
        version = self.run_cli("check", "--session", "d1").stdout.split()[1]
        finish = ("check", "--session", "d1", "--loaded-version", version, "--finish")
        self.transfer()
        self.run_cli("claim", "--session", "d1", "--message-id", "m-1", "--expected-revision", "1")
        before = (self.root / ".agents/state.json").read_bytes()
        self.assertIn("m-1", self.run_cli(*finish, expected=3).stdout)
        self.assertEqual(before, (self.root / ".agents/state.json").read_bytes())
        self.write_draft(message_id="m-2", sender_session="d1", recipient_role="product", recipient_session="p1", allowed_paths=[])
        self.run_cli("transfer", "--actor-session", "d1", "--expected-revision", "2", "--draft", str(self.draft))
        self.assertIn("m-2", self.run_cli(*finish, expected=3).stdout)
        self.run_cli("claim", "--session", "p1", "--message-id", "m-2", "--expected-revision", "3")
        self.run_cli(*finish)

    def bind_designer(self, session_id):
        path = self.root / ".agents/sessions.json"
        sessions = self.read_json(path)
        sessions["roles"]["designer"] = session_id
        self.write_json(path, sessions)

    def test_optional_designer_requires_real_binding(self):
        self.run_cli("validate")
        self.bind_designer(None)
        self.run_cli("validate")
        for target in (None, "ui1"):
            self.write_draft(recipient_role="designer", recipient_session=target)
            self.transfer(expected=2)
        self.assertFalse((self.root / ".agents/handoffs/m-1.json").exists())

    def test_design_round_trip(self):
        self.bind_designer("ui1")
        paths = ["docs/07-产品设计/原型/T1/"]
        self.write_draft(type="design task", recipient_role="designer", recipient_session="ui1", allowed_paths=paths)
        self.transfer()
        self.run_cli("claim", "--session", "ui1", "--message-id", "m-1", "--expected-revision", "1")
        state_path = self.root / ".agents/state.json"
        self.assertEqual(self.read_json(state_path)["allowed_paths"], paths)
        self.write_draft(message_id="m-2", type="design report", sender_session="ui1", recipient_role="product", recipient_session="p1", allowed_paths=["docs/01-产品需求/"])
        self.run_cli("transfer", "--actor-session", "ui1", "--expected-revision", "2", "--draft", str(self.draft))
        self.run_cli("claim", "--session", "p1", "--message-id", "m-2", "--expected-revision", "3")
        self.run_cli("validate")
        self.assertEqual(self.read_json(state_path)["write_owner"], "p1")

    def test_designer_only_exchanges_with_product(self):
        self.bind_designer("ui1")
        state_path = self.root / ".agents/state.json"
        for sender, role, target in (("ui1", "developer", "d1"), ("t1", "designer", "ui1"), ("d1", "tester", "t1"), ("p1", "product", "p1")):
            state = self.read_json(state_path)
            state["write_owner"] = sender
            self.write_json(state_path, state)
            self.write_draft(sender_session=sender, recipient_role=role, recipient_session=target)
            result = self.run_cli("transfer", "--actor-session", sender, "--expected-revision", "0", "--draft", str(self.draft), expected=2)
            self.assertIn("只能与主业务交接", result.stderr)
            self.assertEqual(self.read_json(state_path), state)
            self.assertFalse((self.root / ".agents/handoffs/m-1.json").exists())

    @unittest.skipUnless(os.name == "posix", "requires flock")
    def test_busy_lock_prevents_partial_transfer_and_releases_on_close(self):
        import fcntl

        lock_path = self.root / ".agents/state.lock"
        state_path = self.root / ".agents/state.json"
        original = state_path.read_bytes()
        self.run_cli("validate")
        self.assertFalse(lock_path.exists())
        with lock_path.open("a+b") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.transfer(expected=2)
            self.assertIn("状态锁", result.stderr)
            self.assertEqual(state_path.read_bytes(), original)
            self.assertFalse((self.root / ".agents/handoffs/m-1.json").exists())
        self.transfer()
        self.run_cli("validate")
        self.assertEqual(self.read_json(state_path)["revision"], 1)

    def test_claim_and_recovery_compete_for_one_revision(self):
        self.transfer()
        claim = self.cli("claim", "--session", "d1", "--message-id", "m-1", "--expected-revision", "1")
        recover = self.cli(
            "recover", "--expected-revision", "1", "--expected-old-session", "p1", "--new-owner-session", "p1",
            "--reason", "restore after timeout", "--allowed-path", "docs/", "--user-approved",
        )
        with subprocess.Popen(claim, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as claimant:
            recovery = subprocess.run(recover, capture_output=True, text=True, timeout=10)
            _, claim_error = claimant.communicate(timeout=10)
        self.assertCountEqual([claimant.returncode, recovery.returncode], [0, 2], claim_error + recovery.stderr)
        self.assertRegex(claim_error + recovery.stderr, "状态锁|revision 已变化")
        self.run_cli("validate")
        state = self.read_json(self.root / ".agents/state.json")
        self.assertIsNone(state["pending_transfer"])
        self.assertEqual(state["revision"], 2)
        self.assertEqual(state["write_owner"], "d1" if claimant.returncode == 0 else "p1")
        self.assertEqual(state["history"][-1]["operation"], "claim" if claimant.returncode == 0 else "recover")

    def test_transfer_and_claim_then_reject_duplicate(self):
        self.transfer()
        self.run_cli("claim", "--session", "d1", "--message-id", "m-1", "--expected-revision", "1")
        self.run_cli("claim", "--session", "d1", "--message-id", "m-1", "--expected-revision", "2", expected=2)
        state = self.read_json(self.root / ".agents/state.json")
        self.assertEqual(state["write_owner"], "d1")
        self.assertIsNone(state["pending_transfer"])

    def test_timeout_keeps_writer_frozen_until_claim_or_recovery(self):
        self.transfer()
        self.run_cli("validate")
        self.run_cli("transfer", "--user-approved", "--actor-session", "p1", "--expected-revision", "1", "--draft", ".agents/handoffs/.drafts/m-1.json", expected=2)
        state = self.read_json(self.root / ".agents/state.json")
        self.assertIsNone(state["write_owner"])
        self.assertEqual(state["pending_transfer"]["message_id"], "m-1")
        self.assertEqual(state["revision"], 1)

    def test_duplicate_role_binding_fails_validation(self):
        self.write_json(
            self.root / ".agents/sessions.json",
            {"schema": 1, "roles": {"product": "p1", "developer": "p1", "tester": "t1"}, "requirements": {}},
        )
        self.run_cli("validate", expected=2)

    def test_handoff_record_mismatch_fails_validation(self):
        self.transfer()
        handoff = self.read_json(self.root / ".agents/handoffs/m-1.json")
        handoff["recipient_session"] = "t1"
        self.write_json(self.root / ".agents/handoffs/m-1.json", handoff)
        self.run_cli("validate", expected=2)

    def test_direct_state_edit_breaks_fingerprint(self):
        self.run_cli("update", "--actor-session", "p1", "--expected-revision", "0", "--reason", "record phase", "--set", 'phase="P2"')
        state_path = self.root / ".agents/state.json"
        state = self.read_json(state_path)
        state["phase"] = "P3"
        self.write_json(state_path, state)
        self.run_cli("validate", expected=2)

    def test_stale_revision_cannot_update_state(self):
        self.run_cli("update", "--actor-session", "p1", "--expected-revision", "0", "--reason", "record phase", "--set", 'phase="P2"')
        self.run_cli("update", "--actor-session", "p1", "--expected-revision", "0", "--reason", "stale update", "--set", 'phase="P3"', expected=2)

    def test_baseline_drift_blocks_transfer(self):
        self.write_draft(baseline="PRD-2")
        self.transfer(expected=2)
        state = self.read_json(self.root / ".agents/state.json")
        self.assertEqual(state["write_owner"], "p1")
        self.assertIsNone(state["pending_transfer"])

    def test_reserved_status_cannot_be_a_transfer_target(self):
        self.write_draft(target_status="transferring")
        self.transfer(expected=2)
        state = self.read_json(self.root / ".agents/state.json")
        self.assertEqual(state["write_owner"], "p1")
        self.assertIsNone(state["pending_transfer"])
        self.assertEqual(state["revision"], 0)

    def test_recovery_requires_explicit_confirmation(self):
        self.transfer()
        self.run_cli(
            "recover", "--expected-revision", "1", "--expected-old-session", "p1", "--new-owner-session", "p1",
            "--reason", "restore after timeout", "--allowed-path", "docs/", expected=2,
        )
        self.run_cli(
            "recover", "--expected-revision", "1", "--expected-old-session", "p1", "--new-owner-session", "p1",
            "--reason", "restore after timeout", "--allowed-path", "docs/", "--user-approved",
        )
        self.run_cli("validate")
        state = self.read_json(self.root / ".agents/state.json")
        self.assertEqual(state["write_owner"], "p1")
        self.assertEqual(state["revision"], 2)

    def test_adopt_establishes_audited_revision_origin(self):
        state_path = self.root / ".agents/state.json"
        state = self.read_json(state_path)
        state["revision"] = 4
        state.pop("history_start_revision")
        state.pop("history")
        self.write_json(state_path, state)
        self.run_cli("adopt", "--expected-revision", "4", "--actor-session", "p1", "--reason", "upgrade legacy state")
        self.run_cli("validate")
        state = self.read_json(state_path)
        self.assertEqual(state["revision"], 5)
        self.assertEqual(state["history_start_revision"], 4)

    @unittest.skipUnless(shutil.which("git"), "git is required for this workspace-diff drill")
    def test_git_status_exposes_unrecognized_workspace_changes(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "crewflow@example.test"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "CrewFlow Test"], check=True)
        tracked = self.root / "source.txt"
        tracked.write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "source.txt"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "seed"], check=True)
        tracked.write_text("unexpected edit\n", encoding="utf-8")
        (self.root / "unexpected.txt").write_text("unknown file\n", encoding="utf-8")
        result = subprocess.run(["git", "-C", str(self.root), "status", "--short"], check=True, text=True, capture_output=True)
        self.assertIn("source.txt", result.stdout)
        self.assertIn("unexpected.txt", result.stdout)


if __name__ == "__main__":
    unittest.main()
