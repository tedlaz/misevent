from decimal import Decimal as D

import pytest

from misevent.domain.formula import FormulaError, parse


def run(text, **inputs):
    return parse(text).evaluate(inputs)


def test_variables_precedence_and_order_independence():
    r = run(
        """
        # σχόλιο
        ΗΜΕΡΟΜΙΣΘΙΟ = ΜΙΚΤΑ / ΗΜΕΡΕΣ_ΕΡΓΑΣΙΑΣ   # ορίζεται πριν τις ημέρες
        ΗΜΕΡΕΣ_ΕΡΓΑΣΙΑΣ = 25
        Π = 2 + 3 * 4 ** 2 - -1
        ΔΥΝ = 2 ** 3 ** 2
        ΥΠΟΛ = 7 % 3
        """,
        ΜΙΚΤΑ=1000,
    )
    assert r == {
        "ΗΜΕΡΟΜΙΣΘΙΟ": D(40),
        "ΗΜΕΡΕΣ_ΕΡΓΑΣΙΑΣ": D(25),
        "Π": D(51),
        "ΔΥΝ": D(512),
        "ΥΠΟΛ": D(1),
    }


def test_decimal_exact_and_round_half_up():
    r = run("Α = 0.1 + 0.2\nΒ = round(2.675, 2)\nΓ = round(Χ)", Χ=2.5)
    assert r == {"Α": D("0.3"), "Β": D("2.68"), "Γ": D(3)}  # Python: 2.67, 2


def test_user_functions_builtins_and_logic():
    r = run(
        """
        ΠΡΟΣΑΥΞΗΣΗ(ώρες, συντ) = ώρες * ΩΡΟΜΙΣΘΙΟ * συντ
        ΝΥΧΤΑ = round(ΠΡΟΣΑΥΞΗΣΗ(ΩΡΕΣ_ΝΥΧΤΑΣ, 0.25), 2)
        ΕΠΙΔΟΜΑ = if(ΠΑΙΔΙΑ >= 3 and not ΜΙΚΤΑ > 2000, 50, 0)
        ΑΣΦΑΛΕΣ = if(ΠΑΙΔΙΑ == 0, 1 / ΠΑΙΔΙΑ, 7)
        ΟΡΙΑ = min(max(ΜΙΚΤΑ, 100), 1500) + abs(-2) + int(2.9) + int(-2.5) + floor(-0.5)
        Ή_ΚΑΤΙ = 0 or 3 != 3
        """,
        ΩΡΟΜΙΣΘΙΟ=D("7.37"),
        ΩΡΕΣ_ΝΥΧΤΑΣ=10,
        ΠΑΙΔΙΑ=3,
        ΜΙΚΤΑ=1800,
    )
    assert r["ΝΥΧΤΑ"] == D("18.43")  # 18.425 → HALF_UP
    assert r["ΕΠΙΔΟΜΑ"] == 50
    assert r["ΑΣΦΑΛΕΣ"] == 7  # ο κλάδος 1/0 δεν αποτιμάται
    assert r["ΟΡΙΑ"] == 1500 + 2 + 2 - 2 - 1
    assert r["Ή_ΚΑΤΙ"] == 0


@pytest.mark.parametrize(
    "text, inputs, msg, line, col",
    [
        ("Α = Β\nΒ = Α", {}, "κυκλική", 2, 5),
        ("Α = 1\nΒ = Γ + 1", {}, "άγνωστο όνομα «Γ»", 2, 5),
        ("Α = (1 + 2", {}, "αναμενόταν «)»", 1, 11),
        ("Α = 1\nΑ = 2", {}, "δεύτερη φορά", 2, 1),
        ("Χ = 1", {"Χ": 2}, "ήδη είσοδος", 1, 1),
        ("max = 1", {}, "ενσωματωμένη", 1, 1),
        ("Φ(α) = Φ(α)\nΑ = Φ(1)", {}, "αναδρομή", 1, 8),
        ("Φ(α) = α\nΑ = Φ(1, 2)", {}, "πλήθος ορισμάτων", 2, 5),
        ("Α = 1 / 0", {}, "αδύνατη πράξη", 1, 7),
        ("Α = 1 2", {}, "περιττό", 1, 7),
        ("Α = 1 $", {}, "άγνωστος χαρακτήρας", 1, 7),
        ("Α = 1 < 2 < 3", {}, "περιττό", 1, 11),
    ],
)
def test_errors_carry_position(text, inputs, msg, line, col):
    with pytest.raises(FormulaError) as e:
        parse(text).evaluate(inputs)
    assert msg in e.value.msg
    assert (e.value.line, e.value.col) == (line, col)


def test_explain_with_template_and_auto():
    prog = parse(
        """
        Π(ώρες, συντ) = ώρες * ΩΡΟΜΙΣΘΙΟ * συντ  "{ώρες} Ώρες Χ ΩΡΟΜΙΣΘΙΟ {ΩΡΟΜΙΣΘΙΟ} Χ {συντ:.0%}"
        ΝΥΧΤΑ = round(Π(3, 0.25), 2)
        ΗΜΕΡΕΣ = 25
        ΗΜΕΡΟΜΙΣΘΙΟ = (ΜΙΚΤΑ - 100) / ΗΜΕΡΕΣ
        ΕΠΙΔΟΜΑ = if(ΗΜΕΡΕΣ > 20, 10, 1 / 0)
        """
    )
    assert prog.explain({"ΩΡΟΜΙΣΘΙΟ": D("5.45"), "ΜΙΚΤΑ": 1100}) == {
        "Π(3, 0.25)": "3 Ώρες Χ ΩΡΟΜΙΣΘΙΟ 5.45 Χ 25% = 4.0875",
        "ΝΥΧΤΑ": "round(Π(3, 0.25), 2) = 4.09",
        "ΗΜΕΡΕΣ": "25",
        "ΗΜΕΡΟΜΙΣΘΙΟ": "(ΜΙΚΤΑ 1100 - 100) / ΗΜΕΡΕΣ 25 = 40",
        "ΕΠΙΔΟΜΑ": "10",
    }


def test_explain_bad_template_name():
    with pytest.raises(FormulaError) as e:
        parse('Α = 1  "{Β}"').explain()
    assert "άγνωστο όνομα «Β»" in e.value.msg and e.value.line == 1


def test_sections_host_functions_and_requested_names():
    prog = parse(
        """
        ΠΕΡΙΟΔΟΙ = 14
        ΦΟΡΟΣ_ = ΦΜΥ(ΜΙΚΤΑ, ΠΕΡΙΟΔΟΙ)
        ΑΧΡΗΣΙΜΟ = ΔΕΝ_ΔΟΘΗΚΕ * 2
        [δώρο]
        ΠΕΡΙΟΔΟΙ = 28
        """
    )
    fmy = {"ΦΜΥ": lambda x, n: x / n}
    assert prog.section("δώρο").evaluate({"ΜΙΚΤΑ": 56}, fmy, ["ΦΟΡΟΣ_"]) == {"ΦΟΡΟΣ_": 2}
    v, notes = prog.run({"ΜΙΚΤΑ": 56}, fmy, ["ΦΟΡΟΣ_"])
    assert v == {"ΦΟΡΟΣ_": 4} and notes["ΦΜΥ(56, 14)"] == "4"
    with pytest.raises(FormulaError, match="ενότητα"):
        prog.section("άγνωστη")
    with pytest.raises(FormulaError, match="υποχρεωτικό"):
        prog.evaluate({"ΜΙΚΤΑ": 1}, fmy, ["ΛΕΙΠΕΙ"])
    with pytest.raises(FormulaError, match="συνάρτηση του συστήματος"):
        parse("ΦΜΥ = 1").evaluate({}, fmy)
    with pytest.raises(FormulaError, match="εκθέτης"):
        run("Α = 10 ** 101")
    with pytest.raises(FormulaError, match="υπάρχει ήδη"):
        parse("[α]\n[α]")
