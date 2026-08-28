"""Statutory due dates for outward-supply returns.

This module is the **only** place in ITC Guard permitted to compute a statutory
date. Nothing else may hardcode the 11th, the 13th, or any quarter arithmetic.

Statutory rules encoded here
----------------------------
* Monthly GSTR-1   - due the 11th of the month following the return period.
* Quarterly GSTR-1 - due the 13th of the month following the **quarter end**
  (QRMP)             for QRMP filers. Quarters are Apr-Jun, Jul-Sep, Oct-Dec,
                     Jan-Mar, so Jul-Sep 2026 is due 13 Oct 2026. This is not
                     the 11th; that is the monthly form's date.
* IFF              - due the 13th of the following month, available only for
                     months 1 and 2 of a quarter, and **optional**.

CBIC extends these dates often, sometimes for particular states only. Extensions
belong in the override table, not in the rules above; see
``DueDateCalendar.add_override``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .forms import Cadence, Form
from .periods import ReturnPeriod

#: Statutory day-of-month for each form, absent an override.
STATUTORY_DUE_DAY: dict[Form, int] = {
    Form.GSTR1_MONTHLY: 11,
    Form.GSTR1_QUARTERLY: 13,
    Form.IFF: 13,
}

#: GSTR-2B for a period is generated on the 14th of the following month, from
#: the outward-supply filings received by then. This is a statutory date like
#: any other, so it lives here and nowhere else.
GSTR2B_GENERATION_DAY = 14


def generation_date(period: ReturnPeriod | str) -> date:
    """The day the GSTR-2B for ``period`` is generated."""
    period = ReturnPeriod.parse(period) if isinstance(period, str) else period
    following = period.next_month()
    return date(following.year, following.month, GSTR2B_GENERATION_DAY)


def first_2b_period(filing_date: date, not_before: ReturnPeriod) -> ReturnPeriod:
    """The earliest GSTR-2B that can carry a return filed on ``filing_date``.

    A generation run picks up what arrived before it, so a filing on the 14th
    itself misses that day's run and waits for the next. An invoice can never
    surface before its own return period, whatever the filing date, which is
    what ``not_before`` enforces.
    """
    if filing_date.day >= GSTR2B_GENERATION_DAY:
        # This month's run has already happened, so the next one carries it -
        # and that run is the one for this month's period.
        candidate = ReturnPeriod(year=filing_date.year, month=filing_date.month)
    else:
        previous = date(filing_date.year, filing_date.month, 1) - timedelta(days=1)
        candidate = ReturnPeriod(year=previous.year, month=previous.month)
    return max(candidate, not_before)


class CadenceRequired(ValueError):
    """Raised when a due date is requested without a known cadence.

    Guessing here would produce a confidently wrong punctuality verdict, so the
    calendar refuses instead. Callers must handle UNKNOWN cadence explicitly.
    """


class FormPeriodMismatch(ValueError):
    """Raised when a form cannot apply to the given period.

    For example a quarterly GSTR-1 for a non-quarter-end period, or an IFF for
    the third month of a quarter.
    """


@dataclass(frozen=True)
class DueDateOverride:
    """A CBIC extension of a statutory due date.

    ``state_code`` is the two-digit GST state code, i.e. the first two
    characters of a GSTIN. ``None`` means the extension applies all-India.
    """

    return_period: str
    form: Form
    due_date: date
    state_code: str | None = None
    notification: str = ""
    note: str = ""

    @property
    def key(self) -> tuple[str, Form, str | None]:
        return (self.return_period, self.form, self.state_code)


@dataclass(frozen=True)
class DueDateResolution:
    """A due date together with the rule that produced it."""

    due_date: date
    form: Form
    return_period: ReturnPeriod
    cadence: Cadence
    rule: str  # "statutory" or "override"
    explanation: str
    source: str = ""
    is_optional: bool = False


def _format(day: date) -> str:
    return day.strftime("%d %b %Y")


class DueDateCalendar:
    """Resolves statutory due dates, consulting the override table first."""

    def __init__(self, overrides: list[DueDateOverride] | None = None) -> None:
        # Seeded empty by design; extensions are added explicitly.
        self._overrides: dict[tuple[str, Form, str | None], DueDateOverride] = {}
        for override in overrides or []:
            self.add_override(override)

    # -- override table --------------------------------------------------

    def add_override(self, override: DueDateOverride) -> None:
        """Register a CBIC extension.

        Adding one is a single call, for example an all-India extension of the
        Jul-Sep 2026 quarterly return to 20 Oct 2026::

            calendar.add_override(DueDateOverride(
                "092026", Form.GSTR1_QUARTERLY, date(2026, 10, 20),
                notification="CBIC 12/2026-CT"))
        """
        self._overrides[override.key] = override

    @property
    def overrides(self) -> list[DueDateOverride]:
        return list(self._overrides.values())

    def _lookup_override(
        self, period: ReturnPeriod, form: Form, state_code: str | None
    ) -> DueDateOverride | None:
        # A state-specific extension wins over the all-India one.
        if state_code:
            hit = self._overrides.get((str(period), form, state_code))
            if hit is not None:
                return hit
        return self._overrides.get((str(period), form, None))

    # -- form selection --------------------------------------------------

    @staticmethod
    def form_for(period: ReturnPeriod, cadence: Cadence) -> Form:
        """Which form a filing for ``period`` belongs to, given the cadence."""
        if cadence is Cadence.UNKNOWN:
            raise CadenceRequired(
                f"cannot select a form for {period.label} without a known "
                "cadence; punctuality must be excluded instead"
            )
        if cadence is Cadence.MONTHLY:
            return Form.GSTR1_MONTHLY
        # QRMP: the quarter-end month carries the quarterly return, the other
        # two months carry an optional IFF.
        return Form.GSTR1_QUARTERLY if period.is_quarter_end else Form.IFF

    # -- resolution ------------------------------------------------------

    def resolve(
        self,
        return_period: ReturnPeriod | str,
        cadence: Cadence,
        form: Form | None = None,
        state_code: str | None = None,
    ) -> DueDateResolution:
        """Resolve the due date for a period, with the rule that produced it."""
        period = (
            return_period
            if isinstance(return_period, ReturnPeriod)
            else ReturnPeriod.parse(return_period)
        )
        if form is None:
            form = self.form_for(period, cadence)
        self._validate(period, form)

        override = self._lookup_override(period, form, state_code)
        if override is not None:
            scope = (
                f"state {override.state_code}"
                if override.state_code
                else "all-India"
            )
            source = override.notification or "unattributed override"
            explanation = (
                f"{form.label} for {self._period_phrase(period, form)} was due "
                f"{_format(override.due_date)} under an extension "
                f"({scope}, {source})"
            )
            if override.note:
                explanation = f"{explanation}; {override.note}"
            return DueDateResolution(
                due_date=override.due_date,
                form=form,
                return_period=period,
                cadence=cadence,
                rule="override",
                explanation=explanation,
                source=source,
                is_optional=form.is_optional,
            )

        due = self._statutory(period, form)
        explanation = (
            f"{form.label} for {self._period_phrase(period, form)} was due "
            f"{_format(due)} (statutory: {self._rule_phrase(form)})"
        )
        return DueDateResolution(
            due_date=due,
            form=form,
            return_period=period,
            cadence=cadence,
            rule="statutory",
            explanation=explanation,
            source="statutory rule",
            is_optional=form.is_optional,
        )

    def due_date(
        self,
        return_period: ReturnPeriod | str,
        cadence: Cadence,
        form: Form | None = None,
        state_code: str | None = None,
    ) -> date:
        """The due date alone. See ``resolve`` for the reasoning behind it."""
        return self.resolve(return_period, cadence, form, state_code).due_date

    def latest_possible_first_2b(
        self,
        return_period: ReturnPeriod | str,
        cadence: Cadence,
        state_code: str | None = None,
    ) -> ReturnPeriod:
        """The last 2B a punctual filer's invoice for this period could reach.

        Concluding that a supplier has *not* filed means every deadline they
        could be working to has passed and the invoice still has not appeared.
        So this returns the latest such 2B across every cadence not ruled out.

        A monthly filer's April invoice is due on 11 May and reaches the April
        2B, generated 14 May. A QRMP filer's April invoice is due on 13 July,
        with the quarter, and does not reach a 2B until the June one. If the
        cadence is unknown, the quarterly answer is the only safe one: a 2B
        that has not been generated yet is silence, not evidence.
        """
        period = (
            ReturnPeriod.parse(return_period)
            if isinstance(return_period, str)
            else return_period
        )
        if cadence is Cadence.UNKNOWN:
            # Not a guess at the cadence - a refusal to read absence as proof
            # before the latest deadline the supplier might have has passed.
            cadence = Cadence.QUARTERLY
        if cadence is Cadence.QUARTERLY:
            # IFF would put an April invoice in the April 2B by 13 May, but IFF
            # is optional. The deadline a QRMP filer cannot miss is the
            # quarterly return, so that is the one absence must outlast.
            due = self.due_date(
                period.quarter_end,
                cadence,
                form=Form.GSTR1_QUARTERLY,
                state_code=state_code,
            )
        else:
            due = self.due_date(period, cadence, state_code=state_code)
        return first_2b_period(due, period)

    # -- internals -------------------------------------------------------

    @staticmethod
    def _validate(period: ReturnPeriod, form: Form) -> None:
        if form is Form.GSTR1_QUARTERLY and not period.is_quarter_end:
            raise FormPeriodMismatch(
                f"quarterly GSTR-1 applies to quarter-end periods only; "
                f"{period.label} is month {period.position_in_quarter} of "
                f"{period.quarter_label}"
            )
        if form is Form.IFF and period.is_quarter_end:
            raise FormPeriodMismatch(
                f"IFF covers months 1 and 2 of a quarter only; {period.label} "
                f"is the quarter-end month of {period.quarter_label}"
            )

    @staticmethod
    def _statutory(period: ReturnPeriod, form: Form) -> date:
        day = STATUTORY_DUE_DAY[form]
        if form is Form.GSTR1_QUARTERLY:
            # 13th of the month following the QUARTER END, not the period month.
            anchor = period.quarter_end.next_month()
        else:
            anchor = period.next_month()
        return date(anchor.year, anchor.month, day)

    @staticmethod
    def _period_phrase(period: ReturnPeriod, form: Form) -> str:
        if form is Form.GSTR1_QUARTERLY:
            return period.quarter_label
        return period.label

    @staticmethod
    def _rule_phrase(form: Form) -> str:
        if form is Form.GSTR1_QUARTERLY:
            return "13th of the month following the quarter end"
        if form is Form.IFF:
            return "13th of the following month, optional"
        return "11th of the month following the return period"
