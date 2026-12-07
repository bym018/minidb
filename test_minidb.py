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


if __name__ == "__main__":
    unittest.main()
