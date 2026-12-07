"""Single-process relational database with an atomic JSON snapshot."""
import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile


class DBError(ValueError):
    pass


TOKEN = re.compile(r"\s+|--[^\n]*|'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|-?\d+|<>|!=|<=|>=|[(),;*=<>]|.", re.S)
NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")


class Statement:
    def __init__(self, tokens, tables):
        self.tokens = iter(tokens)
        self.token = next(self.tokens, None)
        self.tables = tables

    def take(self):
        value = self.token
        if value is None:
            raise DBError("unexpected end of statement")
        self.token = next(self.tokens, None)
        return value

    def accept(self, word):
        if self.token is not None and self.token.upper() == word:
            self.take()
            return True
        return False

    def need(self, word):
        if not self.accept(word):
            raise DBError(f"expected {word}, got {self.token!r}")

    def name(self):
        value = self.take()
        if not NAME.fullmatch(value):
            raise DBError(f"expected identifier, got {value!r}")
        return value.lower()

    def literal(self):
        value = self.take()
        if value.upper() == "NULL":
            return None
        if re.fullmatch(r"-?\d+", value):
            return int(value)
        if value.startswith("'") and len(value) >= 2:
            return value[1:-1].replace("''", "'")
        raise DBError(f"expected literal, got {value!r}")

    def series(self, reader):
        values = [reader()]
        while self.accept(","):
            values.append(reader())
        return values

    def table(self):
        name = self.name()
        if name not in self.tables:
            raise DBError(f"unknown table {name}")
        return self.tables[name]

    def definition(self, primary_keys=None):
        name = self.name()
        kind = self.take().upper()
        if kind not in ("INT", "TEXT"):
            raise DBError("expected INT or TEXT")
        default = None
        has_default = False
        while True:
            if not has_default and self.accept("DEFAULT"):
                default = self.literal()
                has_default = True
            elif primary_keys is not None and self.accept("PRIMARY"):
                self.need("KEY")
                if primary_keys:
                    raise DBError("only one PRIMARY KEY is supported")
                primary_keys.append(name)
            else:
                break
        self.check(kind, default)
        return name, [kind, default]

    @staticmethod
    def check(kind, value):
        if value is not None and not isinstance(value, {"INT": int, "TEXT": str}[kind]):
            raise DBError(f"expected {kind}, got {value!r}")

    @staticmethod
    def check_primary_key(table):
        key = table.get("primary_key")
        if key is None:
            return
        seen = set()
        for row in table["rows"]:
            value = row[key]
            if value is None:
                raise DBError(f"PRIMARY KEY {key} cannot be NULL")
            if value in seen:
                raise DBError(f"duplicate PRIMARY KEY {key}: {value!r}")
            seen.add(value)

    def column(self, table):
        name = self.name()
        if name not in table["schema"]:
            raise DBError(f"unknown column {name}")
        return name

    def predicate(self, table):
        if not self.accept("WHERE"):
            return lambda row: True
        name = self.column(table)
        op = self.take()
        import operator
        ops = {"=": operator.eq, "!=": operator.ne, "<>": operator.ne,
               "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}
        if op not in ops:
            raise DBError(f"unknown operator {op}")
        value = self.literal()
        self.check(table["schema"][name][0], value)
        return lambda row: row[name] is not None and value is not None and ops[op](row[name], value)

    def execute(self):
        command = self.take().upper()
        if command == "CREATE":
            self.need("TABLE")
            name = self.name()
            if name in self.tables:
                raise DBError("table already exists")
            self.need("(")
            primary_keys = []
            fields = self.series(lambda: self.definition(primary_keys))
            self.need(")")
            schema = dict(fields)
            if len(schema) != len(fields):
                raise DBError("duplicate column")
            table = {"schema": schema, "rows": []}
            if primary_keys:
                table["primary_key"] = primary_keys[0]
            self.tables[name] = table
        elif command == "DROP":
            self.need("TABLE")
            name = self.name()
            if self.tables.pop(name, None) is None:
                raise DBError(f"unknown table {name}")
        elif command == "ALTER":
            self.need("TABLE")
            table = self.table()
            schema = table["schema"]
            if self.accept("ADD"):
                self.accept("COLUMN")
                name, field = self.definition()
                if name in schema:
                    raise DBError("duplicate column")
                schema[name] = field
                for row in table["rows"]:
                    row[name] = field[1]
            else:
                self.need("DROP")
                self.accept("COLUMN")
                name = self.column(table)
                if name == table.get("primary_key"):
                    raise DBError("cannot drop PRIMARY KEY column")
                if len(schema) == 1:
                    raise DBError("cannot drop last column")
                del schema[name]
                for row in table["rows"]:
                    del row[name]
        elif command == "INSERT":
            self.need("INTO")
            table = self.table()
            schema = table["schema"]
            names = list(schema)
            if self.accept("("):
                names = self.series(lambda: self.column(table))
                self.need(")")
            self.need("VALUES")
            self.need("(")
            values = self.series(self.literal)
            self.need(")")
            if len(names) != len(values) or len(set(names)) != len(names):
                raise DBError("invalid insert column list or value count")
            row = {name: field[1] for name, field in schema.items()}
            for name, value in zip(names, values):
                self.check(schema[name][0], value)
                row[name] = value
            table["rows"].append(row)
            self.check_primary_key(table)
            return {"affected": 1}
        elif command == "SELECT":
            names = None if self.accept("*") else self.series(self.name)
            self.need("FROM")
            table = self.table()
            names = names or list(table["schema"])
            if any(name not in table["schema"] for name in names):
                raise DBError("unknown projection column")
            matches = self.predicate(table)
            return {"columns": names, "rows": [[row[n] for n in names]
                    for row in table["rows"] if matches(row)]}
        elif command in ("UPDATE", "DELETE"):
            if command == "DELETE":
                self.need("FROM")
            table = self.table()
            if command == "UPDATE":
                self.need("SET")
                name = self.column(table)
                self.need("=")
                value = self.literal()
                self.check(table["schema"][name][0], value)
            matches = self.predicate(table)
            kept = []
            count = 0
            for row in table["rows"]:
                if matches(row):
                    count += 1
                    if command == "DELETE":
                        continue
                    row[name] = value
                kept.append(row)
            table["rows"] = kept
            if command == "UPDATE" and name == table.get("primary_key"):
                self.check_primary_key(table)
            return {"affected": count}
        else:
            raise DBError(f"unknown command {command}")
        return {"ok": True}


def statements(source):
    tokens = []
    for match in TOKEN.finditer(source):
        token = match.group()
        if token.isspace() or token.startswith("--"):
            continue
        if token == "'":
            raise DBError("unterminated string")
        if token == ";":
            if tokens:
                yield tokens
                tokens = []
        else:
            tokens.append(token)
    if tokens:
        yield tokens


def commit(path, tables):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(tables, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def run(path, source):
    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tables = json.loads(path.read_text()) if path.exists() else {}
        transaction_open = False
        dirty = False
        for tokens in statements(source):
            command = tokens[0].upper()
            if command in ("BEGIN", "COMMIT", "ROLLBACK"):
                if len(tokens) != 1:
                    raise DBError(f"unexpected token {tokens[1]}")
                if command == "BEGIN":
                    if transaction_open:
                        raise DBError("transaction already open")
                    original = tables
                    transaction_open = True
                else:
                    if not transaction_open:
                        raise DBError(f"{command} requires an open transaction")
                    if command == "ROLLBACK":
                        tables = original
                    elif dirty:
                        commit(path, tables)
                    transaction_open = False
                    dirty = False
                result = {"ok": True}
            else:
                writing = command != "SELECT"
                candidate = copy.deepcopy(tables) if writing else tables
                statement = Statement(tokens, candidate)
                result = statement.execute()
                if statement.token is not None:
                    raise DBError(f"unexpected token {statement.token}")
                if writing:
                    if transaction_open:
                        dirty = True
                    else:
                        commit(path, candidate)
                    tables = candidate
            print(json.dumps(result, ensure_ascii=False))
        if transaction_open:
            raise DBError("unclosed transaction was rolled back")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("mini.db"))
    cli.add_argument("-e", help="SQL script (default: standard input)")
    args = cli.parse_args()
    try:
        run(args.db, sys.stdin.read() if args.e is None else args.e)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
