"""Γλώσσα τύπων: μεταβλητές (`ΗΜΕΡΕΣ_ΕΡΓΑΣΙΑΣ = 25`) και συναρτήσεις
(`ΠΡΟΣΑΥΞΗΣΗ(ώρες, συντ) = ώρες * ΩΡΟΜΙΣΘΙΟ * συντ`).

Χειρόγραφος tokenizer + recursive descent, ΧΩΡΙΣ `eval`. Αριθμοί `Decimal`.
Μία εντολή ανά γραμμή, σχόλια με `#`. Οι μεταβλητές αποτιμώνται τεμπέλικα
(η σειρά των γραμμών δεν παίζει ρόλο)· κύκλοι και αναδρομή = σφάλμα.

Τελεστές & συναρτήσεις όπως στην Python. Προτεραιότητα (χαμηλή → υψηλή):
or · and · not · σύγκριση (== != < <= > >=) · + - · * / % · μοναδιαίο - · ** · άτομο.
Ενσωματωμένες: if(σ, α, β) (lazy), round(x[, ψηφία=0]), min(...), max(...),
abs(x), int(x) (προς το μηδέν), floor(x).
Διαφορά από Python: το round είναι HALF_UP (round(2.5) == 3), όπως τα χρήματα.

Ενότητες: γραμμή `[όνομα]` ανοίγει ενότητα· ό,τι γράφεται πριν την πρώτη
είναι ΚΟΙΝΟ. `prog.section("όνομα")` = κοινά + ενότητα (η ενότητα μπορεί να
ξαναορίσει κοινό όνομα). Συναρτήσεις του host (Python) περνούν στο
`evaluate(..., functions={"ΦΜΥ": fn})` — δέχονται/επιστρέφουν αριθμούς.

    prog = parse("ΗΜΕΡΟΜΙΣΘΙΟ = ΜΙΚΤΑ / 25")
    prog.evaluate({"ΜΙΚΤΑ": 1000})  # {"ΗΜΕΡΟΜΙΣΘΙΟ": Decimal("40")}
"""

import re
from decimal import ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal, DecimalException

from misevent.domain.money import dec

_TOKEN = re.compile(
    r"(?P<ws>[ \t\r]+)|(?P<comment>\#[^\n]*)|(?P<nl>\n)"
    r"|(?P<num>\d+(?:\.\d+)?)|(?P<name>[^\W\d]\w*)|(?P<str>\"[^\"\n]*\")"
    r"|(?P<op>\*\*|==|!=|<=|>=|[-+*/%()=<>,\[\]])"
)
_KEYWORDS = {"and", "or", "not"}
_CMP = {"==", "!=", "<", "<=", ">", ">="}
_BUILTINS = {"if", "round", "min", "max", "abs", "int", "floor"}
_TRUE, _FALSE = Decimal(1), Decimal(0)


class FormulaError(ValueError):
    def __init__(self, msg: str, line: int = 0, col: int = 0):
        self.msg, self.line, self.col = msg, line, col
        super().__init__(f"γραμμή {line}, στήλη {col}: {msg}" if line else msg)


def _tokenize(text: str) -> list[tuple]:
    """→ [(είδος, τιμή, γραμμή, στήλη)], τελειώνει με ("eof", ...)."""
    out, line, start, pos = [], 1, 0, 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise FormulaError(f"άγνωστος χαρακτήρας «{text[pos]}»", line, pos - start + 1)
        kind, val, col = m.lastgroup, m.group(), pos - start + 1
        if kind == "nl":
            out.append(("nl", val, line, col))
            line, start = line + 1, m.end()
        elif kind == "name" and val in _KEYWORDS:
            out.append(("op", val, line, col))
        elif kind not in ("ws", "comment"):
            out.append((kind, val, line, col))
        pos = m.end()
    out.append(("eof", "", line, pos - start + 1))
    return out


class _Parser:
    """Κόμβοι AST ως tuples: ("num", D) ("var", όνομα, γρ, στ)
    ("call", όνομα, [ορίσματα], γρ, στ) ("op", τελεστής, [τελεστέοι], γρ, στ)."""

    def __init__(self, text: str):
        self.toks, self.i = _tokenize(text), 0

    def peek(self, val=None):
        t = self.toks[self.i]
        return t if val is None or (t[0] == "op" and t[1] == val) else None

    def next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def expect(self, val):
        t = self.next()
        if t[0] != "op" or t[1] != val:
            raise FormulaError(f"αναμενόταν «{val}», βρέθηκε «{t[1] or 'τέλος'}»", t[2], t[3])
        return t

    def name(self):
        t = self.next()
        if t[0] != "name":
            raise FormulaError(f"αναμενόταν όνομα, βρέθηκε «{t[1] or 'τέλος'}»", t[2], t[3])
        return t

    def program(self) -> "Program":
        prog = cur = Program()
        while self.peek()[0] != "eof":
            if self.peek()[0] == "nl":
                self.next()
                continue
            if t := self.peek("["):
                self.next()
                sec = self.name()[1]
                self.expect("]")
                if sec in prog.sections:
                    raise FormulaError(f"η ενότητα «{sec}» υπάρχει ήδη", t[2], t[3])
                cur = prog.sections[sec] = Program()
                self._end_of_line()
                continue
            _, nm, ln, cl = self.name()
            if nm in cur.vars or nm in cur.funcs:
                raise FormulaError(f"το «{nm}» ορίζεται δεύτερη φορά", ln, cl)
            if nm in _BUILTINS:
                raise FormulaError(f"το «{nm}» είναι ενσωματωμένη συνάρτηση", ln, cl)
            if self.peek("("):
                self.next()
                params = []
                if not self.peek(")"):
                    params.append(self.name()[1])
                    while self.peek(","):
                        self.next()
                        params.append(self.name()[1])
                self.expect(")")
                if len(set(params)) != len(params):
                    raise FormulaError(f"διπλή παράμετρος στο «{nm}»", ln, cl)
                self.expect("=")
                cur.funcs[nm] = (params, self.expr(), ln, cl, self.template())
            else:
                self.expect("=")
                cur.vars[nm] = (self.expr(), ln, cl, self.template())
            self._end_of_line()
        return prog

    def _end_of_line(self):
        t = self.peek()
        if t[0] not in ("nl", "eof"):
            raise FormulaError(f"περιττό «{t[1]}» στο τέλος της γραμμής", t[2], t[3])
        if t[0] == "nl":
            self.next()

    def template(self):
        """Προαιρετική επεξήγηση στο τέλος της γραμμής: "{ώρες} Ώρες Χ {συντ:.0%}"."""
        if self.peek()[0] == "str":
            return self.next()[1][1:-1]
        return None

    def _binary(self, ops, sub, once=False):
        left = sub()
        while (t := self.peek()) and t[0] == "op" and t[1] in ops:
            self.next()
            left = ("op", t[1], [left, sub()], t[2], t[3])
            if once:  # οι συγκρίσεις δεν αλυσοδένονται (1 < 2 < 3)
                break
        return left

    def expr(self):
        return self._binary({"or"}, self.and_)

    def and_(self):
        return self._binary({"and"}, self.not_)

    def not_(self):
        if t := self.peek("not"):
            self.next()
            return ("op", "not", [self.not_()], t[2], t[3])
        return self._binary(_CMP, self.add, once=True)

    def add(self):
        return self._binary({"+", "-"}, self.mul)

    def mul(self):
        return self._binary({"*", "/", "%"}, self.unary)

    def unary(self):
        if t := self.peek("-"):
            self.next()
            return ("op", "neg", [self.unary()], t[2], t[3])
        return self.power()

    def power(self):
        base = self.atom()
        if t := self.peek("**"):  # δεξιά προσεταιριστικό: 2**3**2 = 2**9
            self.next()
            return ("op", "**", [base, self.unary()], t[2], t[3])
        return base

    def atom(self):
        t = self.next()
        if t[0] == "num":
            return ("num", Decimal(t[1]))
        if t[0] == "name":
            if not self.peek("("):
                return ("var", t[1], t[2], t[3])
            self.next()
            args = []
            if not self.peek(")"):
                args.append(self.expr())
                while self.peek(","):
                    self.next()
                    args.append(self.expr())
            self.expect(")")
            return ("call", t[1], args, t[2], t[3])
        if t[0] == "op" and t[1] == "(":
            e = self.expr()
            self.expect(")")
            return e
        raise FormulaError(f"αναμενόταν τιμή, βρέθηκε «{t[1] or 'τέλος'}»", t[2], t[3])


def parse(text: str) -> "Program":
    return _Parser(text).program()


class _Limit(DecimalException):
    """Όριο της γλώσσας (όχι του decimal) — το μήνυμά του φτάνει στον χρήστη."""


def _power(a: Decimal, b: Decimal) -> Decimal:
    # ponytail: όριο εκθέτη ±100 — είσοδος χρήστη σε SaaS (10**10**10 = DoS)
    if abs(b) > 100:
        raise _Limit("εκθέτης εκτός ορίων (±100)")
    return a**b


def _bool(x: bool) -> Decimal:
    return _TRUE if x else _FALSE


_ARITH = {
    "+": lambda a, b: a + b,
    "-": lambda a, b: a - b,
    "*": lambda a, b: a * b,
    "/": lambda a, b: a / b,
    "%": lambda a, b: a % b,
    "**": lambda a, b: _power(a, b),
    "==": lambda a, b: _bool(a == b),
    "!=": lambda a, b: _bool(a != b),
    "<": lambda a, b: _bool(a < b),
    "<=": lambda a, b: _bool(a <= b),
    ">": lambda a, b: _bool(a > b),
    ">=": lambda a, b: _bool(a >= b),
}


# Προτεραιότητες για την επεξήγηση (παρενθέσεις μόνο όπου χρειάζονται)
_PREC = {"or": 1, "and": 2, "not": 3, "+": 5, "-": 5, "*": 6, "/": 6, "%": 6, "neg": 7, "**": 8}
_PREC.update(dict.fromkeys(_CMP, 4))
_SHOW = {"*": "×", "neg": "-", "not": "not "}


def _prec(node) -> int:
    return _PREC[node[1]] if node[0] == "op" else 9


def _fmt(v: Decimal) -> str:
    return format(v.normalize(), "f")


class _Shown:
    """Τιμή μέσα σε επεξήγηση: `{x}` → 5.45, `{x:.2f}` → 5.45, `{x:.0%}` → 25%."""

    def __init__(self, v: Decimal):
        self.v = v

    def __format__(self, spec: str) -> str:
        return format(self.v, spec) if spec else _fmt(self.v)


class _Names(dict):
    """Τα `{όνομα}` μιας επεξήγησης, λυμένα την ώρα της μορφοποίησης."""

    def __init__(self, resolve):
        super().__init__()
        self.resolve = resolve

    def __missing__(self, key):
        return self.resolve(key)


class Program:
    def __init__(self):
        self.vars: dict[str, tuple] = {}  # όνομα → (expr, γρ, στ, επεξήγηση)
        self.funcs: dict[str, tuple] = {}  # όνομα → (params, expr, γρ, στ, επεξήγηση)
        self.sections: dict[str, Program] = {}  # μόνο στο πρόγραμμα της ρίζας

    def section(self, name: str) -> "Program":
        """Κοινά + η ενότητα `name` (ό,τι ορίζει η ενότητα υπερισχύει)."""
        if name not in self.sections:
            raise FormulaError(f"λείπει η ενότητα «[{name}]»")
        sec, out = self.sections[name], Program()
        out.vars, out.funcs = {**self.vars, **sec.vars}, {**self.funcs, **sec.funcs}
        return out

    def evaluate(self, inputs=None, functions=None, names=None) -> dict[str, Decimal]:
        """Αποτιμά τις μεταβλητές `names` (όλες, αν λείπει) με τις εισόδους
        και τις συναρτήσεις του host."""
        return self.run(inputs, functions, names)[0]

    def explain(self, inputs=None, functions=None, names=None) -> dict[str, str]:
        """Επεξήγηση κάθε μεταβλητής και κάθε κλήσης συνάρτησης χρήστη, με τη
        σειρά που υπολογίστηκαν: {"ΠΡΟΣΑΥΞΗΣΗ(3, 0.25)": "3 Ώρες Χ ... = 4.0875"}.
        Χωρίς δική της επεξήγηση ("...") μια γραμμή δείχνει τον τύπο με τις τιμές."""
        return self.run(inputs, functions, names)[1]

    def run(self, inputs=None, functions=None, names=None):
        """(τιμές, επεξηγήσεις) με ΜΙΑ αποτίμηση."""
        env = {k: dec(v) for k, v in (inputs or {}).items()}
        host = functions or {}
        defs = [(nm, d[1], d[2]) for nm, d in self.vars.items()]
        defs += [(nm, d[2], d[3]) for nm, d in self.funcs.items()]
        for nm, ln, cl in defs:
            if nm in env:
                raise FormulaError(f"το «{nm}» είναι ήδη είσοδος", ln, cl)
            if nm in host:
                raise FormulaError(f"το «{nm}» είναι συνάρτηση του συστήματος", ln, cl)
        memo: dict[str, Decimal] = {}
        notes: dict[str, str] = {}
        active: set[str] = set()  # μεταβλητές/συναρτήσεις υπό αποτίμηση

        def describe(tpl, auto, val, local, ln, cl):
            text = auto
            if tpl is not None:
                try:
                    text = tpl.format_map(_Names(lambda k: _Shown(lookup(k, local, ln, cl))))
                except (ValueError, IndexError, AttributeError) as e:
                    raise FormulaError(f"λάθος στην επεξήγηση: {e}", ln, cl) from None
            return text if text == _fmt(val) else f"{text} = {_fmt(val)}"

        def lookup(nm, local, ln, cl):
            if local and nm in local:
                return local[nm]
            if nm in env:
                return env[nm]
            if nm in memo:
                return memo[nm]
            if nm in self.vars:
                if nm in active:
                    raise FormulaError(f"κυκλική εξάρτηση στο «{nm}»", ln, cl)
                expr, vln, vcl, tpl = self.vars[nm]
                active.add(nm)
                val, text = ev(expr, None)
                active.discard(nm)
                memo[nm] = val
                notes[nm] = describe(tpl, text, val, None, vln, vcl)
                return val
            if nm in self.funcs or nm in _BUILTINS or nm in host:
                raise FormulaError(f"το «{nm}» είναι συνάρτηση· λείπουν οι παρενθέσεις", ln, cl)
            raise FormulaError(f"άγνωστο όνομα «{nm}»", ln, cl)

        def call(nm, args, local, ln, cl):
            def arity(lo, hi=None):
                if not (lo <= len(args) <= (hi if hi is not None else lo)):
                    raise FormulaError(f"λάθος πλήθος ορισμάτων στο «{nm}»", ln, cl)

            if nm == "if":  # lazy: αποτιμάται μόνο ο κλάδος που επιλέγεται
                arity(3)
                return ev(args[1] if ev(args[0], local)[0] != 0 else args[2], local)
            if nm in _BUILTINS:
                pairs = [ev(a, local) for a in args]
                vals = [v for v, _ in pairs]
                text = f"{nm}({', '.join(t for _, t in pairs)})"
                if nm == "round":
                    arity(1, 2)
                    digits = vals[1] if len(vals) == 2 else Decimal(0)
                    if digits != digits.to_integral_value():
                        raise FormulaError("τα ψηφία του round πρέπει να είναι ακέραιος", ln, cl)
                    return vals[0].quantize(Decimal(1).scaleb(-int(digits)), ROUND_HALF_UP), text
                if nm in ("min", "max"):
                    arity(1, len(args) or 1)
                    return (min(vals) if nm == "min" else max(vals)), text
                arity(1)
                if nm == "abs":
                    return abs(vals[0]), text
                return vals[0].to_integral_value(ROUND_DOWN if nm == "int" else ROUND_FLOOR), text
            if nm in host:
                pairs = [ev(a, local) for a in args]
                try:
                    val = dec(host[nm](*(v for v, _ in pairs)))
                except (TypeError, ValueError) as e:
                    raise FormulaError(f"{nm}: {e}", ln, cl) from None
                label = f"{nm}({', '.join(_fmt(v) for v, _ in pairs)})"
                notes[label] = _fmt(val)
                return val, label
            if nm not in self.funcs:
                what = "είναι μεταβλητή" if nm in self.vars or nm in env else "δεν ορίζεται"
                raise FormulaError(f"η συνάρτηση «{nm}» {what}", ln, cl)
            params, body, fln, fcl, tpl = self.funcs[nm]
            arity(len(params))
            if nm in active:
                raise FormulaError(f"αναδρομή στη συνάρτηση «{nm}»", ln, cl)
            vals = [ev(a, local)[0] for a in args]
            label = f"{nm}({', '.join(_fmt(v) for v in vals)})"
            scope = dict(zip(params, vals))
            active.add(nm)
            try:
                val, text = ev(body, scope)
            finally:
                active.discard(nm)
            notes[label] = describe(tpl, text, val, scope, fln, fcl)
            return val, label

        def ev(node, local) -> tuple[Decimal, str]:
            kind = node[0]
            if kind == "num":
                return node[1], _fmt(node[1])
            if kind == "var":
                val = lookup(node[1], local, node[2], node[3])
                return val, f"{node[1]} {_fmt(val)}"
            if kind == "call":
                return call(node[1], node[2], local, node[3], node[4])
            _, op, xs, ln, cl = node
            p = _PREC[op]
            if op in ("neg", "not"):
                v, t = ev(xs[0], local)
                t = f"({t})" if _prec(xs[0]) < p else t
                return (-v if op == "neg" else _bool(v == 0)), _SHOW[op] + t
            a, ta = ev(xs[0], local)
            if op == "and" and a == 0 or op == "or" and a != 0:  # βραχυκύκλωμα
                return _bool(op == "or"), ta
            b, tb = ev(xs[1], local)
            # ** δεξιά προσεταιριστικό: 2**3**2 χωρίς παρενθέσεις, (2**3)**2 με
            ta = f"({ta})" if _prec(xs[0]) < p + (op == "**") else ta
            tb = f"({tb})" if _prec(xs[1]) < p + (op != "**") else tb
            text = f"{ta} {_SHOW.get(op, op)} {tb}"
            if op in ("and", "or"):  # ο αριστερός δεν αποφάσισε: αποφασίζει ο δεξιός
                return _bool(b != 0), text
            try:
                return _ARITH[op](a, b), text
            except _Limit as e:
                raise FormulaError(f"αδύνατη πράξη «{a} {op} {b}»: {e}", ln, cl) from None
            except DecimalException:
                raise FormulaError(f"αδύνατη πράξη «{a} {op} {b}»", ln, cl) from None

        wanted = self.vars if names is None else names
        for nm in wanted:
            if nm not in self.vars:
                raise FormulaError(f"δεν ορίζεται το υποχρεωτικό «{nm}»")
        values = {nm: lookup(nm, None, *self.vars[nm][1:3]) for nm in wanted}
        return values, notes
