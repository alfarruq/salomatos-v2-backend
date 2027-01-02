from django.utils import timezone
from rest_framework import serializers

from apps.billing.models import Payment, PaymentEdit
from apps.patients.models import Patient
from apps.tenancy.fields import ClinicRelatedField


class PaymentSerializer(serializers.ModelSerializer):
    clinic_name = serializers.CharField(source="clinic.name", read_only=True)
    patient = ClinicRelatedField(queryset=Patient.objects.all())
    patient_name = serializers.CharField(source="patient.full_name", read_only=True)
    received_by_name = serializers.CharField(source="received_by.user.full_name", read_only=True)
    paid_at = serializers.DateTimeField(required=False)

    class Meta:
        model = Payment
        fields = [
            "id",
            "clinic",
            "clinic_name",
            "patient",
            "patient_name",
            "amount",
            "method",
            "paid_at",
            "received_by",
            "received_by_name",
            "notes",
            "voided_at",
            "void_reason",
        ]
        read_only_fields = ["id", "clinic", "received_by", "voided_at", "void_reason"]

    def validate(self, attrs):
        attrs.setdefault("paid_at", timezone.now())
        if attrs["paid_at"] > timezone.now():
            raise serializers.ValidationError({"paid_at": "A payment cannot be in the future."}, code="invalid")
        return attrs


class PaymentUpdateSerializer(serializers.ModelSerializer):
    """Corrects a payment. Every correction needs a reason; the old values go to `PaymentEdit`."""

    # Required on every edit; `partial=True` would skip the field-level flag, so `validate` enforces it.
    reason = serializers.CharField(min_length=3, max_length=255, write_only=True, required=False)

    class Meta:
        model = Payment
        fields = ["amount", "method", "paid_at", "notes", "reason"]

    def validate(self, attrs):
        payment = self.instance
        if payment.voided_at is not None:
            raise serializers.ValidationError("A voided payment cannot be edited.", code="voided")
        if "reason" not in attrs:
            raise serializers.ValidationError({"reason": "Say why the payment changed."}, code="required")
        if "paid_at" in attrs and attrs["paid_at"] > timezone.now():
            raise serializers.ValidationError({"paid_at": "A payment cannot be in the future."}, code="invalid")
        return attrs

    def update(self, instance, validated_data):
        reason = validated_data.pop("reason")
        before = {field: getattr(instance, field) for field in validated_data}
        instance = super().update(instance, validated_data)
        changes = {
            field: [str(old), str(getattr(instance, field))]
            for field, old in before.items()
            if field != "notes" and old != getattr(instance, field)
        }
        if changes or "notes" in before:
            PaymentEdit.objects.create(
                clinic=instance.clinic,
                payment=instance,
                edited_by=self.context["request"].membership,
                changes=changes,
                reason=reason,
            )
        return instance


class PatientBalanceSerializer(serializers.ModelSerializer):
    clinic_name = serializers.CharField(source="clinic.name", read_only=True)
    charged = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    paid = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    debt = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = Patient
        fields = ["id", "clinic", "clinic_name", "full_name", "phone_number", "charged", "paid", "debt"]
        read_only_fields = fields
