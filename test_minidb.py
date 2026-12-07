import json
from pathlib import Path
import subprocess
import select
import sys
import tempfile
import unittest

from minidb import statements
from storage import Store, connect


class Acceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.db"

    def sql(self, source, success=True, recover=False):
        command = [sys.executable, str(Path(__file__).with_name("minidb.py")),
                   "--db", str(self.db), "-e", source]
        if recover:
            command.append("--continue-on-error")
        result = subprocess.run(command, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_demo(self):
        results = self.sql(Path(__file__).with_name("demo.sql").read_text())
        self.assertEqual(results[4]["rows"], [["铃", 91]])
        self.sql("SELECT * FROM students", False)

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

    def test_legacy_migration_preserves_rows_schema_and_backup(self):
        legacy = {"t": {"schema": {"id": ["INT", None], "name": ["TEXT", "默认"]},
                        "rows": [{"id": 10, "name": "旧数据"}], "primary_key": "id"}}
        original = json.dumps(legacy, ensure_ascii=False)
        self.db.write_text(original, encoding="utf-8")
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[10, "旧数据"]])
        self.assertEqual(self.db.with_name("test.db.legacy.json").read_text(encoding="utf-8"), original)
        self.sql("INSERT INTO t (id) VALUES (10)", False)
        self.sql("INSERT INTO t (id) VALUES (11)")
        self.assertEqual(self.sql("SELECT name FROM t WHERE id = 11")[0]["rows"], [["默认"]])

    def test_primary_key_plan_point_range_and_large_integer_order(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY, score INT); "
                 "INSERT INTO t VALUES (100000000000000000000, 1); "
                 "INSERT INTO t VALUES (-20, 2); INSERT INTO t VALUES (10, 3); "
                 "INSERT INTO t VALUES (2, 4)")
        point = self.sql("EXPLAIN ANALYZE SELECT * FROM t WHERE id = 2")[0]
        scan = self.sql("EXPLAIN ANALYZE SELECT * FROM t WHERE score = 4")[0]
        self.assertEqual(point["plan"][0]["operation"], "PRIMARY KEY SEARCH")
        self.assertEqual(scan["plan"][0]["operation"], "TABLE SCAN")
        self.assertEqual((point["base_rows_read"], scan["base_rows_read"]), (1, 4))
        self.assertEqual(self.sql("SELECT id FROM t WHERE id >= 10 ORDER BY id")[0]["rows"],
                         [[10], [100000000000000000000]])
        self.assertEqual(self.sql("SELECT id FROM t WHERE id <= 2 ORDER BY id")[0]["rows"], [[-20], [2]])
        self.assertEqual(self.sql("EXPLAIN SELECT id FROM t WHERE id > 2")[0]["plan"][0]["operation"],
                         "PRIMARY KEY SEARCH")

    def paused_script(self, before, after):
        # Pause the actual SQL runner between statements, keeping its connection open.
        harness = """
import sys
from pathlib import Path
import minidb
parse = minidb.statements
def steps(source):
    yield from parse(sys.argv[2])
    print("ready", file=sys.stderr, flush=True)
    sys.stdin.readline()
    yield from parse(sys.argv[3])
minidb.statements = steps
minidb.run(Path(sys.argv[1]), "")
"""
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", harness, str(self.db), before, after],
            cwd=Path(__file__).parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.close_child, process)
        # Use a separate marker on stderr to avoid buffering multiple stdout lines.
        self.assertTrue(select.select([process.stderr], [], [], 5)[0], "child did not start")
        self.assertEqual(process.stderr.readline().strip(), "ready")
        for _ in statements(before):
            self.assertTrue(process.stdout.readline(), "child exited before reaching barrier")
        return process

    @staticmethod
    def close_child(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    def test_killed_writer_keeps_commits_and_drops_uncommitted_changes(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY)")
        writer = self.paused_script("INSERT INTO t VALUES (1); BEGIN; INSERT INTO t VALUES (2)", "")
        self.assertTrue(self.db.with_name("test.db-wal").exists())
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1]])
        writer.kill()
        writer.wait(timeout=5)
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1]])
        self.sql("INSERT INTO t VALUES (3)")
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1], [3]])

    def test_concurrent_writer_commits_without_changing_reader_snapshot(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY); INSERT INTO t VALUES (1)")
        reader = self.paused_script("BEGIN; SELECT * FROM t", "SELECT * FROM t; COMMIT")
        self.sql("BEGIN; INSERT INTO t VALUES (2); COMMIT")
        stdout, stderr = reader.communicate("\n", timeout=5)
        self.assertEqual(reader.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout.splitlines()[0])["rows"], [[1]])
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1], [2]])

    def test_column_constraints_real_and_multiline_insert_are_atomic(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY, code TEXT UNIQUE, score REAL NOT NULL DEFAULT 1)")
        self.sql("INSERT INTO t (id, code) VALUES (1, NULL), (2, NULL)")
        self.sql("INSERT INTO t VALUES (3, 'a', 3.5), (4, 'a', 4.5)", False)
        self.sql("INSERT INTO t VALUES (3, 'a', NULL)", False)
        self.sql("INSERT INTO t VALUES (3, 'a', 1e999)", False)
        self.sql("INSERT INTO t VALUES (3, 'a', .5), (4, 'b', -1.25e1)")
        self.sql("UPDATE t SET code = 'a' WHERE id = 4", False)
        self.assertEqual(self.sql("SELECT id, score FROM t ORDER BY id")[0]["rows"],
                         [[1, 1.0], [2, 1.0], [3, 0.5], [4, -12.5]])
        self.assertEqual(self.sql("SELECT SUM(score) FROM t")[0]["rows"], [[-10.0]])
        self.sql("ALTER TABLE t ADD flag TEXT NOT NULL", False)
        self.sql("ALTER TABLE t ADD flag TEXT UNIQUE DEFAULT 'x'", False)
        self.sql("ALTER TABLE t ADD flag TEXT NOT NULL DEFAULT 'x'")
        self.assertEqual(self.sql("SELECT COUNT(flag) FROM t")[0]["rows"], [[4]])

    def test_boolean_precedence_and_null_on_query_update_and_delete(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY, score INT); "
                 "INSERT INTO t VALUES (1, NULL), (2, 20), (3, 30), (4, NULL)")
        self.assertEqual(self.sql(
            "SELECT id FROM t WHERE id = 1 OR id >= 2 AND score >= 30")[0]["rows"], [[1], [3]])
        self.assertEqual(self.sql(
            "SELECT id FROM t WHERE (id = 1 OR id >= 2) AND score >= 30")[0]["rows"], [[3]])
        self.assertEqual(self.sql(
            "SELECT id FROM t WHERE score = NULL OR score IS NOT NULL")[0]["rows"], [[2], [3]])
        self.sql("UPDATE t SET score = 10 WHERE score IS NULL AND id < 4")
        self.sql("DELETE FROM t WHERE score IS NULL OR (score >= 30 AND id > 2)")
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1, 10], [2, 20]])
        self.sql("SELECT id FROM t WHERE id = 1 OR missing IS NULL", False)

    def test_secondary_index_selection_and_maintenance(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY, category INT, score REAL); "
                 "INSERT INTO t VALUES (1, 1, 2.5), (2, 1, 5.5), (3, 2, NULL), (4, 1, 8.5); "
                 "CREATE INDEX ix_category ON t(category); CREATE INDEX ix_score ON t(score)")
        result = self.sql(
            "EXPLAIN ANALYZE SELECT id FROM t WHERE category = 1 AND score > 8")[0]
        self.assertEqual(result["plan"][0]["index"], "ix_score")
        self.assertEqual([item["candidate_rows"] for item in result["plan"][0]["candidates"]], [3, 1])
        self.assertEqual(result["base_rows_read"], 1)
        self.assertEqual(result["rows_returned"], 1)
        null_plan = self.sql("EXPLAIN SELECT id FROM t WHERE score IS NULL")[0]
        self.assertEqual(null_plan["plan"][0]["index"], "ix_score")
        self.assertEqual(self.sql("SELECT id FROM t WHERE score IS NULL")[0]["rows"], [[3]])
        fallback = self.sql("EXPLAIN SELECT id FROM t WHERE id = 1 OR score = 8.5")[0]
        self.assertEqual(fallback["plan"][0]["operation"], "TABLE SCAN")
        self.assertEqual(self.sql(
            "SELECT id FROM t WHERE id = 1 OR score = 8.5")[0]["rows"], [[1], [4]])
        self.sql("UPDATE t SET score = 9.5 WHERE id = 1; DELETE FROM t WHERE score = 8.5")
        self.assertEqual(self.sql("SELECT id FROM t WHERE score > 8")[0]["rows"], [[1]])
        self.sql("CREATE UNIQUE INDEX ux ON t(category)", False)
        self.sql("CREATE INDEX ux ON t(category); DROP INDEX ux; DROP INDEX ix_score")
        self.assertEqual(self.sql("EXPLAIN SELECT id FROM t WHERE score > 8")[0]["plan"][0]["operation"],
                         "TABLE SCAN")
        self.sql("ALTER TABLE t DROP COLUMN category; CREATE INDEX ix_category ON t(score)")

    def test_statement_savepoint_allows_commit_after_failed_batch(self):
        self.sql("CREATE TABLE t (id INT PRIMARY KEY, code TEXT UNIQUE)")
        self.sql("""
            BEGIN;
            INSERT INTO t VALUES (1, 'keep');
            INSERT INTO t VALUES (2, 'undo'), (3, 'keep');
            INSERT INTO t VALUES (4, 'after');
            UPDATE t SET code = 'duplicate';
            INSERT INTO t VALUES (5, 'undo');
            COMMIT;
        """, success=False, recover=True)
        self.assertEqual(self.sql("SELECT * FROM t")[0]["rows"], [[1, "keep"], [4, "after"], [5, "undo"]])
        self.sql("BEGIN; INSERT INTO t VALUES (6, 'partial'); wrong; COMMIT", False)
        self.assertEqual(self.sql("SELECT id FROM t WHERE id = 6")[0]["rows"], [])

    def test_existing_paged_format_upgrades_without_rewriting_records(self):
        connection = connect(self.db)
        try:
            store = Store(connection)
            store.initialize()
            table = store.create("t", {"id": ["INT", None]}, "id")
            connection.execute("INSERT INTO records (table_id, pk, payload) VALUES (?, ?, ?)",
                               (table.id, "i7", '{"id": 7}'))
        finally:
            connection.close()
        self.assertEqual(self.sql("SELECT * FROM t WHERE id = 7")[0]["rows"], [[7]])
        self.sql("CREATE INDEX ix ON t(id); INSERT INTO t VALUES (8)")
        self.assertEqual(self.sql("SELECT * FROM t ORDER BY id")[0]["rows"], [[7], [8]])


if __name__ == "__main__":
    unittest.main()
