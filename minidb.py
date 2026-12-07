"""Local relational database with paged storage and WAL transactions."""
import argparse
import json
import operator
from itertools import chain, islice
from pathlib import Path
import re
import sys
import sqlite3

from storage import open_database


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
    def __init__(self, tokens, store):
        self.tokens = iter(tokens)
        self.token = next(self.tokens, None)
        self.store = store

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
        table = self.store.get(name)
        if table is None:
            raise DBError(f"unknown table {name}")
        return table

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

    def column(self, table):
        name = self.name()
        if name not in table.schema:
            raise DBError(f"unknown column {name}")
        return name

    def condition(self, table):
        if not self.accept("WHERE"):
            return None
        name = self.column(table)
        op = self.comparison()
        value = self.literal()
        self.check(table.schema[name][0], value)
        return name, op, value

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
            if self.store.get(name) is not None:
                raise DBError("table already exists")
            self.need("(")
            primary_keys = []
            fields = self.series(lambda: self.definition(primary_keys))
            self.need(")")
            schema = dict(fields)
            if len(schema) != len(fields):
                raise DBError("duplicate column")
            self.store.create(name, schema, primary_keys[0] if primary_keys else None)
        elif command == "DROP":
            self.need("TABLE")
            name = self.name()
            if not self.store.drop(name):
                raise DBError(f"unknown table {name}")
        elif command == "ALTER":
            self.need("TABLE")
            table = self.table()
            schema = table.schema
            if self.accept("ADD"):
                self.accept("COLUMN")
                name, field = self.definition()
                if name in schema:
                    raise DBError("duplicate column")
                schema[name] = field
                for row_id, row in list(table.records()):
                    row[name] = field[1]
                    table.mutate(row, row_id)
            else:
                self.need("DROP")
                self.accept("COLUMN")
                name = self.column(table)
                if name == table.primary_key:
                    raise DBError("cannot drop PRIMARY KEY column")
                if len(schema) == 1:
                    raise DBError("cannot drop last column")
                del schema[name]
                for row_id, row in list(table.records()):
                    del row[name]
                    table.mutate(row, row_id)
            table.save_schema()
        elif command == "INSERT":
            self.need("INTO")
            table = self.table()
            schema = table.schema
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
            table.mutate(row)
            return {"affected": 1}
        elif command in ("SELECT", "EXPLAIN"):
            if command == "EXPLAIN":
                analyze = self.accept("ANALYZE")
                self.need("SELECT")
                return Query(self).execute(explain=True, analyze=analyze)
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
                self.check(table.schema[name][0], value)
            condition = self.condition(table)
            records = table.records(condition)
            if condition is not None:
                column, op, operand = condition
                records = ((row_id, row) for row_id, row in records
                           if compare(row[column], op, operand))
            affected = list(records)
            for row_id, row in affected:
                if command == "DELETE":
                    table.delete(row_id)
                else:
                    row[name] = value
                    table.mutate(row, row_id)
            return {"affected": len(affected)}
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
                   if (qualifier is None or alias == qualifier) and name in table.schema]
        if not matches:
            raise DBError(f"unknown column {self.label(ref)}")
        if len(matches) > 1:
            raise DBError(f"ambiguous column {name}")
        return matches[0]

    def kind(self, key):
        alias, name = key
        return self.sources[alias].schema[name][0]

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
                        for name in table.schema:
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
    def scan(alias, table, condition=None):
        for _, row in table.records(condition):
            yield {(alias, name): value for name, value in row.items()}

    def joined(self, rows, join):
        alias, table, outer, left, op, right = join
        candidates = list(self.scan(alias, table))
        missing = {(alias, name): None for name in table.schema}
        for base in rows:
            matched = False
            for candidate in candidates:
                row = {**base, **candidate}
                if compare(row[left], op, row[right]):
                    yield row
                    matched = True
            if outer and not matched:
                yield {**base, **missing}

    def condition(self):
        if not self.sql.accept("WHERE"):
            return None
        key = self.bind(self.column_ref())
        op = self.sql.comparison()
        value = self.sql.literal()
        self.sql.check(self.kind(key), value)
        return key, op, value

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

    def execute(self, explain=False, analyze=False):
        specs = self.sql.series(self.projection)
        self.sql.need("FROM")
        alias, table = self.source()
        joins = []
        while (join := self.join()) is not None:
            joins.append(join)
        condition = self.condition()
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

        storage_condition = None
        if condition is not None:
            key, op, operand = condition
            if key[0] == alias:
                storage_condition = key[1], op, operand

        plan = [{"table": alias, "operation": "PRIMARY KEY SEARCH"
                 if table.uses_index(storage_condition) else "TABLE SCAN"}]
        plan.extend({"table": name, "operation": "NESTED LOOP LEFT JOIN"
                     if outer else "NESTED LOOP INNER JOIN"}
                    for name, _, outer, *_ in joins)
        if group_keys or aggregate:
            plan.append({"operation": "GROUP" if group_keys else "AGGREGATE"})
        if ordering:
            plan.append({"operation": "SORT"})
        if limit is not None:
            plan.append({"operation": "LIMIT", "count": limit})
        if explain and not analyze:
            return {"plan": plan}

        rows = self.scan(alias, table, storage_condition)
        visited = 0

        def count_rows(source):
            nonlocal visited
            for row in source:
                visited += 1
                yield row

        if analyze:
            rows = count_rows(rows)
        for join in joins:
            rows = self.joined(rows, join)
        if condition is not None:
            rows = filter(lambda row: compare(row[key], op, operand), rows)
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
        result = [[self.value(expression, group) for expression in projections]
                  for group in groups]
        if analyze:
            return {"plan": plan, "base_rows_read": visited, "rows_returned": len(result)}
        return {"columns": columns, "rows": result}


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


def run(path, source):
    script = iter(statements(source))
    first = next(script, None)
    if first is None:
        return
    with open_database(path) as store:
        connection = store.connection
        for tokens in chain((first,), script):
            command = tokens[0].upper()
            if command in ("BEGIN", "COMMIT", "ROLLBACK"):
                if len(tokens) != 1:
                    raise DBError(f"unexpected token {tokens[1]}")
                if command == "BEGIN":
                    if connection.in_transaction:
                        raise DBError("transaction already open")
                    connection.execute("BEGIN")
                else:
                    if not connection.in_transaction:
                        raise DBError(f"{command} requires an open transaction")
                    connection.execute(command)
                result = {"ok": True}
            else:
                autocommit = not connection.in_transaction
                if autocommit:
                    connection.execute("BEGIN" if command in ("SELECT", "EXPLAIN") else "BEGIN IMMEDIATE")
                statement = Statement(tokens, store)
                result = statement.execute()
                if statement.token is not None:
                    raise DBError(f"unexpected token {statement.token}")
                if autocommit:
                    connection.commit()
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if connection.in_transaction:
            raise DBError("unclosed transaction was rolled back")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("mini.db"))
    cli.add_argument("-e", help="SQL script (default: standard input)")
    args = cli.parse_args()
    try:
        run(args.db, sys.stdin.read() if args.e is None else args.e)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
