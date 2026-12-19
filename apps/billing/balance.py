from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from apps.billing.models import Payment
from apps.dental.models import Procedure

ZERO = Value(Decimal("0.00"), output_field=DecimalField(max_digits=14, decimal_places=2))
MONEY = DecimalField(max_digits=14, decimal_places=2)

# The same formula as PricedLine.total.
PROCEDURE_TOTAL = ExpressionWrapper(F("unit_price") * F("quantity"), output_field=MONEY)


def _sum_subquery(queryset, expression):
    return Coalesce(
        Subquery(
            queryset.values("patient").annotate(s=Sum(expression)).values("s")[:1],
            output_field=MONEY,
        ),
        ZERO,
    )


def annotate_patient_debt(procedures):
    """Adds `patient_debt`: what the row's patient owes in total (not this line's own share).

    Payments are not tied to lines, so a per-line debt would be a guess; the patient's
    balance is the figure the desk calls about.
    """
    charged = _sum_subquery(
        Procedure.objects.live().filter(patient=OuterRef("patient")),
        PROCEDURE_TOTAL,
    )
    paid = _sum_subquery(
        Payment.objects.live().filter(patient=OuterRef("patient")),
        F("amount"),
    )
    return procedures.annotate(_charged=charged, _paid=paid).annotate(
        patient_debt=ExpressionWrapper(F("_charged") - F("_paid"), output_field=MONEY)
    )


def annotate_balance(patients):
    """Adds `charged`, `paid` and `debt` (charged - paid) to a Patient queryset."""
    charged = _sum_subquery(
        Procedure.objects.live().filter(patient=OuterRef("pk")),
        PROCEDURE_TOTAL,
    )
    paid = _sum_subquery(
        Payment.objects.live().filter(patient=OuterRef("pk")),
        F("amount"),
    )
    return patients.annotate(charged=charged, paid=paid).annotate(
        debt=ExpressionWrapper(F("charged") - F("paid"), output_field=MONEY)
    )
