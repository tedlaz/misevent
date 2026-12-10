"""
Payroll Engine — καθαρές συναρτήσεις υπολογισμού.

Απλοποιήσεις (σημειωμένες για μελλοντική επέκταση):
- ΦΜΥ: αναγωγή σε ετήσιο, εφαρμογή κλίμακας & μείωσης τέκνων, διαίρεση με
  τον ίδιο συντελεστή (η κλασική μέθοδος παρακράτησης — `periodic_fmy`).
  Ολόκληρος μισθός (μηνιαία μισθοδοσία, **Δώρο Χριστουγέννων**) → **x14**·
  αμοιβή ~μισού μισθού (**Δώρο Πάσχα**, **Επίδομα Αδείας**) → **x28**.
  Δεν υπολογίζεται ειδική εισφορά αλληλεγγύης (καταργημένη) ούτε ειδικές
  κατηγορίες.
- Ασθένεια: το τριήμερο εργοδότη και η αφαίρεση του επιδόματος ΕΦΚΑ
  εφαρμόζονται ως ΠΕΡΙΚΟΠΗ μικτών (`sick_deduction`). Η ταξινόμηση των ημερών
  (τριήμερο / πληρωμένες / πάνω από το όριο) γίνεται στα projections
  (`EmploymentState.sick_day_map`) — εδώ έρχονται έτοιμα νούμερα.
- Δώρα: αναλογία με βάση ημερολογιακές ημέρες απασχόλησης στην περίοδο
  αναφοράς, με προσαύξηση 0,04166.
"""

import math
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

from misevent.domain import formula
from misevent.domain.money import cents, eur, r2
from misevent.rules.calendar_gr import holy_wednesday
from misevent.rules.config import (
    ANNUAL_SALARIES,
    FORMULAS_HISTORY,
    GIFT_LEAVE_COEFFICIENT,
    efka_rates_for,
    formulas_for,
    labor_subsidy_for,
    minimum_wage_for,
    tax_scale_for,
)

# Οι υπολογισμοί κρατήσεων γίνονται σε ΑΚΕΡΑΙΑ cents (`money`): κάθε ποσό
# στρογγυλεύεται ΜΙΑ φορά (HALF_UP) και η ταυτότητα μικτά − εισφορές − ΦΜΥ =
# καθαρό ισχύει ΑΚΡΙΒΩΣ. Είσοδος/έξοδος σε ευρώ (events, UI, ΑΠΔ).
# ponytail: οι νομοθετικές παράμετροι (κλίμακα ΦΜΥ, πλαφόν, κατώτατος) μένουν
# σε ευρώ στο config — μετατρέπονται εδώ· πλήρη cents στο log αν χρειαστεί.


# ------------------------------------------------------------------ ΦΜΥ
def annual_income_tax(
    annual_taxable: float,
    children: int,
    on: date,
    birth_date: date | None = None,
) -> float:
    """Ετήσιος φόρος: η ΛΟΓΙΚΗ ζει στο ΚΑΘΕΣΤΩΣ της κλίμακας που ισχύει την
    `on` (config.TAX_MODELS — π.χ. το καθεστώς 2026 έχει συντελεστές ανά
    τέκνα/ηλικία). `birth_date`: για καθεστώτα με παράμετρο ηλικίας —
    ``None`` χρησιμοποιεί τον συντελεστή ενηλίκου."""
    scale = tax_scale_for(on)
    return scale.annual_tax(annual_taxable, children, birth_date, on)


def periodic_fmy(
    taxable: float,
    children: int,
    on: date,
    birth_date: date | None = None,
    periods: float = ANNUAL_SALARIES,
) -> float:
    """Παρακράτηση ΦΜΥ με **αναγωγή σε ετήσιο εισόδημα**: το φορολογητέο
    πολλαπλασιάζεται επί `periods`, εφαρμόζεται η κλίμακα, και ο ετήσιος
    φόρος διαιρείται πάλι διά `periods`.

    `periods` = πόσες φορές «χωράει» η αμοιβή σε ένα έτος:
    - **14** (`ANNUAL_SALARIES`) για ολόκληρο μισθό — μηνιαία μισθοδοσία,
      Δώρο Χριστουγέννων.
    - **28** για αμοιβή περίπου ΜΙΣΟΥ μισθού — Δώρο Πάσχα, Επίδομα Αδείας."""
    annual = taxable * periods
    return r2(annual_income_tax(annual, children, on, birth_date) / periods)


def monthly_fmy(
    monthly_taxable: float,
    children: int,
    on: date,
    birth_date: date | None = None,
) -> float:
    return periodic_fmy(monthly_taxable, children, on, birth_date, ANNUAL_SALARIES)


# --------------------------------------------------------------- Μηνιαία
def monthly_insurance_days(weekly_hours: float, month_days: int | None = None) -> int:
    """Ημέρες ασφάλισης (ΕΦΚΑ) ΠΛΗΡΟΥΣ μήνα για ΜΙΣΘΩΤΟ.

    Πλήρης απασχόληση (40 ώρες/εβδομάδα): **25 ημέρες — παραδοχή**, όχι
    μέτρηση εργασίμων.
    Μερική απασχόληση: οι ημέρες **πραγματικής απασχόλησης** του μήνα κατά
    το πρόγραμμα (`month_days` — πενθήμερο 20–23, οι αργίες μετρούν), με
    ανώτατο τις 25 (εξαήμερο). ΠΗΓΗ: Εγκ. e-ΕΦΚΑ 34/2018 §2(1) — π.χ. 4ωρο
    πενθήμερο → 21-22-23, εξάωρο ΤΡΙΗΜΕΡΟ → 12-13 (πραγματικές ημέρες).
    ⚠️ ΚΑΜΙΑ «+1 ημέρα/εβδομάδα» για 3+ ημέρες: ισχύει ΜΟΝΟ κάτω από την
    1η ειδική κλάση (§2(3), ν.1892/90). Προϋπόθεση: ημερήσια αποδοχή ≥
    τεκμαρτό 1ης ασφ. κλάσης (κάτω από αυτό ο κανόνας είναι άλλος — δεν
    υποστηρίζεται, βλ. ARCH_REF §7).

    `month_days=None`: ΜΟΝΟ για παλιά εγκεκριμένα φύλλα χωρίς
    `month_planned` — ο παλιός τύπος ⌈ώρες/6,66⌉ x 4,33, ώστε να μένουν
    συνεπή με τις ημέρες ΕΦΚΑ που εγκρίθηκαν τότε."""
    if not weekly_hours or weekly_hours >= 40:
        return 25
    if not month_days:
        return min(round(math.ceil(weekly_hours * 6 / 40) * 4.33), 25)
    return min(month_days, 25)


@dataclass(frozen=True)
class PayrollResult:
    gross: float
    efka_employee: float
    efka_employer: float
    taxable: float
    fmy: float
    net: float
    # Ανάλυση των μικτών: βάση (πριν περικοπές/προσαυξήσεις), προσαυξήσεις
    # ωρών, περικοπή ασθενείας — ό,τι χρειάζεται η απόδειξη αποδοχών.
    base_gross: float = 0.0
    premiums: float = 0.0
    sick_deduction: float = 0.0
    # Επιδότηση εργατικής εισφοράς (ΑΠΔ κωδ. 102): ΔΕΝ παρακρατήθηκε — το
    # `efka_employee` είναι ήδη ΜΕΙΩΜΕΝΟ κατά αυτήν (= ό,τι κρατήθηκε).
    subsidy_employee: float = 0.0
    # Κωδ. ΑΠΔ της επιδότησης εργαζομένου: 102 ή 103 (μητέρα) — ΔΕΝ
    # σωρεύονται, ισχύει η μεγαλύτερη (`_employee_subsidy`).
    subsidy_code: str = ""
    # Επιδότηση εργοδοτικής εισφοράς νέων ≤25 (ΑΠΔ κωδ. 107): το
    # `efka_employer` είναι ήδη ΜΕΙΩΜΕΝΟ κατά αυτήν (= ό,τι καταβάλλεται).
    subsidy_employer: float = 0.0
    # Προσαυξήσεις ΧΩΡΙΣ εισφορές (Εγκ. e-ΕΦΚΑ 21/2025): μέσα στα μικτά και
    # στο φορολογητέο, ΕΚΤΟΣ της βάσης εισφορών και της ΑΠΔ.
    premium_exempt: float = 0.0
    # Επεξήγηση κάθε γραμμής των τύπων ({όνομα: "τύπος με τιμές = ποσό"})
    explain: dict = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        # Ταυτότητα: Αποδοχές − Εισφορές εργαζομένου − Φόροι = Καθαρό. Μαζί με
        # το «Συνολικό κόστος = Αποδοχές + Εισφορές εργοδότη» δίνει και το
        # «Κόστος = Εισφ. εργαζ. + Εισφ. εργοδ. + Φόροι + Καθαρό». Σκάει ΠΡΙΝ
        # γραφτεί event — λάθος καθαρό δεν πρέπει να φτάσει σε πληρωμή.
        if cents(self.gross) - cents(self.efka_employee) - cents(self.fmy) != cents(self.net):
            raise ValueError(
                f"Ασυμφωνία μισθοδοσίας: μικτά {self.gross} − εισφορές "
                f"{self.efka_employee} − ΦΜΥ {self.fmy} ≠ καθαρό {self.net}"
            )


def labor_subsidy_full(
    monthly_gross: float, floor: float, weekly_hours: float, on: date,
) -> float:
    """Επιδότηση εργατικής εισφοράς μισθωτού (αρ. 14 ν. 2837/2000) για
    ΠΛΗΡΗ μήνα — ΑΣΤΡΟΓΓΥΛΗ, την αναλογίζει ο καλών.

    Δικαίωμα: πλήρης απασχόληση και μισθός ΑΚΡΙΒΩΣ ίσος με το κατώτατο όριο
    (`floor` = κατώτατος + τριετίες/γάμος — ούτε λεπτό πάνω ή κάτω).
    Ποσό: ποσοστό × ΣΚΕΤΟΣ κατώτατος, χωρίς καμία προσαύξηση.
    Αναλογία: μισθοδοσία → ημέρες εργασίας ÷25 (`calc_monthly`)· Δώρα/
    Επίδομα → το κλάσμα μισθού της βάσης τους, ΧΩΡΙΣ τον συντελεστή 0,04166
    (`_gift_result`). Κατάργηση ή έλλειψη κανόνα = καμία επιδότηση."""
    if weekly_hours < 40 or not monthly_gross or r2(monthly_gross) != r2(floor):
        return 0.0
    try:
        pct = labor_subsidy_for(on).pct
    except ValueError:
        return 0.0
    return pct * minimum_wage_for(on).monthly


# ------------------------------------------------- Τύποι μισθοδοσίας
# Ο ΥΠΟΛΟΓΙΣΜΟΣ ζει στους ΤΥΠΟΥΣ (`config.formulas_for` — χρονολογημένη
# παράμετρος, προτεινόμενοι στο `rules/formulas.txt`). Εδώ μένει μόνο:
# ποιες ΕΙΣΟΔΟΙ δίνονται σε κάθε ενότητα, η συνάρτηση συστήματος ΦΜΥ (η
# κλίμακα είναι δική της παράμετρος) και η ταυτότητα του `PayrollResult`.

# υποχρεωτικό όνομα τύπων -> πεδίο του PayrollResult
FORMULA_OUTPUTS = {
    "ΜΙΚΤΑ": "gross",
    "ΕΙΣΦΟΡΕΣ_ΕΡΓΑΖΟΜΕΝΟΥ": "efka_employee",
    "ΕΙΣΦΟΡΕΣ_ΕΡΓΟΔΟΤΗ": "efka_employer",
    "ΦΟΡΟΛΟΓΗΤΕΟ": "taxable",
    "ΦΟΡΟΣ": "fmy",
    "ΚΑΘΑΡΑ": "net",
    "ΕΠΙΔΟΤΗΣΗ_ΕΡΓΑΖΟΜΕΝΟΥ": "subsidy_employee",
    "ΕΠΙΔΟΤΗΣΗ_ΕΡΓΟΔΟΤΗ": "subsidy_employer",
    "ΚΩΔΙΚΟΣ_ΕΠΙΔΟΤΗΣΗΣ": "subsidy_code",
}
# ανάλυση μικτών — μόνο στη μηνιαία μισθοδοσία
FORMULA_BREAKDOWN = {
    "ΒΑΣΗ_ΜΙΚΤΩΝ": "base_gross",
    "ΠΟΣΟ_ΠΡΟΣΑΥΞΗΣΕΩΝ": "premiums",
    "ΠΟΣΟ_ΑΣΘΕΝΕΙΑΣ": "sick_deduction",
    "ΑΠΑΛΛΑΓΗ_ΠΡΟΣΑΥΞΗΣΕΩΝ": "premium_exempt",
}
MONTHLY_SECTIONS = ("μισθωτός", "ημερομίσθιος")
FORMULA_SECTIONS = MONTHLY_SECTIONS + (
    "δώρο_χριστουγέννων", "δώρο_πάσχα", "επίδομα_αδείας",
    "δώρο_χριστουγέννων_ημερομίσθιος", "δώρο_πάσχα_ημερομίσθιος",
    "επίδομα_αδείας_ημερομίσθιος",
)

# Κείμενο τύπων που υπερισχύει του `formulas_for` — ΜΟΝΟ για τον δοκιμαστικό
# υπολογισμό του `check_formulas` (πριν αποθηκευτεί ένα νέο κείμενο).
_SOURCE_OVERRIDE: ContextVar[str | None] = ContextVar("formulas_source", default=None)


@lru_cache(maxsize=16)
def _program(source: str) -> formula.Program:
    return formula.parse(source)


def formula_values(
    section: str, inputs: dict, on: date, names: list, functions=None,
) -> tuple[dict, dict]:
    """(τιμές `names` σε Decimal, επεξηγήσεις) της ενότητας `section` των
    τύπων που ισχύουν την `on`."""
    override = _SOURCE_OVERRIDE.get()
    program = _program(override or formulas_for(on).source)
    if section not in program.sections and not override:
        # Αποθηκευμένο κείμενο από πριν προστεθεί η ενότητα στον κώδικα (οι
        # τύποι είναι χρονολογημένο ιστορικό) -> η ενότητα των προτεινόμενων
        # (`rules/formulas.txt`). Ο έλεγχος πριν την αποθήκευση μένει αυστηρός.
        program = _program(FORMULAS_HISTORY[0].source)
    return program.section(section).run(inputs, functions, names)


def formula_value(section: str, name: str, inputs: dict, on: date) -> float:
    """ΕΝΑ αποτέλεσμα των τύπων ως float — για ωρομίσθιο, αμοιβή ημέρας κ.λπ."""
    return float(formula_values(section, inputs, on, [name])[0][name])


def run_formulas(
    section: str, inputs: dict, on: date, children: int,
    birth_date: date | None = None,
) -> PayrollResult:
    """Τρέχει την ενότητα `section` των τύπων που ισχύουν την `on`.
    Η επεξήγηση κάθε γραμμής ταξιδεύει στο `PayrollResult.explain`."""

    def fmy(taxable, periods):
        return periodic_fmy(float(taxable), children, on, birth_date, float(periods))

    outputs = dict(FORMULA_OUTPUTS)
    if section in MONTHLY_SECTIONS:
        outputs.update(FORMULA_BREAKDOWN)
    values, notes = formula_values(section, inputs, on, list(outputs), {"ΦΜΥ": fmy})
    out = {outputs[k]: eur(cents(v)) for k, v in values.items()}
    code = int(out.pop("subsidy_code"))
    return PayrollResult(**out, subsidy_code=str(code) if code else "", explain=notes)


def check_formulas(source: str) -> PayrollResult:
    """Δοκιμαστικός υπολογισμός ΚΑΘΕ ενότητας με εισόδους-δείγμα, με τις
    ΙΔΙΕΣ συναρτήσεις που τρέχει η μισθοδοσία (ίδιες είσοδοι) — πριν
    αποθηκευτεί ένα κείμενο τύπων. Λάθος -> `ValueError` με γραμμή/στήλη.
    Επιστρέφει τη δοκιμαστική μισθοδοσία μισθωτού (για προεπισκόπηση)."""
    token = _SOURCE_OVERRIDE.set(source)
    try:
        _program(source)  # συντακτικό λάθος πριν από όλα
        on, hire = date(2026, 6, 30), date(2026, 3, 15)
        rates = _SampleRates()
        from misevent.domain import work_hours  # κύκλος: το work_hours μας εισάγει

        work_hours.hourly_rate("monthly", 1000.0, 0.0, 30.0, on)
        work_hours.hourly_rate("daily", 0.0, 50.0, 40.0, on)
        work_hours.pay_supplement(6.0, {"overtime_n": 2.0, "normal_h": 1.0},
                                  work_hours.work_hour_rules_for(on), on)
        daily_day_pay(50.0, 40.0, 5, on)
        sick_deduction(40.0, 2, 30.0, on)
        sample = calc_monthly(1000.0, 1, on, unpaid_days=1, sick=10.0, premiums=50.0,
                              rates=rates, exempt=5.0, subsidy=10.0)
        calc_monthly_daily(50.0, 20, 1, on, sick=5.0, premiums=20.0, rates=rates,
                           exempt=2.0, sick_days_value=40.0)
        for fn, wage, extra in (
            (calc_christmas_gift, 1000.0, {"subsidy_full": 60.0}),
            (calc_easter_gift, 1000.0, {"subsidy_full": 60.0}),
            (calc_leave_allowance, 1000.0, {"subsidy_full": 60.0}),
            (calc_christmas_gift_daily, 50.0, {}),
            (calc_easter_gift_daily, 50.0, {}),
            (calc_leave_allowance_daily, 50.0, {}),
        ):
            fn(wage, 1, 2026, hire, rates=rates, **extra)
    finally:
        _SOURCE_OVERRIDE.reset(token)
    return sample


@dataclass(frozen=True)
class _SampleRates:
    employee: float = 0.1337
    employer: float = 0.2179
    monthly_cap: float = 7572.62


def _rate_inputs(rates, mother_pct: float = 0.0, youth_pct: float = 0.0) -> dict:
    return {
        "ΣΥΝΤ_ΕΡΓΑΖΟΜΕΝΟΥ": rates.employee,
        "ΣΥΝΤ_ΕΡΓΟΔΟΤΗ": rates.employer,
        "ΠΟΣΟΣΤΟ_ΜΗΤΕΡΑΣ": mother_pct,
        "ΠΟΣΟΣΤΟ_ΝΕΩΝ": youth_pct,
    }


def _monthly_inputs(
    sick, premiums, exempt, rates, subsidy=0.0, mother_pct=0.0, youth_pct=0.0,
) -> dict:
    """Είσοδοι κοινές σε μισθωτό/ημερομίσθιο: μικτά = βάση − ασθένεια +
    προσαυξήσεις· ασφαλιστέο χωρίς τις απαλλασσόμενες, με πλαφόν."""
    return {
        "ΑΣΘΕΝΕΙΑ": sick,
        "ΠΡΟΣΑΥΞΗΣΕΙΣ": premiums,
        "ΑΠΑΛΛΑΣΣΟΜΕΝΕΣ": exempt,
        "ΠΛΑΦΟΝ": rates.monthly_cap,
        "ΕΠΙΔΟΤΗΣΗ": subsidy,
        **_rate_inputs(rates, mother_pct, youth_pct),
    }


def sick_deduction(
    daily_rate: float, half_days: int, efka_benefit: float, on: date
) -> float:
    """Περικοπή μικτών λόγω άδειας ασθενείας.

    Το **τριήμερο** του εργοδότη πληρώνεται ΜΙΣΟ ημερομίσθιο, άρα κόβεται το
    μισό ανά ημέρα. Οι ημέρες που πληρώνονται κανονικά κόβονται κατά το
    **επίδομα που κατέβαλε ο ΕΦΚΑ** στον εργαζόμενο (δεν το πληρώνει δεύτερη
    φορά ο εργοδότης).

    Οι ημέρες πάνω από το ετήσιο όριο ΔΕΝ περνούν από εδώ: είναι άνευ αποδοχών
    και αφαιρούνται ως `unpaid_days`, ώστε να κόψουν και ημέρες ασφάλισης."""
    return formula_value("περικοπή_ασθενείας", "ΠΕΡΙΚΟΠΗ", {
        "ΗΜΕΡΟΜΙΣΘΙΟ": daily_rate,
        "ΗΜΕΡΕΣ_ΤΡΙΗΜΕΡΟΥ": half_days,
        "ΕΠΙΔΟΜΑ_ΕΦΚΑ": efka_benefit,
    }, on)


def calc_monthly(
    monthly_gross: float,
    children: int,
    period_end: date,
    unpaid_days: int = 0,
    sick: float = 0.0,
    premiums: float = 0.0,
    rates=None,
    base_days: int = 25,
    birth_date: date | None = None,
    subsidy: float = 0.0,
    exempt: float = 0.0,
    mother_pct: float = 0.0,
    youth_pct: float = 0.0,
) -> PayrollResult:
    """Μηνιαίος υπολογισμός. Βάση `base_days` ημερομισθίων/μήνα για περικοπές
    (25 για πλήρη απασχόληση, οι ημέρες προγράμματος του μήνα για μερική —
    `monthly_insurance_days` — ώστε ο μισθός να αντιστοιχεί σε ΠΛΗΡΕΙΣ
    ημέρες ΕΦΚΑ).

    Μικτά = βάση (μισθός − άνευ αποδοχών) − ασθένεια + προσαυξήσεις ωρών.
    `rates`: συντελεστές κρατήσεων της απασχόλησης (από τα ΚΠΚ των καλύψεών
    της — services.contribution_rates)· None = καθολικοί συντελεστές."""
    rates = rates or efka_rates_for(period_end)
    inputs = {
        "ΜΙΣΘΟΣ": monthly_gross,
        "ΗΜΕΡΕΣ_ΑΝΕΥ_ΑΠΟΔΟΧΩΝ": unpaid_days,
        "ΗΜΕΡΕΣ_ΒΑΣΗΣ": base_days,
        **_monthly_inputs(sick, premiums, exempt, rates, subsidy, mother_pct, youth_pct),
    }
    return run_formulas("μισθωτός", inputs, period_end, children, birth_date)


def daily_day_pay(
    daily_wage: float, weekly_hours: float, days_per_week: int, on: date
) -> float:
    """ΑΜΟΙΒΗ ΗΜΕΡΑΣ ημερομισθίου = ωρομίσθιο × ώρες ημέρας.

    Το συμβατικό ημερομίσθιο είναι του ΕΞΑΗΜΕΡΟΥ (6 × 6:40 = 40ω), άρα
    ωρομίσθιο = ημερομίσθιο × 6/40 (`work_hours.hourly_rate`) και ώρες ημέρας
    = συμβατικές εβδομαδιαίες / ημέρες προγράμματος. Έτσι: εξαήμερο ×1,
    πενθήμερο 8ωρο ×1,2 (6/5), 4ωρο ×0,6, 3 οκτάωρα/εβδ. ×1,2."""
    return formula_value("αμοιβή_ημέρας", "ΑΜΟΙΒΗ", {
        "ΗΜΕΡΟΜΙΣΘΙΟ": daily_wage,
        "ΩΡΕΣ_ΕΒΔΟΜΑΔΑΣ": weekly_hours or 40.0,
        "ΗΜΕΡΕΣ_ΕΒΔΟΜΑΔΑΣ": days_per_week or 5,
    }, on)


# Ανώτατες ημέρες ασφάλισης ημερομισθίου/μήνα: 31 ημέρες − 4 Κυριακές.
DAILY_MAX_INSURANCE_DAYS = 27


def daily_insurance_days(
    worked: set, year: int, month: int, weekly_hours: float, days_per_week: int
) -> int:
    """Ημέρες ασφάλισης ΗΜΕΡΟΜΙΣΘΙΟΥ του μήνα.

    Πλήρης απασχόληση σε ΠΕΝΘΗΜΕΡΟ: οι ημέρες εργασίας **+1 ανά εβδομάδα**
    στην οποία δούλεψε ≥3 ημέρες — πλήρης εβδομάδα = 6 (5 + 1 προσαύξηση).
    Πηγή: Κανονισμός Ασφάλισης ΙΚΑ άρθρο 18 παρ. 2, Εγκ. ΙΚΑ 44/1975 και
    114/1981. Άρα ο μήνας δίνει 24–27 (Φεβ. 20+4 = 24, 5 Σάββατα → 27).
    Εξαήμερο ή μερική: οι πραγματικές ημέρες (Εγκ. e-ΕΦΚΑ 34/2018 §2(1)).

    `worked`: οι ΗΜΕΡΟΜΗΝΙΕΣ εργασίας — του μήνα, ΚΑΙ όσες της εβδομάδας του
    1ου Σαββάτου πέφτουν στον προηγούμενο μήνα (κρίνουν το «≥3»). Η εβδομάδα
    (Δευ–Παρ) ανήκει στον μήνα του Σαββάτου της.
    ⚠️ ΔΕΝ οδηγούν την αμοιβή: αυτή είναι αμοιβή ημέρας × ημέρες ΕΡΓΑΣΙΑΣ
    (`daily_day_pay`) — αλλιώς η προσαύξηση θα μετρούσε δύο φορές."""
    days = sum(1 for d in worked if (d.year, d.month) == (year, month))
    if (weekly_hours and weekly_hours < 40) or (days_per_week or 5) >= 6:
        return days
    first = date(year, month, 1)
    sat = first + timedelta((5 - first.weekday()) % 7)
    while sat.month == month:
        if sum(1 for k in range(1, 6) if sat - timedelta(k) in worked) >= 3:
            days += 1
        sat += timedelta(7)
    return min(days, DAILY_MAX_INSURANCE_DAYS)


def daily_gift_ratio(weekly_hours: float) -> float:
    """Δώρα/Επίδομα αδείας ημερομισθίου μερικής: ΑΝΑΛΟΓΙΑ ΑΠΟΔΟΧΩΝ προς την
    πλήρη απασχόληση (40ω) — τα 15/25/13 ημερομίσθια × αυτόν τον λόγο."""
    return min(weekly_hours or 40.0, 40.0) / 40.0


def calc_monthly_daily(
    daily_wage: float,
    days_worked: int,
    children: int,
    period_end: date,
    sick: float = 0.0,
    premiums: float = 0.0,
    rates=None,
    birth_date: date | None = None,
    exempt: float = 0.0,
    sick_days_value: float = 0.0,
) -> PayrollResult:
    """Μηνιαίος υπολογισμός ημερομισθίου: μικτά = αμοιβή ημέρας × ημέρες
    + αξία ημερών ασθενείας − ασθένεια + προσαυξήσεις ωρών. ⚠️ Το
    `daily_wage` εδώ είναι η ΑΜΟΙΒΗ ΗΜΕΡΑΣ (`daily_day_pay`), όχι το
    συμβατικό ημερομίσθιο.

    `days_worked`: ημέρες εργασίας + ημέρες άδειας ΜΕ αποδοχές εργοδότη.
    `sick_days_value`: οι ημέρες ασθενείας (μισές + κανονικές) × ημερομίσθιο
    ΕΞΑΗΜΕΡΟΥ — από αυτή την αξία αφαιρείται μετά η περικοπή `sick`, ΑΚΡΙΒΩΣ
    όπως στον μισθωτό (ο μισθός περιέχει τις ημέρες, η περικοπή τις κόβει).
    Χωρίς αυτήν η ασθένεια μετρούσε ΔΥΟ φορές: ημέρες απλήρωτες ΚΑΙ περικοπή.
    `rates`/`exempt`: βλ. calc_monthly."""
    rates = rates or efka_rates_for(period_end)
    inputs = {
        "ΑΜΟΙΒΗ_ΗΜΕΡΑΣ": daily_wage,
        "ΗΜΕΡΕΣ_ΑΜΟΙΒΗΣ": days_worked,
        "ΑΞΙΑ_ΗΜΕΡΩΝ_ΑΣΘΕΝΕΙΑΣ": sick_days_value,
        **_monthly_inputs(sick, premiums, exempt, rates),
    }
    return run_formulas("ημερομίσθιος", inputs, period_end, children, birth_date)


# ------------------------------------------------------------------ Δώρα
# Αναγωγή σε ετήσιο για την παρακράτηση ΦΜΥ αμοιβής ~ΜΙΣΟΥ μισθού
# (Δώρο Πάσχα, Επίδομα Αδείας): 2 x 14 μισθοί.
HALF_SALARY_PERIODS = 2 * ANNUAL_SALARIES

# ---------------------------------------------- Δώρο Πάσχα: ημερομηνίες
# Το Δώρο Πάσχα ΚΑΤΑΒΑΛΛΕΤΑΙ τη **Μεγάλη Τετάρτη** και υπολογίζεται με βάση
# τον μισθό που ΙΣΧΥΕΙ **15 ημέρες ΠΡΙΝ** την καταβολή — όχι τον μισθό της
# στιγμής του υπολογισμού. Οι δύο ημερομηνίες είναι ΔΙΑΚΡΙΤΕΣ και δεν πρέπει
# να μπερδεύονται:
#   `easter_gift_payment_date`  → καταβολή (συντελεστές ΕΦΚΑ/ΦΜΥ της ημέρας)
#   `easter_gift_wage_date`     → ποιος ΜΙΣΘΟΣ μπαίνει στη βάση
EASTER_GIFT_WAGE_LEAD_DAYS = 15


def easter_gift_payment_date(year: int) -> date:
    """Ημέρα καταβολής του Δώρου Πάσχα: Μεγάλη Τετάρτη."""
    return holy_wednesday(year)


def easter_gift_wage_date(year: int) -> date:
    """Ημερομηνία αναφοράς του ΜΙΣΘΟΥ για το Δώρο Πάσχα: 15 ημέρες πριν
    την καταβολή (Μ. Τετάρτη − 15)."""
    return holy_wednesday(year) - timedelta(days=EASTER_GIFT_WAGE_LEAD_DAYS)


def gift_payment_date(gift_type: str, year: int) -> date:
    """Η ημέρα καταβολής του Δώρου — ΜΙΑ πηγή αλήθειας για συντελεστές/ΦΜΥ."""
    return (easter_gift_payment_date(year) if gift_type == "easter"
            else date(year, 12, 21))


def gift_wage_date(gift_type: str, year: int) -> date:
    """Η ημερομηνία του ΜΙΣΘΟΥ πάνω στον οποίο υπολογίζεται το Δώρο."""
    return (easter_gift_wage_date(year) if gift_type == "easter"
            else gift_payment_date(gift_type, year))


def _employment_overlap_days(
    hire: date, term: date | None, start: date, end: date
) -> int:
    a = max(hire, start)
    b = min(term or end, end)
    return max(0, (b - a).days + 1)


def calc_christmas_gift(
    monthly_gross: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
    subsidy_full: float = 0.0,
    mother_pct: float = 0.0, youth_pct: float = 0.0,
) -> PayrollResult:
    """Δώρο Χριστουγέννων: 1 μισθός για απασχόληση 1/5–31/12,
    αλλιώς 2/25 μισθού ανά 19 ημερολογιακές ημέρες. Προσαύξηση 0,04166."""
    start, end = date(year, 5, 1), date(year, 12, 31)
    return _gift("δώρο_χριστουγέννων", {
        "ΜΙΣΘΟΣ": monthly_gross,
        "ΗΜΕΡΕΣ_ΑΠΑΣΧΟΛΗΣΗΣ": _employment_overlap_days(hire, term, start, end),
        "ΗΜΕΡΕΣ_ΠΕΡΙΟΔΟΥ": (end - start).days + 1,
    }, date(year, 12, 21), rates, children, birth_date, subsidy_full, mother_pct, youth_pct)


def calc_easter_gift(
    monthly_gross: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
    subsidy_full: float = 0.0,
    mother_pct: float = 0.0, youth_pct: float = 0.0,
) -> PayrollResult:
    """Δώρο Πάσχα: μισός μισθός για απασχόληση 1/1–30/4,
    αλλιώς 1/15 του μισού μισθού ανά 8 ημερολογιακές ημέρες.

    ⚠️ Ο `monthly_gross` πρέπει να είναι ο μισθός που ΙΣΧΥΕ την
    `easter_gift_wage_date(year)` (15 ημέρες πριν τη Μ. Τετάρτη)."""
    start, end = date(year, 1, 1), date(year, 4, 30)
    return _gift("δώρο_πάσχα", {
        "ΜΙΣΘΟΣ": monthly_gross,
        "ΗΜΕΡΕΣ_ΑΠΑΣΧΟΛΗΣΗΣ": _employment_overlap_days(hire, term, start, end),
        "ΗΜΕΡΕΣ_ΠΕΡΙΟΔΟΥ": (end - start).days + 1,
    }, easter_gift_payment_date(year), rates, children, birth_date, subsidy_full,
        mother_pct, youth_pct)


def _allowance_months(year: int, hire: date, term: date | None) -> int:
    """Μήνες υπηρεσίας στο έτος για το Επίδομα Αδείας — pro-rata από τον μήνα
    πρόσληψης (αν η πρόσληψη έγινε ΜΕΣΑ στο έτος) **έως τον Δεκέμβριο**, ή
    έως τον μήνα αποχώρησης όταν αυτή είναι γνωστή.

    ⚠️ ΟΧΙ μέχρι τη λήψη της άδειας. Ο μήνας της πρώτης άδειας ορίζει ΜΟΝΟ
    την περίοδο (μήνα) της υποχρέωσης — όχι το ποσό. Μετρώντας μέχρι εκεί,
    όποιος έπαιρνε άδεια πριν συμπληρώσει ~7 μήνες έπαιρνε λιγότερο από τον
    μισό μισθό και ΔΕΝ υπήρχε καμία διαδρομή να λάβει το υπόλοιπο: το
    επίδομα είναι ένα και μόνο ανά (εργαζόμενο, έτος)."""
    start = hire.month if hire.year == year else 1
    end = term.month if (term is not None and term.year == year) else 12
    return max(0, end - start + 1)


def is_third_service_year(year: int, hire: date) -> bool:
    """True αν το `year` είναι το 3ο ημερολογιακό έτος υπηρεσίας ή μετά
    (έτος πρόσληψης = 1ο). Από το 3ο έτος ο εργαζόμενος δικαιούται ολόκληρη
    την κανονική άδεια / το Επίδομα Αδείας, χωρίς αναλογικό επιμερισμό."""
    return (year - hire.year) >= 2


def calc_leave_allowance(
    monthly_gross: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
    full_year: bool = False, subsidy_full: float = 0.0,
    mother_pct: float = 0.0, youth_pct: float = 0.0,
) -> PayrollResult:
    """Επίδομα Αδείας: αποδοχές αδείας έως μισό μισθό.
    1ο/2ο έτος: 2 ημερομίσθια ανά μήνα υπηρεσίας στο έτος — έως Δεκέμβριο ή
    έως την αποχώρηση (`_allowance_months`), cap μισός μισθός.
    3ο έτος+ (`full_year`): ολόκληρο το επίδομα (μισός μισθός), χωρίς
    αναλογικό επιμερισμό."""
    return _gift("επίδομα_αδείας", {
        "ΜΙΣΘΟΣ": monthly_gross,
        "ΜΗΝΕΣ_ΥΠΗΡΕΣΙΑΣ": 12 if full_year else _allowance_months(year, hire, term),
    }, date(year, 7, 31), rates, children, birth_date, subsidy_full, mother_pct, youth_pct)


def calc_christmas_gift_daily(
    daily_wage: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
) -> PayrollResult:
    """Δώρο Χριστουγέννων ημερομισθίων: 25 ημερομίσθια για πλήρη περίοδο
    1/5-31/12, αλλιώς 1 ημερομίσθιο ανά 8 ημερολογιακές ημέρες."""
    start, end = date(year, 5, 1), date(year, 12, 31)
    return _gift("δώρο_χριστουγέννων_ημερομίσθιος", {
        "ΗΜΕΡΟΜΙΣΘΙΟ": daily_wage,
        "ΗΜΕΡΕΣ_ΑΠΑΣΧΟΛΗΣΗΣ": _employment_overlap_days(hire, term, start, end),
        "ΗΜΕΡΕΣ_ΠΕΡΙΟΔΟΥ": (end - start).days + 1,
    }, date(year, 12, 21), rates, children, birth_date)


def calc_easter_gift_daily(
    daily_wage: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
) -> PayrollResult:
    """Δώρο Πάσχα ημερομισθίων: 15 ημερομίσθια για πλήρη περίοδο 1/1-30/4,
    αλλιώς 1 ημερομίσθιο ανά 8 ημερολογιακές ημέρες.

    ⚠️ Το `daily_wage` πρέπει να είναι το ημερομίσθιο που ΙΣΧΥΕ την
    `easter_gift_wage_date(year)` (15 ημέρες πριν τη Μ. Τετάρτη)."""
    start, end = date(year, 1, 1), date(year, 4, 30)
    return _gift("δώρο_πάσχα_ημερομίσθιος", {
        "ΗΜΕΡΟΜΙΣΘΙΟ": daily_wage,
        "ΗΜΕΡΕΣ_ΑΠΑΣΧΟΛΗΣΗΣ": _employment_overlap_days(hire, term, start, end),
        "ΗΜΕΡΕΣ_ΠΕΡΙΟΔΟΥ": (end - start).days + 1,
    }, easter_gift_payment_date(year), rates, children, birth_date)


def calc_leave_allowance_daily(
    daily_wage: float, children: int, year: int, hire: date,
    term: date | None = None, rates=None, birth_date: date | None = None,
    full_year: bool = False,
) -> PayrollResult:
    """Επίδομα Αδείας ημερομισθίων: 1ο/2ο έτος 2 ημερομίσθια/μήνα υπηρεσίας
    στο έτος — έως Δεκέμβριο ή έως την αποχώρηση, με ανώτατο τα 13
    ημερομίσθια· 3ο έτος+ (`full_year`) ολόκληρα τα 13, χωρίς επιμερισμό."""
    return _gift("επίδομα_αδείας_ημερομίσθιος", {
        "ΗΜΕΡΟΜΙΣΘΙΟ": daily_wage,
        "ΜΗΝΕΣ_ΥΠΗΡΕΣΙΑΣ": 12 if full_year else _allowance_months(year, hire, term),
    }, date(year, 7, 31), rates, children, birth_date)


def _gift(
    section: str, inputs: dict, on: date, rates, children: int,
    birth_date: date | None, subsidy_full: float = 0.0,
    mother_pct: float = 0.0, youth_pct: float = 0.0,
) -> PayrollResult:
    """Δώρα/Επίδομα: χωρίς πλαφόν, ΦΜΥ με αναγωγή ×14 (ολόκληρος μισθός) ή
    ×28 (μισός) — όλα στους τύπους της ενότητας."""
    rates = rates or efka_rates_for(on)
    inputs = {
        **inputs,
        "ΣΥΝΤ_ΔΩΡΟΥ": GIFT_LEAVE_COEFFICIENT,
        "ΠΛΗΡΗΣ_ΕΠΙΔΟΤΗΣΗ": subsidy_full,
        **_rate_inputs(rates, mother_pct, youth_pct),
    }
    return run_formulas(section, inputs, on, children, birth_date)
