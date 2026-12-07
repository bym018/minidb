"""Paged storage for MiniDB using the standard-library SQLite pager."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
from typing import Optional
import sqlite3
import tempfile


HEADER = b"SQLite format 3\0"
APPLICATION_ID = 0x4D444231
KEY_OPERATORS = {"=", "<", "<=", ">", ">="}


def encoded_key(value):
    if value is None:
        return None
    if isinstance(value, float):
        return "r" + repr(value)
    return ("i" if isinstance(value, int) else "s") + str(value)


def compare_keys(left, right):
    if left[0] == right[0] == "i":
        left, right = int(left[1:]), int(right[1:])
    elif left[0] == right[0] == "r":
        left, right = float(left[1:]), float(right[1:])
    return (left > right) - (left < right)


def connect(path):
    connection = sqlite3.connect(path, isolation_level=None, timeout=5)
    connection.create_collation("minidb_key", compare_keys)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA cache_size = -2048")
    return connection


INDEX_SCHEMA = (
    """CREATE TABLE index_catalog (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
        table_id INTEGER NOT NULL REFERENCES catalog(id) ON DELETE CASCADE,
        column_name TEXT NOT NULL, is_unique INTEGER NOT NULL
    )""",
    "CREATE INDEX index_catalog_table ON index_catalog (table_id)",
    """CREATE TABLE index_entries (
        index_id INTEGER NOT NULL REFERENCES index_catalog(id) ON DELETE CASCADE,
        row_id INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
        key TEXT COLLATE minidb_key, unique_key TEXT COLLATE minidb_key,
        PRIMARY KEY (index_id, row_id), UNIQUE (index_id, unique_key)
    )""",
    "CREATE INDEX index_entries_key ON index_entries (index_id, key, row_id)",
    "CREATE INDEX index_entries_row ON index_entries (row_id)",
)
PROBE_LIMIT = 64


@dataclass(frozen=True)
class AccessPath:
    name: str
    index_id: Optional[int]
    condition: tuple


class Table:
    def __init__(self, connection, table_id, name, schema, primary_key):
        self.connection = connection
        self.id = table_id
        self.name = name
        self.schema = schema
        self.primary_key = primary_key
        self._indexes = None

    def save_schema(self):
        self.connection.execute("UPDATE catalog SET schema = ? WHERE id = ?",
                                (json.dumps(self.schema), self.id))

    def indexes(self):
        if self._indexes is None:
            self._indexes = self.connection.execute(
                "SELECT id, name, column_name, is_unique FROM index_catalog "
                "WHERE table_id = ? ORDER BY id", (self.id,)).fetchall()
        return self._indexes

    def access_paths(self, conditions):
        if not conditions:
            return
        indexes = self.indexes()
        for condition in conditions:
            column, op, value = condition
            comparison = op in KEY_OPERATORS and value is not None
            if not comparison and op != "IS NULL":
                continue
            if comparison and column == self.primary_key:
                yield AccessPath("PRIMARY", None, condition)
            for index_id, name, indexed_column, _ in indexes:
                if column == indexed_column:
                    yield AccessPath(name, index_id, condition)

    def choose_path(self, conditions):
        candidates = list(self.access_paths(conditions))
        if len(candidates) < 2:
            return (candidates[0] if candidates else None), []
        estimates = []
        for path in candidates:
            source, params = self.index_source(path)
            count = self.connection.execute(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM {source} LIMIT ?)",
                (*params, PROBE_LIMIT)).fetchone()[0]
            estimates.append(count)
        position = min(range(len(candidates)), key=lambda i: (estimates[i], candidates[i].index_id is not None))
        return candidates[position], [
            {"index": candidate.name, "candidate_rows": count, "probe_limit": PROBE_LIMIT}
            for candidate, count in zip(candidates, estimates)
        ]

    def index_source(self, path):
        _, op, value = path.condition
        if path.index_id is None:
            return (f"records INDEXED BY records_primary WHERE table_id = ? AND pk {op} ?",
                    (self.id, encoded_key(value)))
        if op == "IS NULL":
            return ("index_entries INDEXED BY index_entries_key WHERE index_id = ? AND key IS NULL",
                    (path.index_id,))
        return (f"index_entries INDEXED BY index_entries_key WHERE index_id = ? AND key {op} ?",
                (path.index_id, encoded_key(value)))

    def records(self, path=None):
        if path is None:
            sql = "SELECT id, payload FROM records WHERE table_id = ? ORDER BY id"
            params = (self.id,)
        else:
            source, params = self.index_source(path)
            if path.index_id is None:
                sql = f"SELECT id, payload FROM {source} ORDER BY id"
            else:
                sql = (f"SELECT r.id, r.payload FROM (SELECT row_id FROM {source}) AS e "
                       "CROSS JOIN records AS r ON r.id = e.row_id ORDER BY r.id")
        for row_id, payload in self.connection.execute(sql, params):
            yield row_id, json.loads(payload)

    def save_index_entry(self, row_id, row, index):
        index_id, name, column, unique = index
        key = encoded_key(row[column])
        try:
            self.connection.execute(
                "INSERT INTO index_entries (index_id, row_id, key, unique_key) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (index_id, row_id) DO UPDATE SET key = excluded.key, "
                "unique_key = excluded.unique_key WHERE index_entries.key IS NOT excluded.key",
                (index_id, row_id, key, key if unique else None))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"duplicate UNIQUE column {column}: {row[column]!r} ({name})") from exc

    def add_index(self, name, column, unique=False):
        try:
            index_id = self.connection.execute(
                "INSERT INTO index_catalog (name, table_id, column_name, is_unique) VALUES (?, ?, ?, ?)",
                (name, self.id, column, unique)).lastrowid
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"index already exists: {name}") from exc
        self._indexes = None
        for row_id, row in self.records():
            self.save_index_entry(row_id, row, (index_id, name, column, unique))

    def drop_column_indexes(self, column):
        self._indexes = None
        self.connection.execute(
            "DELETE FROM index_catalog WHERE table_id = ? AND column_name = ?", (self.id, column))

    def mutate(self, row, row_id=None):
        for column, field in self.schema.items():
            if len(field) > 2 and field[2].get("not_null") and row[column] is None:
                raise ValueError(f"NOT NULL column {column} cannot be NULL")
        key = None
        if self.primary_key is not None:
            value = row[self.primary_key]
            if value is None:
                raise ValueError(f"PRIMARY KEY {self.primary_key} cannot be NULL")
            key = encoded_key(value)
        payload = json.dumps(row, ensure_ascii=False)
        try:
            if row_id is None:
                row_id = self.connection.execute(
                    "INSERT INTO records (table_id, pk, payload) VALUES (?, ?, ?)",
                    (self.id, key, payload)).lastrowid
            else:
                self.connection.execute("UPDATE records SET pk = ?, payload = ? WHERE id = ?",
                                        (key, payload, row_id))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"duplicate PRIMARY KEY {self.primary_key}: {row[self.primary_key]!r}") from exc
        for index in self.indexes():
            self.save_index_entry(row_id, row, index)

    def delete(self, row_id):
        self.connection.execute("DELETE FROM records WHERE id = ?", (row_id,))


class Store:
    def __init__(self, connection):
        self.connection = connection

    def initialize(self):
        self.connection.executescript(f"""
            PRAGMA page_size = 4096;
            PRAGMA application_id = {APPLICATION_ID};
            CREATE TABLE catalog (
                id INTEGER PRIMARY KEY, name TEXT UNIQUE, schema TEXT, primary_key TEXT
            );
            CREATE TABLE records (
                id INTEGER PRIMARY KEY, table_id INTEGER NOT NULL REFERENCES catalog(id) ON DELETE CASCADE,
                pk TEXT COLLATE minidb_key, payload TEXT NOT NULL
            );
            CREATE INDEX records_table ON records (table_id, id);
            CREATE UNIQUE INDEX records_primary ON records (table_id, pk);
        """)

    def upgrade(self):
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:
            return
        if version != 0:
            raise ValueError(f"unsupported MiniDB storage version {version}")
        self.connection.execute("BEGIN IMMEDIATE")
        for statement in INDEX_SCHEMA:
            self.connection.execute(statement)
        self.connection.execute("PRAGMA user_version = 1")
        self.connection.commit()

    def drop_index(self, name):
        return self.connection.execute("DELETE FROM index_catalog WHERE name = ?", (name,)).rowcount

    def get(self, name):
        row = self.connection.execute(
            "SELECT id, schema, primary_key FROM catalog WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        table_id, schema, key = row
        return Table(self.connection, table_id, name, json.loads(schema), key)

    def create(self, name, schema, key):
        cursor = self.connection.execute(
            "INSERT INTO catalog (name, schema, primary_key) VALUES (?, ?, ?)",
            (name, json.dumps(schema), key))
        return Table(self.connection, cursor.lastrowid, name, schema, key)

    def drop(self, name):
        return self.connection.execute("DELETE FROM catalog WHERE name = ?", (name,)).rowcount


def file_format(path):
    try:
        with path.open("rb") as file:
            header = file.read(len(HEADER))
    except FileNotFoundError:
        return "missing"
    return "paged" if header == HEADER else "legacy"


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install_paged_file(path, legacy):
    tables = json.loads(path.read_text(encoding="utf-8")) if legacy else {}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        connection = connect(temporary)
        try:
            store = Store(connection)
            store.initialize()
            store.upgrade()
            connection.execute("BEGIN")
            for name, data in tables.items():
                table = store.create(name, data["schema"], data.get("primary_key"))
                for row in data["rows"]:
                    table.mutate(row)
            connection.commit()
        finally:
            connection.close()
        if legacy:
            backup = path.with_name(path.name + ".legacy.json")
            if backup.exists():
                if not os.path.samefile(path, backup):
                    raise ValueError(f"migration backup already exists: {backup}")
            else:
                os.link(path, backup)
            sync_directory(path.parent)
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def open_database(path):
    path = path.resolve()
    # Serialize only initialization and legacy migration. Normal readers and
    # writers coordinate through SQLite's WAL locks.
    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        kind = file_format(path)
        if kind != "paged":
            install_paged_file(path, kind == "legacy")
        connection = connect(path)
        try:
            if connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                raise ValueError("not a MiniDB database")
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if mode != "wal":
                mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if mode != "wal":
                    raise ValueError("database filesystem did not enable WAL mode")
            connection.execute("PRAGMA synchronous = FULL")
            store = Store(connection)
            store.upgrade()
        except BaseException:
            connection.close()
            raise
    try:
        yield store
    finally:
        connection.close()
