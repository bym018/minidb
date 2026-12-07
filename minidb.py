"""Local relational database with paged storage and WAL transactions."""
import argparse
import json
import math
from itertools import chain, islice
from pathlib import Path
import re
import sys
import sqlite3

from predicate import COMPARISONS, compare, parse_where
from storage import open_database


class DBError(ValueError):
    pass


TOKEN = re.compile(r"\s+|--[^\n]*|'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|<>|!=|<=|>=|[(),;*=<>]|.", re.S)
NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")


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
        if re.fullmatch(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
            real = float(value)
            if not math.isfinite(real):
                raise DBError("REAL must be finite")
            return real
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
        if kind not in ("INT", "REAL", "TEXT"):
            raise DBError("expected INT, REAL or TEXT")
        default = None
        has_default = False
        constraints = {}
        while True:
            if not has_default and self.accept("DEFAULT"):
                default = self.literal()
                has_default = True
            elif primary_keys is not None and self.accept("PRIMARY"):
                self.need("KEY")
                if primary_keys:
                    raise DBError("only one PRIMARY KEY is supported")
                primary_keys.append(name)
            elif self.accept("UNIQUE"):
                if constraints.get("unique"):
                    raise DBError("duplicate UNIQUE constraint")
                constraints["unique"] = True
            elif self.accept("NOT"):
                self.need("NULL")
                if constraints.get("not_null"):
                    raise DBError("duplicate NOT NULL constraint")
                constraints["not_null"] = True
            else:
                break
        default = self.typed_value(kind, default)
        if has_default and default is None and (
                constraints.get("not_null") or (primary_keys and name in primary_keys)):
            raise DBError("non-null column cannot have DEFAULT NULL")
        return name, [kind, default, constraints] if constraints else [kind, default]

    @staticmethod
    def typed_value(kind, value):
        if value is None:
            return None
        if kind == "REAL" and isinstance(value, (int, float)):
            try:
                real = float(value)
            except OverflowError as exc:
                raise DBError("REAL must be finite") from exc
            if math.isfinite(real):
                return real
            raise DBError("REAL must be finite")
        if not isinstance(value, {"INT": int, "REAL": float, "TEXT": str}[kind]):
            raise DBError(f"expected {kind}, got {value!r}")
        return value

    def column(self, table):
        name = self.name()
        if name not in table.schema:
            raise DBError(f"unknown column {name}")
        return name

    def comparison(self):
        op = self.take()
        if op not in COMPARISONS:
            raise DBError(f"unknown operator {op}")
        return op

    def execute(self):
        command = self.take().upper()
        if command == "CREATE":
            unique = self.accept("UNIQUE")
            if unique or self.accept("INDEX"):
                if unique:
                    self.need("INDEX")
                name = self.name()
                self.need("ON")
                table = self.table()
                self.need("(")
                column = self.column(table)
                self.need(")")
                table.add_index(name, column, unique)
                return {"ok": True}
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
            table = self.store.create(name, schema, primary_keys[0] if primary_keys else None)
            for column, field in schema.items():
                if len(field) > 2 and field[2].get("unique"):
                    table.add_index(f"{name}.{column}", column, unique=True)
        elif command == "DROP":
            if self.accept("INDEX"):
                name = self.name()
                if not self.store.drop_index(name):
                    raise DBError(f"unknown index {name}")
                return {"ok": True}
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
                indexed = len(field) > 2 and field[2].get("unique")
                schema[name] = field
                for row_id, row in list(table.records()):
                    row[name] = field[1]
                    table.mutate(row, row_id)
                if indexed:
                    table.add_index(f"{table.name}.{name}", name, unique=True)
            else:
                self.need("DROP")
                self.accept("COLUMN")
                name = self.column(table)
                if name == table.primary_key:
                    raise DBError("cannot drop PRIMARY KEY column")
                if len(schema) == 1:
                    raise DBError("cannot drop last column")
                table.drop_column_indexes(name)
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
            if len(set(names)) != len(names):
                raise DBError("duplicate insert column")
            affected = 0
            while True:
                self.need("(")
                values = self.series(self.literal)
                self.need(")")
                if len(names) != len(values):
                    raise DBError("invalid insert value count")
                row = {name: field[1] for name, field in schema.items()}
                for name, value in zip(names, values):
                    row[name] = self.typed_value(schema[name][0], value)
                table.mutate(row)
                affected += 1
                if not self.accept(","):
                    return {"affected": affected}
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
                value = self.typed_value(table.schema[name][0], self.literal())
            condition = parse_where(self, lambda: self.column(table), lambda key: table.schema[key][0])
            terms = [] if condition is None else [(term.key, term.op, term.value)
                                                  for term in condition.conjuncts()]
            path, _ = table.choose_path(terms)
            records = table.records(path)
            if condition is not None:
                records = ((row_id, row) for row_id, row in records if condition.evaluate(row))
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
        if function == "sum" and self.kind(key) not in ("INT", "REAL"):
            raise DBError("SUM requires a numeric column")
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
        kinds = {self.kind(left), self.kind(right)}
        if len(kinds) > 1 and kinds != {"INT", "REAL"}:
            raise DBError("JOIN compares columns of different types")
        return alias, table, outer, left, op, right

    @staticmethod
    def scan(alias, table, path=None):
        for _, row in table.records(path):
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
        if not values:
            return None
        total = sum(values)
        if isinstance(total, float) and not math.isfinite(total):
            raise DBError("SUM result is not a finite REAL")
        return total

    def execute(self, explain=False, analyze=False):
        specs = self.sql.series(self.projection)
        self.sql.need("FROM")
        alias, table = self.source()
        joins = []
        while (join := self.join()) is not None:
            joins.append(join)
        condition = parse_where(self.sql, lambda: self.bind(self.column_ref()), self.kind)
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

        terms = [] if condition is None else [(term.key[1], term.op, term.value)
                                              for term in condition.conjuncts() if term.key[0] == alias]
        path, candidates = table.choose_path(terms)
        access = {"table": alias, "operation": "TABLE SCAN"}
        if path is not None:
            column, op, value = path.condition
            access.update(operation="PRIMARY KEY SEARCH" if path.index_id is None else "INDEX SEARCH",
                          index=path.name, search={"column": column, "operator": op, "value": value})
        if candidates:
            access["candidates"] = candidates
        plan = [access]
        plan.extend({"table": name, "operation": "NESTED LOOP LEFT JOIN"
                     if outer else "NESTED LOOP INNER JOIN"}
                    for name, _, outer, *_ in joins)
        if condition is not None:
            plan.append({"operation": "FILTER", "condition": condition.describe()})
        if group_keys or aggregate:
            plan.append({"operation": "GROUP" if group_keys else "AGGREGATE"})
        if ordering:
            plan.append({"operation": "SORT"})
        if limit is not None:
            plan.append({"operation": "LIMIT", "count": limit})
        if explain and not analyze:
            return {"plan": plan}

        rows = self.scan(alias, table, path)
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
            rows = filter(condition.evaluate, rows)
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
        result = ([self.value(expression, group) for expression in projections] for group in groups)
        if analyze:
            returned = sum(1 for _ in result)
            return {"plan": plan, "base_rows_read": visited, "rows_returned": returned}
        return {"columns": columns, "rows": list(result)}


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


def transaction_command(connection, tokens):
    command = tokens[0].upper()
    if len(tokens) != 1:
        raise DBError(f"unexpected token {tokens[1]}")
    if command == "BEGIN":
        if connection.in_transaction:
            raise DBError("transaction already open")
    elif not connection.in_transaction:
        raise DBError(f"{command} requires an open transaction")
    connection.execute(command)
    return {"ok": True}


def execute_statement(store, tokens, recover):
    connection = store.connection
    command = tokens[0].upper()
    if command in ("BEGIN", "COMMIT", "ROLLBACK"):
        return transaction_command(connection, tokens)

    autocommit = not connection.in_transaction
    if autocommit:
        connection.execute("BEGIN" if command in ("SELECT", "EXPLAIN") else "BEGIN IMMEDIATE")
    elif recover:
        connection.execute("SAVEPOINT minidb_statement")
    try:
        statement = Statement(tokens, store)
        result = statement.execute()
        if statement.token is not None:
            raise DBError(f"unexpected token {statement.token}")
    except ValueError:
        if autocommit:
            connection.rollback()
        elif recover:
            connection.execute("ROLLBACK TO minidb_statement")
            connection.execute("RELEASE minidb_statement")
        raise
    if autocommit:
        connection.commit()
    elif recover:
        connection.execute("RELEASE minidb_statement")
    return result


def run(path, source, recover=False):
    script = iter(statements(source))
    first = next(script, None)
    if first is None:
        return 0
    failed = False
    with open_database(path) as store:
        for position, tokens in enumerate(chain((first,), script), 1):
            try:
                result = execute_statement(store, tokens, recover)
            except ValueError as exc:
                if not recover:
                    raise
                print(f"error: statement {position}: {exc}", file=sys.stderr, flush=True)
                failed = True
                continue
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if store.connection.in_transaction:
            raise DBError("unclosed transaction was rolled back")
    return int(failed)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("mini.db"))
    cli.add_argument("-e", help="SQL script (default: standard input)")
    cli.add_argument("--continue-on-error", action="store_true",
                     help="roll back failed statements and continue the script")
    args = cli.parse_args()
    try:
        return run(args.db, sys.stdin.read() if args.e is None else args.e,
                   recover=args.continue_on_error)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
