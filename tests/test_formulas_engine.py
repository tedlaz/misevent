"""Οι ΤΥΠΟΙ ΜΙΣΘΟΔΟΣΙΑΣ ως χρονολογημένη παράμετρος (οικογένεια `formulas`).

Τα ποσά τα φυλάνε τα golden/conformance tests· εδώ φυλάγεται η ΔΙΑΔΡΟΜΗ:
αρχικό κείμενο, έλεγχος πριν την αποθήκευση, ισχύς κατά περίοδο, επεξήγηση.
"""

import json
from datetime import date
from pathlib import Path

import _bootstrap  # noqa: F401
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _fresh_service():
    import os
    import tempfile

    from misevent.app.services import PayrollService
    from misevent.domain.projections import Projections
    from misevent.persistence.database import Database

    store = Database(os.path.join(tempfile.mkdtemp(), "f.db")).store("test")
    proj = Projections()
    store.subscribe(proj.handle)
    return PayrollService(store, proj)


def test_init_file_carries_the_default_formulas():
    """Το `data/init_parameters.json` (η ΜΟΝΗ πηγή αρχικών τιμών) κουβαλά
    ΑΚΡΙΒΩΣ το κείμενο του `rules/formulas.txt`."""
    doc = json.loads((ROOT / "data" / "init_parameters.json").read_text(encoding="utf-8"))
    entries = doc["families"]["formulas"]["entries"]
    txt = (ROOT / "misevent" / "rules" / "formulas.txt").read_text(encoding="utf-8")
    assert [e["source"] for e in entries] == [txt]


def test_default_formulas_pass_their_own_check():
    from misevent.domain import payroll_engine as pe
    from misevent.rules import config

    sample = pe.check_formulas(config.DEFAULT_FORMULAS_FILE.read_text(encoding="utf-8"))
    assert sample.gross > 0 and "ΜΙΚΤΑ" in sample.explain


def test_broken_formula_is_rejected_with_its_line(fresh_system):
    svc = _fresh_service()
    svc.confirm_default_parameters()
    from misevent.rules import config

    good = config.formulas_for(date(2026, 1, 1)).source
    with pytest.raises(ValueError, match="γραμμή 2"):
        svc.define_formulas(date(2026, 7, 1), "Α = 1\nΒ = (2 +\n" + good)
    with pytest.raises(ValueError, match="ΑΓΝΩΣΤΟ"):  # άγνωστο όνομα σε ενότητα
        svc.define_formulas(date(2026, 7, 1), good.replace(
            "ΚΑΘΑΡΑ = ΦΟΡΟΛΟΓΗΤΕΟ - ΦΟΡΟΣ", "ΚΑΘΑΡΑ = ΦΟΡΟΛΟΓΗΤΕΟ - ΑΓΝΩΣΤΟ"))
    with pytest.raises(ValueError, match="ΚΑΘΑΡΑ"):  # λείπει υποχρεωτικό
        svc.define_formulas(date(2026, 7, 1), good.replace(
            "ΚΑΘΑΡΑ = ΦΟΡΟΛΟΓΗΤΕΟ - ΦΟΡΟΣ", ""))
    assert config.formulas_for(date(2026, 8, 1)).source == good  # τίποτα δεν γράφτηκε


def test_new_formulas_change_only_later_periods(fresh_system):
    """Νέα εγγραφή από 1/7: ο Ιούνιος υπολογίζεται με τους παλιούς τύπους."""
    from misevent.domain import payroll_engine as pe
    from misevent.rules import config

    svc = _fresh_service()
    svc.confirm_default_parameters()
    old = config.formulas_for(date(2026, 6, 30)).source
    # επίδομα 50 € σε κάθε μισθωτό, μέσα στη βάση των μικτών
    new = old.replace(
        "[μισθωτός]\n",
        '[μισθωτός]\nΕΠΙΔΟΜΑ = 50  "επίδομα"\n', 1,
    ).replace(
        "ΒΑΣΗ = max(0, ΜΙΣΘΟΣ - ΗΜΕΡΕΣ_ΑΝΕΥ_ΑΠΟΔΟΧΩΝ * ΜΙΣΘΟΣ / ΗΜΕΡΕΣ_ΒΑΣΗΣ)",
        "ΒΑΣΗ = max(0, ΜΙΣΘΟΣ - ΗΜΕΡΕΣ_ΑΝΕΥ_ΑΠΟΔΟΧΩΝ * ΜΙΣΘΟΣ / ΗΜΕΡΕΣ_ΒΑΣΗΣ) + ΕΠΙΔΟΜΑ", 1,
    )
    svc.define_formulas(date(2026, 7, 1), new)

    june = pe.calc_monthly(1000.0, 0, date(2026, 6, 30))
    july = pe.calc_monthly(1000.0, 0, date(2026, 7, 31))
    assert june.gross == 1000.0
    assert july.gross == 1050.0
    assert july.explain["ΕΠΙΔΟΜΑ"] == "επίδομα = 50"


def test_stored_formulas_missing_a_newer_section_fall_back(monkeypatch):
    """Κείμενο αποθηκευμένο πριν προστεθεί μια ενότητα (π.χ. `[ωρομίσθιο]`)
    δεν ρίχνει τις παρουσίες: η ενότητα λείπει -> παίρνει την προτεινόμενη."""
    from misevent.domain import payroll_engine as pe
    from misevent.domain import work_hours
    from misevent.rules import config

    old = _default_source().split("[ωρομίσθιο]")[0]
    monkeypatch.setattr(pe, "formulas_for", lambda d: config.Formulas(d, old))
    assert work_hours.hourly_rate("monthly", 1000.0, 0.0, 40.0, date(2026, 6, 1)) > 0
    with pytest.raises(ValueError):  # ο έλεγχος πριν την αποθήκευση μένει αυστηρός
        pe.check_formulas(old)


def test_payslip_explanation_covers_every_step():
    from misevent.domain import payroll_engine as pe

    r = pe.calc_monthly(1000.0, 1, date(2026, 6, 30), unpaid_days=1)
    for name in ("ΒΑΣΗ", "ΜΙΚΤΑ", "ΑΣΦΑΛΙΣΤΕΕΣ", "ΕΙΣΦΟΡΕΣ_ΕΡΓΑΖΟΜΕΝΟΥ",
                 "ΦΟΡΟΛΟΓΗΤΕΟ", "ΦΟΡΟΣ", "ΚΑΘΑΡΑ"):
        assert name in r.explain, name
    assert r.explain["ΒΑΣΗ"].startswith("μισθός 1000.00 − 1 άνευ × 1000.00 / 25 = 960")


def test_premium_line_explains_hours_rate_and_percentage():
    from misevent.domain import work_hours as wh
    from misevent.rules import config

    on = date(2026, 2, 1)
    sup = wh.pay_supplement(5.45, {"normal_n": 3}, config.work_hour_rules_for(on), on)
    assert sup["lines"]["normal_n"]["explain"] == "3 ώρες × ωρομίσθιο 5.45 × 0.25 = 4.09"


def test_settings_formulas_modal_and_check(fresh_system):
    from _bootstrap import ui_client

    import webapp

    client = ui_client(webapp.create_app())
    page = client.get("/settings/formulas/modal")
    assert page.status_code == 200 and "Τύποι μισθοδοσίας" in page.get_data(as_text=True)
    ok = client.post("/settings/formulas/check", data={"source": _default_source()})
    assert "Όλες οι ενότητες υπολογίζονται" in ok.get_data(as_text=True)
    bad = client.post("/settings/formulas/check", data={"source": "Α = (1"})
    assert "γραμμή 1" in bad.get_data(as_text=True)


def _default_source():
    from misevent.rules import config

    return config.DEFAULT_FORMULAS_FILE.read_text(encoding="utf-8")
