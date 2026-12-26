import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from storage import Store


class EmployeeRenewalTests(unittest.TestCase):
    def test_reopening_keeps_only_explicit_acl_read_access_otherwise_private(self):
        for attributes, expected in ((["system.posix_acl_access"], 0o640), ([], 0o600)):
            self.store.path.chmod(0o644)
            with patch("storage.os.listxattr", return_value=attributes, create=True):
                Store(self.store.path)
            self.assertEqual(self.store.path.stat().st_mode & 0o777, expected)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "chat.sqlite3")
        self.store.create_agent("Native AI", "SyntheticPassword123", role="bot", groups=["group-a"])
        with self.store.connect() as db:
            db.execute("UPDATE agents SET accepting=1 WHERE name=?", ("Native AI",))
        self.grant = self.store.issue_machine_token(
            "Native AI", groups=["group-a"], label="test", ttl_hours=1,
            scopes=["chats:read", "presence:write", "employee:run"])

    def test_renewal_keeps_token_and_scopes_without_a_worker_restart(self):
        expires = self.store.renew_employee_token(
            self.grant["token"], name="Native AI", groups=["group-a"])
        self.assertGreater(expires, time.time() + 23 * 3600)
        identity = self.store.machine(self.grant["token"])
        self.assertEqual(identity["token_id"], self.grant["id"])
        self.assertEqual(identity["scopes"], self.grant["scopes"])

    def test_wrong_identity_groups_manual_off_revocation_and_suspend_cannot_be_renewed(self):
        for name, groups in (("Other AI", ["group-a"]), ("Native AI", ["group-b"])):
            with self.assertRaises(ValueError):
                self.store.renew_employee_token(self.grant["token"], name=name, groups=groups)
        for column in ("accepting", "suspended"):
            with self.store.connect() as db:
                db.execute(f"UPDATE agents SET {column}=? WHERE name=?",
                           (0 if column == "accepting" else 1, "Native AI"))
            with self.assertRaises(ValueError):
                self.store.renew_employee_token(self.grant["token"], name="Native AI", groups=["group-a"])
            with self.store.connect() as db:
                db.execute(f"UPDATE agents SET {column}=? WHERE name=?",
                           (1 if column == "accepting" else 0, "Native AI"))
        self.store.revoke_machine_token(self.grant["id"])
        with self.assertRaises(ValueError):
            self.store.renew_employee_token(self.grant["token"], name="Native AI", groups=["group-a"])

    def test_shared_control_renews_owner_acc_off_only_while_lifecycle_is_on(self):
        with self.store.connect() as db:
            agent = db.execute("SELECT id FROM agents WHERE name=?", ("Native AI",)).fetchone()["id"]
            db.execute("UPDATE agents SET accepting=0 WHERE id=?", (agent,))
            db.execute("UPDATE machine_control_policy SET enabled=1 WHERE id=1")
            db.execute("INSERT INTO machine_runtime_control(agent_id,desired_enabled,credential_json) "
                       "VALUES (?,1,'{}')", (agent,))
        self.assertGreater(self.store.renew_employee_token(
            self.grant["token"], name="Native AI", groups=["group-a"]), time.time() + 23 * 3600)
        with self.store.connect() as db:
            db.execute("UPDATE machine_runtime_control SET desired_enabled=0 WHERE agent_id=?", (agent,))
        with self.assertRaises(ValueError):
            self.store.renew_employee_token(self.grant["token"], name="Native AI", groups=["group-a"])
