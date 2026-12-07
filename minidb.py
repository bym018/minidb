"""Single-process relational database with an atomic JSON snapshot."""
import argparse
import copy
import fcntl
import json
import os
import operator
from itertools import islice
from pathlib import Path
import re
import sys
import tempfile


class DBError(ValueError):
    pass


TOKEN = re.compile(r"\s+|--[^\n]*|'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|-?\d+|<>|!=|<=|>=|[(),;*=<>]|.", re.S)
NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")


COMPARISONS = {
    "=": operator.eq, "!=": operator.ne, "<>": operator.ne,
    "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge,
}


def compare(left, op, right):
    return left is not None and right is not None and COMPARISONS[op](left, right)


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
        return self.lookup_table(self.name())

    def lookup_table(self, name):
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
        op = self.comparison()
        value = self.literal()
        self.check(table["schema"][name][0], value)
        return lambda row: compare(row[name], op, value)

    def comparison(self):
        op = self.take()
        if op not in COMPARISONS:
            raise DBError(f"unknown operator {op}")
        return op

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
            return Query(self).execute()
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


class Query:
    """Parse and bind a SELECT before scanning either input."""

    CLAUSES = {"INNER", "LEFT", "JOIN", "WHERE", "GROUP", "ORDER", "LIMIT", "ON"}

    def __init__(self, statement):
        self.sql = statement
        self.sources = {}

    def column_ref(self, allow_star=False):
        first = self.sql.name()
        if not self.sql.accept("."):
            return None, first
        if allow_star and self.sql.accept("*"):
            return first, "*"
        return first, self.sql.name()

    def expression(self, allow_star=False):
        if allow_star and self.sql.accept("*"):
            return None, (None, "*")
        ref = self.column_ref(allow_star)
        qualifier, name = ref
        if qualifier is None and name in ("count", "sum") and self.sql.accept("("):
            operand = None if name == "count" and self.sql.accept("*") else self.column_ref()
            self.sql.need(")")
            return name, operand
        return None, ref

    def projection(self):
        expression = self.expression(allow_star=True)
        alias = self.sql.name() if self.sql.accept("AS") else None
        return expression, alias

    def source(self):
        name = self.sql.name()
        table = self.sql.lookup_table(name)
        alias = name
        token = self.sql.token
        if self.sql.accept("AS") or (token and NAME.fullmatch(token) and token.upper() not in self.CLAUSES):
            alias = self.sql.name()
        if alias in self.sources:
            raise DBError(f"duplicate table name or alias {alias}")
        self.sources[alias] = table
        return alias, table

    def bind(self, ref):
        qualifier, name = ref
        matches = [(alias, name) for alias, table in self.sources.items()
                   if (qualifier is None or alias == qualifier) and name in table["schema"]]
        if not matches:
            raise DBError(f"unknown column {self.label(ref)}")
        if len(matches) > 1:
            raise DBError(f"ambiguous column {name}")
        return matches[0]

    def kind(self, key):
        alias, name = key
        return self.sources[alias]["schema"][name][0]

    @staticmethod
    def label(ref):
        qualifier, name = ref
        return name if qualifier is None else f"{qualifier}.{name}"

    def bind_expression(self, expression):
        function, ref = expression
        key = None if ref is None else self.bind(ref)
        if function == "sum" and self.kind(key) != "INT":
            raise DBError("SUM requires an INT column")
        return function, key

    def projections(self, specs):
        columns = []
        expressions = []
        aliases = {}
        for expression, alias in specs:
            function, ref = expression
            if function is None and ref[1] == "*":
                if alias is not None:
                    raise DBError("cannot alias a wildcard")
                qualifier = ref[0]
                if qualifier is not None and qualifier not in self.sources:
                    raise DBError(f"unknown table or alias {qualifier}")
                for source, table in self.sources.items():
                    if qualifier is None or source == qualifier:
                        for name in table["schema"]:
                            columns.append(name)
                            expressions.append((None, (source, name)))
                continue
            bound = self.bind_expression(expression)
            label = ref[1] if function is None else f"{function.upper()}({'*' if ref is None else self.label(ref)})"
            if alias is not None:
                aliases.setdefault(alias, []).append(bound)
            columns.append(alias if alias is not None else label)
            expressions.append(bound)
        return columns, expressions, aliases

    def join(self):
        outer = self.sql.accept("LEFT")
        if outer:
            self.sql.accept("OUTER")
        elif not self.sql.accept("INNER") and (self.sql.token or "").upper() != "JOIN":
            return None
        self.sql.need("JOIN")
        alias, table = self.source()
        self.sql.need("ON")
        left = self.bind(self.column_ref())
        op = self.sql.comparison()
        right = self.bind(self.column_ref())
        if self.kind(left) != self.kind(right):
            raise DBError("JOIN compares columns of different types")
        return alias, table, outer, left, op, right

    @staticmethod
    def scan(alias, table):
        for row in table["rows"]:
            yield {(alias, name): value for name, value in row.items()}

    def joined(self, rows, join):
        alias, table, outer, left, op, right = join
        candidates = list(self.scan(alias, table))
        missing = {(alias, name): None for name in table["schema"]}
        for base in rows:
            matched = False
            for candidate in candidates:
                row = {**base, **candidate}
                if compare(row[left], op, row[right]):
                    yield row
                    matched = True
            if outer and not matched:
                yield {**base, **missing}

    def filter(self):
        if not self.sql.accept("WHERE"):
            return lambda row: True
        key = self.bind(self.column_ref())
        op = self.sql.comparison()
        value = self.sql.literal()
        self.sql.check(self.kind(key), value)
        return lambda row: compare(row[key], op, value)

    def ordering(self, aliases):
        function, ref = self.expression()
        if function is None and ref[0] is None and ref[1] in aliases:
            matches = aliases[ref[1]]
            if len(matches) != 1:
                raise DBError(f"ambiguous output alias {ref[1]}")
            expression = matches[0]
        else:
            expression = self.bind_expression((function, ref))
        descending = self.sql.accept("DESC")
        if not descending:
            self.sql.accept("ASC")
        return expression, descending

    @staticmethod
    def value(expression, group):
        function, key = expression
        if function is None:
            return group[0][key]
        if key is None:
            return len(group)
        values = [row[key] for row in group if row[key] is not None]
        if function == "count":
            return len(values)
        return sum(values) if values else None

    def execute(self):
        specs = self.sql.series(self.projection)
        self.sql.need("FROM")
        alias, table = self.source()
        joins = []
        while (join := self.join()) is not None:
            joins.append(join)
        predicate = self.filter()
        group_keys = []
        if self.sql.accept("GROUP"):
            self.sql.need("BY")
            group_keys = self.sql.series(lambda: self.bind(self.column_ref()))
        columns, projections, aliases = self.projections(specs)
        ordering = []
        if self.sql.accept("ORDER"):
            self.sql.need("BY")
            ordering = self.sql.series(lambda: self.ordering(aliases))
        limit = None
        if self.sql.accept("LIMIT"):
            limit = self.sql.literal()
            if not isinstance(limit, int) or limit < 0:
                raise DBError("LIMIT requires a nonnegative integer")
        if self.sql.token is not None:
            raise DBError(f"unexpected token {self.sql.token}")
        expressions = projections + [expression for expression, _ in ordering]
        aggregate = any(function for function, _ in expressions)
        if (group_keys or aggregate) and any(
                function is None and key not in group_keys for function, key in expressions):
            raise DBError("non-aggregate columns must appear in GROUP BY")

        rows = self.scan(alias, table)
        for join in joins:
            rows = self.joined(rows, join)
        rows = filter(predicate, rows)
        if group_keys:
            buckets = {}
            for row in rows:
                buckets.setdefault(tuple(row[key] for key in group_keys), []).append(row)
            groups = buckets.values()
        elif aggregate:
            groups = [list(rows)]
        else:
            groups = ([row] for row in rows)

        if ordering:
            groups = list(groups)
            for expression, descending in reversed(ordering):
                def sort_key(group):
                    value = self.value(expression, group)
                    return value is not None, value
                groups.sort(key=sort_key, reverse=descending)
        if limit is not None:
            # Python slices are bounded by sys.maxsize, SQL integers are not.
            groups = islice(groups, min(limit, sys.maxsize))
        return {"columns": columns,
                "rows": [[self.value(expression, group) for expression in projections]
                         for group in groups]}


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
