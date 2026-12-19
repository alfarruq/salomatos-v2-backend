"""Deleting in this system means archiving: nothing leaves the books until the owner says so.

Staff "delete" a patient or a procedure; it moves to the owner's archive and its
money stops counting everywhere (`LedgerQuerySet.live`). The owner can bring it
back, or erase the personal data; after `RETENTION` days the erase happens by itself.

A cascade stamps children with the *same* timestamp as the parent. That is how a
restore finds exactly the rows that went with it, and leaves alone anything that
was archived on its own earlier.
"""

import math
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditLog
from apps.billing.models import Payment
from apps.bot.models import BotAccount
from apps.clinical.models import Prescription
from apps.dental.models import Procedure, ToothEvent, ToothRecord, TreatmentPlan
from apps.dental.plans import close_plan_item, reopen_plan_item
from apps.imaging.models import Attachment
from apps.patients.models import MedicalHistory, Patient
from apps.scheduling.models import Appointment

RETENTION = timedelta(days=30)
ERASED_NAME = "Deleted patient"
# Bookings that have not happened yet and still hold a slot; cancelled with the patient.
FUTURE = (Appointment.Status.SCHEDULED, Appointment.Status.CONFIRMED)


def purge_at(archived_at):
    return archived_at + RETENTION


def days_left(archived_at, now=None) -> int:
    """Whole days until the automatic erase; a started day counts, so "1" is the last day."""
    remaining = purge_at(archived_at) - (now or timezone.now())
    return max(0, math.ceil(remaining.total_seconds() / 86400))


def _audit(actor, clinic_id, action, obj):
    AuditLog.objects.create(
        clinic_id=clinic_id,
        actor=actor,
        action=action,
        target_type=obj._meta.label_lower,
        target_id=obj.pk,
    )


@transaction.atomic
def archive_patient(patient: Patient, membership, reason: str = "", now=None) -> None:
    now = now or timezone.now()
    patient.archived_at = now
    patient.archived_by = membership
    patient.archive_reason = reason
    patient.save(update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"])
    Procedure.objects.filter(patient=patient, archived_at__isnull=True).update(archived_at=now)
    Payment.objects.filter(patient=patient, archived_at__isnull=True).update(archived_at=now)
    # No reminders for someone who is no longer a patient; the slot is free again.
    Appointment.objects.filter(patient=patient, status__in=FUTURE, start_at__gte=now).update(
        status=Appointment.Status.CANCELLED
    )


@transaction.atomic
def restore_patient(patient: Patient) -> None:
    stamp = patient.archived_at
    Procedure.objects.filter(patient=patient, archived_at=stamp).update(archived_at=None)
    Payment.objects.filter(patient=patient, archived_at=stamp).update(archived_at=None)
    patient.archived_at = None
    patient.archived_by = None
    patient.archive_reason = ""
    patient.save(update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"])


@transaction.atomic
def archive_procedure(procedure: Procedure, membership, reason: str = "", now=None) -> None:
    now = now or timezone.now()
    procedure.archived_at = now
    procedure.archived_by = membership
    procedure.archive_reason = reason
    procedure.save(update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"])
    # Only money taken together with this line goes with it; later payments are the patient's.
    Payment.objects.filter(procedure=procedure, archived_at__isnull=True).update(archived_at=now)
    reopen_plan_item(procedure)


@transaction.atomic
def restore_procedure(procedure: Procedure) -> None:
    stamp = procedure.archived_at
    Payment.objects.filter(procedure=procedure, archived_at=stamp).update(archived_at=None)
    procedure.archived_at = None
    procedure.archived_by = None
    procedure.archive_reason = ""
    procedure.save(update_fields=["archived_at", "archived_by", "archive_reason", "updated_at"])
    if procedure.status == Procedure.Status.COMPLETED and procedure.voided_at is None:
        close_plan_item(procedure)


@transaction.atomic
def erase_patient(patient: Patient, now=None) -> None:
    """Wipes who the patient is and what was found, keeps the empty row.

    The row stays because payments, procedures and the audit log point at it
    (CLAUDE.md: patients are never deleted). Money rows keep their amounts, so
    past reports do not move, but nothing in them can identify anyone any more.
    """
    now = now or timezone.now()
    for attachment in Attachment.objects.filter(patient=patient):
        attachment.file.delete(save=False)
        attachment.delete()
    Prescription.objects.filter(patient=patient).delete()
    MedicalHistory.objects.filter(patient=patient).delete()
    ToothRecord.objects.filter(patient=patient).delete()
    ToothEvent.objects.filter(patient=patient).delete()
    TreatmentPlan.objects.filter(patient=patient).update(notes="", title="")
    Procedure.objects.filter(patient=patient).update(notes="", archive_reason="", void_reason="")
    Payment.objects.filter(patient=patient).update(notes="", void_reason="")
    Appointment.objects.filter(patient=patient).update(notes="")
    # The bot login dies with the person.
    BotAccount.objects.filter(patient=patient).delete()
    patient.full_name = ERASED_NAME
    patient.phone_number = ""
    patient.birth_date = None
    patient.workplace = ""
    patient.address = ""
    patient.notes = ""
    patient.archive_reason = ""
    patient.primary_doctor = None
    patient.purged_at = now
    patient.save()


@transaction.atomic
def erase_procedure(procedure: Procedure, now=None) -> None:
    """A deleted line keeps its price (money history) but loses what the doctor wrote."""
    procedure.notes = ""
    procedure.archive_reason = ""
    procedure.tooth = None
    procedure.surfaces = []
    procedure.purged_at = now or timezone.now()
    procedure.save()


def erase_expired(now=None) -> int:
    """Erases what has sat in the archive for the whole retention period. Returns how many items."""
    now = now or timezone.now()
    cutoff = now - RETENTION
    count = 0
    for patient in Patient.objects.filter(archived_at__lte=cutoff, purged_at__isnull=True, registered_at__isnull=False):
        erase_patient(patient, now)
        _audit(None, patient.clinic_id, AuditLog.Action.DELETE, patient)
        count += 1
    # Includes lines that went to the archive with a patient: their notes are wiped as well.
    for procedure in Procedure.objects.filter(archived_at__lte=cutoff, purged_at__isnull=True).select_related(
        "patient"
    ):
        erase_procedure(procedure, now)
        _audit(None, procedure.clinic_id, AuditLog.Action.DELETE, procedure)
        count += 1
    return count
