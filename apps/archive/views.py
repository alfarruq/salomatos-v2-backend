from decimal import Decimal

from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.archive import services
from apps.archive.serializers import ArchivedPatientSerializer, ArchivedProcedureSerializer
from apps.audit.models import AuditLog
from apps.audit.services import record, record_many
from apps.billing.models import Payment
from apps.dental.models import Procedure
from apps.patients.models import Patient
from apps.tenancy.viewsets import ClinicScopedMixin

MONEY = DecimalField(max_digits=14, decimal_places=2)
ZERO = Value(Decimal("0.00"), output_field=MONEY)


def _sum_of(queryset, expression, group):
    return Coalesce(
        Subquery(queryset.values(group).annotate(s=Sum(expression)).values("s")[:1], output_field=MONEY), ZERO
    )


class _ArchiveViewSet(ClinicScopedMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """The owner's archive. Staff never reach these rows: their own endpoints hide anything archived."""

    organization_actions = frozenset({"list"})
    required_permissions = {
        "list": "archive:view",
        "restore": "archive:manage",
        "erase": "archive:manage",
    }
    audit_reads = False  # list pages are recorded row by row below

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        record_many(request, AuditLog.Action.VIEW, page)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def _live_item(self):
        item = self.get_object()
        if item.purged_at is not None:
            raise ValidationError("Its personal data was already erased.", code="erased")
        return item


class ArchivedPatientViewSet(_ArchiveViewSet):
    queryset = Patient.objects.select_related("clinic", "archived_by__user")
    serializer_class = ArchivedPatientSerializer

    def get_queryset(self):
        stamp = OuterRef("archived_at")
        paid = Payment.objects.filter(patient=OuterRef("pk"), archived_at=stamp, voided_at__isnull=True)
        lines = Procedure.objects.filter(patient=OuterRef("pk"), archived_at=stamp, voided_at__isnull=True)
        return (
            super()
            .get_queryset()
            .filter(archived_at__isnull=False)
            # A lead the nightly cleanup put away was never a patient: nothing to restore or erase.
            .filter(registered_at__isnull=False)
            .annotate(
                paid_total=_sum_of(paid, F("amount"), "patient"),
                procedures_count=Coalesce(
                    Subquery(lines.values("patient").annotate(c=Sum(Value(1))).values("c")[:1]), Value(0)
                ),
            )
            .order_by("archived_at")
        )

    @extend_schema(request=None, responses={200: ArchivedPatientSerializer})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None):
        patient = self._live_item()
        services.restore_patient(patient)
        record(request, AuditLog.Action.RESTORE, patient)
        return Response(status=204)

    @extend_schema(request=None, responses={200: ArchivedPatientSerializer})
    @action(detail=True, methods=["post"])
    def erase(self, request, pk=None):
        """Wipes the personal data now instead of waiting out the retention period."""
        patient = self._live_item()
        services.erase_patient(patient)
        record(request, AuditLog.Action.DELETE, patient)
        return Response(self.get_serializer(self.get_queryset().get(pk=patient.pk)).data)


class ArchivedProcedureViewSet(_ArchiveViewSet):
    queryset = Procedure.objects.select_related("clinic", "patient", "service", "doctor__user", "archived_by__user")
    serializer_class = ArchivedProcedureSerializer

    def get_queryset(self):
        paid = Payment.objects.filter(procedure=OuterRef("pk"), voided_at__isnull=True)
        return (
            super()
            .get_queryset()
            .filter(archived_at__isnull=False)
            # Lines that went with their patient are restored and erased with the patient.
            .exclude(archived_at=F("patient__archived_at"))
            .annotate(paid_total=_sum_of(paid, F("amount"), "procedure"))
            .order_by("archived_at")
        )

    @extend_schema(request=None, responses={204: None})
    @action(detail=True, methods=["post"])
    def restore(self, request, pk=None):
        procedure = self._live_item()
        if procedure.patient.archived_at is not None:
            raise ValidationError("Restore the patient first.", code="patient_archived")
        services.restore_procedure(procedure)
        record(request, AuditLog.Action.RESTORE, procedure)
        return Response(status=204)

    @extend_schema(request=None, responses={200: ArchivedProcedureSerializer})
    @action(detail=True, methods=["post"])
    def erase(self, request, pk=None):
        procedure = self._live_item()
        services.erase_procedure(procedure)
        record(request, AuditLog.Action.DELETE, procedure)
        return Response(self.get_serializer(self.get_queryset().get(pk=procedure.pk)).data)
