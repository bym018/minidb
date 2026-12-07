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

    def test_join_group_order_and_limit(self):
        self.sql("""
            CREATE TABLE students (id INT PRIMARY KEY, name TEXT);
            CREATE TABLE enrollments (student_id INT, credits INT);
            INSERT INTO students VALUES (1, 'Ada');
            INSERT INTO students VALUES (2, 'Lin');
            INSERT INTO students VALUES (3, 'Sam');
            INSERT INTO enrollments VALUES (1, 3);
            INSERT INTO enrollments VALUES (1, NULL);
            INSERT INTO enrollments VALUES (2, 4);
            INSERT INTO enrollments VALUES (NULL, 5);
        """)
        self.assertEqual(self.sql("""
            SELECT s.name, COUNT(e.student_id) AS courses, SUM(e.credits) AS credits
            FROM students AS s LEFT JOIN enrollments e ON s.id = e.student_id
            GROUP BY s.id, s.name ORDER BY courses DESC, s.name ASC LIMIT 3
        """), [{"columns": ["name", "courses", "credits"],
                "rows": [["Ada", 2, 3], ["Lin", 1, 4], ["Sam", 0, None]]}])
        self.assertEqual(self.sql("""
            SELECT s.name, e.credits FROM students s
            INNER JOIN enrollments e ON e.student_id = s.id
            WHERE s.id >= 1 ORDER BY e.credits DESC LIMIT 2
        """)[0]["rows"], [["Lin", 4], ["Ada", 3]])
        self.assertEqual(self.sql("""
            SELECT s.*, e.* FROM students s LEFT OUTER JOIN enrollments e
            ON s.id = e.student_id WHERE s.id = 3
        """)[0]["rows"], [[3, "Sam", None, None]])

    def test_aggregate_and_order_boundaries(self):
        self.sql("CREATE TABLE t (id INT, score INT)")
        self.assertEqual(self.sql("SELECT COUNT(*), COUNT(score), SUM(score) FROM t")[0]["rows"],
                         [[0, 0, None]])
        self.assertEqual(self.sql("SELECT id, COUNT(*) FROM t GROUP BY id")[0]["rows"], [])
        self.sql("INSERT INTO t VALUES (1, 8); INSERT INTO t VALUES (2, NULL); INSERT INTO t VALUES (3, 8)")
        self.assertEqual(self.sql("SELECT id FROM t ORDER BY score ASC, id DESC")[0]["rows"],
                         [[2], [3], [1]])
        self.assertEqual(self.sql("SELECT score, COUNT(*) FROM t GROUP BY score ORDER BY score")[0]["rows"],
                         [[None, 1], [8, 2]])
        self.assertEqual(self.sql("SELECT * FROM t LIMIT 0")[0]["rows"], [])
        self.assertEqual(self.sql("SELECT id FROM t ORDER BY id LIMIT 1")[0]["rows"], [[1]])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM t WHERE id > 9")[0]["rows"], [[0]])

    def test_query_binding_rejects_invalid_queries_even_on_empty_tables(self):
        self.sql("CREATE TABLE t (id INT, title TEXT); CREATE TABLE u (id INT)")
        for query in (
            "SELECT id FROM t JOIN u ON t.id = u.id",
            "SELECT t.id FROM t JOIN u ON t.title = u.id",
            "SELECT id, COUNT(*) FROM t",
            "SELECT SUM(title) FROM t",
            "SELECT id FROM t ORDER BY missing",
            "SELECT id FROM t LIMIT -1",
        ):
            self.sql(query, False)


if __name__ == "__main__":
    unittest.main()
