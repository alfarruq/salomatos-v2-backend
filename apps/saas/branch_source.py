"""Reads one branch of a v2 organization in the shape the v1 importer expects.

The 2026-11-20 history archive was imported into its own organization, but it
is the same clinic as the live one at an earlier time. This lets `import_v1`
merge that branch into the live branch with the same matching rules, so the
overlap between the two is recognised instead of doubled.

Everything is read through the ORM and nothing in the source is changed.
Voided procedures and payments are left out. Money is rebuilt the way the
importer wrote it: a payment belongs to the treatment of the same patient on
the same day, so each treatment's `total_paid` is its day's payments, handed
out in order up to its price, with any excess kept on the day's last treatment.
Payments on a day without a treatment are passed on as payments of their own.
"""

from collections import Counter
from decimal import Decimal
from zoneinfo import ZoneInfo

from apps.billing.models import Payment
from apps.catalog.models import Service
from apps.dental.models import Procedure
from apps.patients.models import Patient
from apps.scheduling.models import Appointment
from apps.tenancy.models import Clinic, Membership, Specialty

TASHKENT = ZoneInfo("Asia/Tashkent")
SKIPPED_APPOINTMENT_STATUSES = (Appointment.Status.CANCELLED, Appointment.Status.NO_SHOW)


def load_branch(clinic: Clinic, placeholder_patient_name: str, placeholder_service_name: str) -> dict:
    members = list(Membership.objects.filter(clinic=clinic).select_related("user"))
    patients = Patient.objects.filter(clinic=clinic)
    placeholder_patients = set(patients.filter(full_name=placeholder_patient_name).values_list("pk", flat=True))
    leads = set(patients.filter(registered_at__isnull=True).values_list("pk", flat=True))
    services = list(Service.objects.filter(clinic=clinic))
    placeholder_services = {s.pk for s in services if s.name == placeholder_service_name}
    issues: Counter = Counter()

    users = [_staff_row(m) for m in members]
    for patient in patients.exclude(pk__in=placeholder_patients | leads):
        if patient.archived_at is not None:
            issues["archived_patients_added_as_active"] += 1
        users.append(_patient_row(patient))

    paid_pool = Counter()
    for payment in Payment.objects.filter(clinic=clinic, voided_at__isnull=True):
        paid_pool[(payment.patient_id, payment.paid_at)] += payment.amount

    treatments = []
    last_on_day: dict[tuple, dict] = {}
    for procedure in Procedure.objects.filter(clinic=clinic, voided_at__isnull=True).order_by(
        "performed_at", "created_at"
    ):
        key = (procedure.patient_id, procedure.performed_at)
        share = min(paid_pool[key], procedure.unit_price)
        paid_pool[key] -= share
        row = _treatment_row(procedure, share, placeholder_patients, placeholder_services)
        treatments.append(row)
        last_on_day[key] = row
    # A payment above the price (an overpaid treatment) stays on that treatment, so the books match.
    extra_payments = []
    for key, amount in paid_pool.items():
        if amount <= 0:
            continue
        if key in last_on_day:
            last_on_day[key]["total_paid"] += amount
        else:
            # An advance or a payment on a day without work: it moves over as a payment of its own.
            extra_payments.append({"patient_id": key[0], "paid_at": key[1], "amount": amount})

    appointments = []
    for appointment in Appointment.objects.filter(clinic=clinic).select_related("service"):
        if appointment.status in SKIPPED_APPOINTMENT_STATUSES:
            issues["cancelled_or_no_show_appointments_left_out"] += 1
            continue
        appointments.append(_appointment_row(appointment, appointment.patient_id in leads))

    return {
        "clinic": {"name": None, "phone_number": "", "address": "", "working_hours": None, "admin_id": None},
        "users": users,
        "doctor_types": [{"id": s.pk, "name": s.name} for s in Specialty.objects.filter(clinic=clinic)],
        "treatment_types": [
            {"id": s.pk, "name": s.name, "price": s.price, "doctor_type_id": s.specialty_id}
            for s in services
            if s.pk not in placeholder_services
        ],
        "treatments": treatments,
        "appointments": appointments,
        "extra_payments": extra_payments,
        "recipes": [],
        "medicines": [],
        "gallery": 0,
        "single_clinic": True,
        "extra_issues": issues,
    }


def _staff_row(member: Membership) -> dict:
    user = member.user
    # Owners and admins have no counterpart in the target: their work is kept under its owner.
    role = "doctor" if member.role == Membership.Role.DOCTOR else "superadmin"
    return {
        "id": member.pk,
        "username": user.username,
        "full_name": user.full_name,
        "phone_number": user.phone_number,
        "birth_date": None,
        "address": "",
        "role": role,
        "is_active": member.is_active,
        "doctor_id": None,
        "doctor_type_id": member.specialty_id,
        "experience": member.experience_years,
        "biography": member.biography,
        "created_at": member.created_at,
    }


def _patient_row(patient: Patient) -> dict:
    return {
        "id": patient.pk,
        "username": None,
        "full_name": patient.full_name,
        "phone_number": patient.phone_number,
        "birth_date": patient.birth_date,
        "address": patient.address,
        "role": "patient",
        "is_active": True,
        "doctor_id": patient.primary_doctor_id,
        "doctor_type_id": None,
        "experience": None,
        "biography": "",
        "created_at": patient.created_at,
    }


def _treatment_row(procedure: Procedure, paid: Decimal, placeholder_patients: set, placeholder_services: set) -> dict:
    return {
        "id": procedure.pk,
        "created_at": procedure.created_at,
        "total_treatment_cost": procedure.unit_price,
        "total_paid": paid,
        "tooth_number": procedure.tooth,
        "start_date": procedure.performed_at.astimezone(TASHKENT).date(),
        "notes": procedure.notes,
        "doctor_id": procedure.doctor_id,
        # The target keeps its own stand-ins for deleted patients and services.
        "patient_id": None if procedure.patient_id in placeholder_patients else procedure.patient_id,
        "treatment_type_id": None if procedure.service_id in placeholder_services else procedure.service_id,
        "status": "completed" if procedure.status == Procedure.Status.COMPLETED else "in_progress",
    }


def _appointment_row(appointment: Appointment, lead: bool) -> dict:
    start = appointment.start_at.astimezone(TASHKENT)
    return {
        "id": appointment.pk,
        "created_at": appointment.created_at,
        "date": start.date(),
        "time": start.time(),
        "notes": appointment.notes,
        "status": "completed" if appointment.status == Appointment.Status.COMPLETED else "in_progress",
        "doctor_id": appointment.doctor_id,
        # A lead is not imported as a patient, so its booking has nobody to belong to.
        "patient_id": None if lead else appointment.patient_id,
        "tooth_number": None,
        "treatment_type": appointment.service.name if appointment.service_id else None,
    }
