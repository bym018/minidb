import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class Acceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.db"

    def sql(self, source, success=True):
        command = [sys.executable, str(Path(__file__).with_name("minidb.py")),
                   "--db", str(self.db), "-e", source]
        result = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_demo(self):
        results = self.sql(Path(__file__).with_name("demo.sql").read_text())
        self.assertEqual(results[4]["rows"], [["铃", 91]])
        self.assertEqual(json.loads(self.db.read_text()), {})

    def test_reopen_and_statement_rollback(self):
        self.sql("CREATE TABLE t (s TEXT); INSERT INTO t VALUES ('a;''b--')")
        self.sql("ALTER TABLE t ADD n INT DEFAULT 7")
        self.sql("UPDATE t SET n = 9 garbage", False)
        self.sql("INSERT INTO t VALUES ('bad', '7')", False)
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [["a;'b--", 7]])
        self.sql("ALTER TABLE t DROP n")
        self.assertEqual(self.sql("SELECT * FROM t")[0]["columns"], ["s"])

    def test_partial_script(self):
        self.sql("CREATE TABLE t (i INT); INSERT INTO t VALUES (NULL); wrong", False)
        self.assertEqual(self.sql("DELETE FROM t WHERE i = NULL")[0]["affected"], 0)
        self.assertEqual(self.sql("DELETE FROM t")[0]["affected"], 1)

    def test_primary_key_persists_and_rejects_invalid_writes(self):
        self.sql("CREATE TABLE accounts (id INT PRIMARY KEY, balance INT DEFAULT 0)")
        self.sql("INSERT INTO accounts (id) VALUES (1); INSERT INTO accounts VALUES (2, 50)")
        for statement in (
            "INSERT INTO accounts VALUES (1, 99)",
            "INSERT INTO accounts (balance) VALUES (99)",
            "UPDATE accounts SET id = NULL WHERE id = 1",
            "UPDATE accounts SET id = 3",
            "ALTER TABLE accounts DROP COLUMN id",
        ):
            self.sql(statement, False)
        self.assertEqual(self.sql("SELECT * FROM accounts")[0]["rows"], [[1, 0], [2, 50]])

    def test_transaction_commit_and_rollback(self):
        self.sql("CREATE TABLE accounts (id INT PRIMARY KEY, balance INT)")
        self.sql("INSERT INTO accounts VALUES (1, 100); INSERT INTO accounts VALUES (2, 40)")
        transfer = "UPDATE accounts SET balance = 80 WHERE id = 1; UPDATE accounts SET balance = 60 WHERE id = 2"
        result = self.sql(f"BEGIN; {transfer}; SELECT * FROM accounts; ROLLBACK")
        self.assertEqual(result[-2]["rows"], [[1, 80], [2, 60]])
        self.assertEqual(self.sql("SELECT * FROM accounts")[0]["rows"], [[1, 100], [2, 40]])
        self.sql(f"BEGIN; {transfer}; COMMIT")
        self.assertEqual(self.sql("SELECT * FROM accounts")[0]["rows"], [[1, 80], [2, 60]])

    def test_transaction_errors_discard_only_uncommitted_changes(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY)")
        self.sql("INSERT INTO t VALUES (1); BEGIN; INSERT INTO t VALUES (2); INSERT INTO t VALUES (1)", False)
        self.sql("BEGIN; INSERT INTO t VALUES (3)", False)
        self.sql("BEGIN; INSERT INTO t VALUES (4); COMMIT extra", False)
        self.sql("BEGIN; INSERT INTO t VALUES (5); BEGIN", False)
        self.sql("ROLLBACK", False)
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1]])


if __name__ == "__main__":
    unittest.main()
