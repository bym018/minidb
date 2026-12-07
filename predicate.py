"""Bound WHERE expressions with SQL three-valued evaluation."""
from dataclasses import dataclass
import json
import operator


COMPARISONS = {
    "=": operator.eq, "!=": operator.ne, "<>": operator.ne,
    "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge,
}


def compare(left, op, right):
    if left is None or right is None:
        return None
    return COMPARISONS[op](left, right)


@dataclass(frozen=True)
class Condition:
    key: object
    op: str
    value: object = None

    def evaluate(self, row):
        left = row[self.key]
        if self.op == "IS NULL":
            return left is None
        if self.op == "IS NOT NULL":
            return left is not None
        return compare(left, self.op, self.value)

    def conjuncts(self):
        yield self

    def describe(self):
        key = ".".join(self.key) if isinstance(self.key, tuple) else self.key
        if self.op.startswith("IS "):
            return f"{key} {self.op}"
        value = "NULL" if self.value is None else json.dumps(self.value, ensure_ascii=False)
        return f"{key} {self.op} {value}"


@dataclass(frozen=True)
class Boolean:
    op: str
    terms: tuple

    def evaluate(self, row):
        decisive = self.op == "OR"
        unknown = False
        for term in self.terms:
            value = term.evaluate(row)
            if value is decisive:
                return decisive
            unknown = unknown or value is None
        return None if unknown else not decisive

    def conjuncts(self):
        if self.op == "OR":
            return
        for term in self.terms:
            yield from term.conjuncts()

    def describe(self):
        return "(" + f" {self.op} ".join(term.describe() for term in self.terms) + ")"


def parse_where(sql, column, kind):
    if not sql.accept("WHERE"):
        return None

    def atom():
        if sql.accept("("):
            expression = alternatives()
            sql.need(")")
            return expression
        key = column()
        if sql.accept("IS"):
            negated = sql.accept("NOT")
            sql.need("NULL")
            return Condition(key, "IS NOT NULL" if negated else "IS NULL")
        op = sql.comparison()
        return Condition(key, op, sql.typed_value(kind(key), sql.literal()))

    def combine(op, parse):
        terms = [parse()]
        while sql.accept(op):
            terms.append(parse())
        return terms[0] if len(terms) == 1 else Boolean(op, tuple(terms))

    def alternatives():
        return combine("OR", lambda: combine("AND", atom))

    return alternatives()
