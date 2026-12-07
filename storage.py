"""Paged storage for MiniDB using the standard-library SQLite pager."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile


HEADER = b"SQLite format 3\0"
APPLICATION_ID = 0x4D444231
KEY_OPERATORS = {"=", "<", "<=", ">", ">="}


def encoded_key(value):
    if value is None:
        return None
    return ("i" if isinstance(value, int) else "s") + str(value)


def compare_keys(left, right):
    if left[0] == right[0] == "i":
        left, right = int(left[1:]), int(right[1:])
    return (left > right) - (left < right)


def connect(path):
    connection = sqlite3.connect(path, isolation_level=None, timeout=5)
    connection.create_collation("minidb_key", compare_keys)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA cache_size = -2048")
    return connection


class Table:
    def __init__(self, connection, table_id, schema, primary_key):
        self.connection = connection
        self.id = table_id
        self.schema = schema
        self.primary_key = primary_key

    def save_schema(self):
        self.connection.execute("UPDATE catalog SET schema = ? WHERE id = ?",
                                (json.dumps(self.schema), self.id))

    def uses_index(self, condition):
        return (condition is not None and self.primary_key == condition[0]
                and condition[1] in KEY_OPERATORS and condition[2] is not None)

    def records(self, condition=None):
        if self.uses_index(condition):
            _, op, value = condition
            cursor = self.connection.execute(
                f"SELECT id, payload FROM records INDEXED BY records_primary "
                f"WHERE table_id = ? AND pk {op} ? ORDER BY id",
                (self.id, encoded_key(value)))
        else:
            cursor = self.connection.execute(
                "SELECT id, payload FROM records WHERE table_id = ? ORDER BY id", (self.id,))
        for row_id, payload in cursor:
            yield row_id, json.loads(payload)

    def mutate(self, row, row_id=None):
        key = None
        if self.primary_key is not None:
            value = row[self.primary_key]
            if value is None:
                raise ValueError(f"PRIMARY KEY {self.primary_key} cannot be NULL")
            key = encoded_key(value)
        payload = json.dumps(row, ensure_ascii=False)
        try:
            if row_id is None:
                self.connection.execute("INSERT INTO records (table_id, pk, payload) VALUES (?, ?, ?)",
                                        (self.id, key, payload))
            else:
                self.connection.execute("UPDATE records SET pk = ?, payload = ? WHERE id = ?",
                                        (key, payload, row_id))
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"duplicate PRIMARY KEY {self.primary_key}: {row[self.primary_key]!r}") from exc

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

    def get(self, name):
        row = self.connection.execute(
            "SELECT id, schema, primary_key FROM catalog WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        table_id, schema, key = row
        return Table(self.connection, table_id, json.loads(schema), key)

    def create(self, name, schema, key):
        cursor = self.connection.execute(
            "INSERT INTO catalog (name, schema, primary_key) VALUES (?, ?, ?)",
            (name, json.dumps(schema), key))
        return Table(self.connection, cursor.lastrowid, schema, key)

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
        except BaseException:
            connection.close()
            raise
    try:
        yield Store(connection)
    finally:
        connection.close()
