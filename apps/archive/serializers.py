from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.archive.services import days_left, purge_at
from apps.dental.models import Procedure
from apps.patients.models import Patient


class ArchiveSerializer(serializers.Serializer):
    """Why it was deleted. Optional: the front desk should not have to invent a reason."""

    reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")


class _ArchivedBase(serializers.ModelSerializer):
    clinic_name = serializers.CharField(source="clinic.name", read_only=True)
    archived_by_name = serializers.CharField(source="archived_by.user.full_name", read_only=True, default=None)
    purge_at = serializers.SerializerMethodField()
    days_left = serializers.SerializerMethodField()

    @extend_schema_field(serializers.DateTimeField())
    def get_purge_at(self, obj):
        return purge_at(obj.archived_at)

    @extend_schema_field(serializers.IntegerField())
    def get_days_left(self, obj):
        return days_left(obj.archived_at)


class ArchivedPatientSerializer(_ArchivedBase):
    # Money that left the statistics with the patient, so the owner sees what a restore brings back.
    procedures_count = serializers.IntegerField(read_only=True)
    paid_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = Patient
        fields = [
            "id",
            "clinic",
            "clinic_name",
            "full_name",
            "phone_number",
            "archived_at",
            "archived_by_name",
            "archive_reason",
            "purge_at",
            "days_left",
            "purged_at",
            "procedures_count",
            "paid_total",
        ]


class ArchivedProcedureSerializer(_ArchivedBase):
    patient_name = serializers.CharField(source="patient.full_name", read_only=True)
    service_name = serializers.CharField(source="service.name", read_only=True)
    doctor_name = serializers.CharField(source="doctor.user.full_name", read_only=True)
    total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    paid_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = Procedure
        fields = [
            "id",
            "clinic",
            "clinic_name",
            "patient",
            "patient_name",
            "service_name",
            "doctor_name",
            "tooth",
            "performed_at",
            "total",
            "paid_total",
            "archived_at",
            "archived_by_name",
            "archive_reason",
            "purge_at",
            "days_left",
            "purged_at",
        ]
