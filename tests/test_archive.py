from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.archive import services
from apps.billing.models import Payment
from apps.bot.models import BotAccount
from apps.catalog.models import Service
from apps.clinical.models import Prescription
from apps.dental.models import PlanItem, Procedure, TreatmentPlan
from apps.patients.models import MedicalHistory, Patient
from apps.scheduling.models import Appointment

REPORT = "/api/v1/reports/finance/?from=2026-10-01&to=2026-10-31"


@pytest.fixture
def service(world):
    return Service.objects.create(clinic=world.branch_a, name="Crown", price=Decimal("1000"))


def owner(world):
    return world.client(world.owner, clinic=world.branch_a)


def line(world, service, *, patient=None, doctor=None, at="2026-10-10T07:00:00Z"):
    patient = patient or world.patient_a
    return Procedure.objects.create(
        clinic=world.branch_a,
        patient=patient,
        doctor=doctor or world.doctor_a,
        service=service,
        unit_price=service.price,
        performed_at=at,
    )


def payment(world, *, patient=None, procedure=None, amount="400", at="2026-10-10T08:00:00Z"):
    return Payment.objects.create(
        clinic=world.branch_a,
        patient=patient or world.patient_a,
        procedure=procedure,
        amount=Decimal(amount),
        method="cash",
        paid_at=at,
        received_by=world.admin_a,
    )


def totals(world):
    return owner(world).get(REPORT).json()["totals"]


# -- deleting a procedure ------------------------------------------------------------------------


def test_archiving_a_procedure_takes_its_money_out_of_every_report(world, service):
    kept = line(world, service)
    gone = line(world, service)
    payment(world, procedure=gone, amount="400")
    payment(world, amount="100")  # later payment, not tied to a line: stays
    assert totals(world)["billed"] == "2000.00"
    assert totals(world)["collected"] == "500.00"

    response = world.client(world.admin_a).post(
        f"/api/v1/procedures/{gone.pk}/archive/", {"reason": "entered twice"}, format="json"
    )
    assert response.status_code == 200
    # Past months change too: the line never counted.
    assert totals(world)["billed"] == "1000.00"
    assert totals(world)["collected"] == "100.00"
    gone.refresh_from_db()
    assert gone.archive_reason == "entered twice" and gone.archived_by == world.admin_a
    listed = world.client(world.admin_a).get(f"/api/v1/procedures/?patient={world.patient_a.pk}").json()["results"]
    assert [row["id"] for row in listed] == [str(kept.pk)]


def test_reason_is_optional(world, service):
    gone = line(world, service)
    assert world.client(world.admin_a).post(f"/api/v1/procedures/{gone.pk}/archive/").status_code == 200


def test_doctor_archives_only_their_own_procedure(world, service):
    mine = line(world, service)
    colleagues = line(world, service, doctor=world.doctor_a2)
    doctor = world.client(world.doctor_a)
    # A doctor's list is their own work, so a colleague's line is not even found.
    assert doctor.post(f"/api/v1/procedures/{colleagues.pk}/archive/").status_code == 404
    colleagues.refresh_from_db()
    assert colleagues.archived_at is None
    assert doctor.post(f"/api/v1/procedures/{mine.pk}/archive/").status_code == 200


def test_procedure_restore_brings_the_money_back(world, service):
    gone = line(world, service)
    payment(world, procedure=gone, amount="400")
    world.client(world.admin_a).post(f"/api/v1/procedures/{gone.pk}/archive/")
    listed = owner(world).get("/api/v1/archive/procedures/").json()["results"]
    assert [(row["id"], row["paid_total"], row["days_left"]) for row in listed] == [(str(gone.pk), "400.00", 30)]
    assert owner(world).post(f"/api/v1/archive/procedures/{gone.pk}/restore/").status_code == 204
    assert totals(world)["collected"] == "400.00"
    assert owner(world).get("/api/v1/archive/procedures/").json()["results"] == []


def test_archived_planned_work_reopens_the_plan_item(world, service):
    plan = TreatmentPlan.objects.create(
        clinic=world.branch_a,
        patient=world.patient_a,
        doctor=world.doctor_a,
        title="t",
        status=TreatmentPlan.Status.ACCEPTED,
    )
    item = PlanItem.objects.create(plan=plan, service=service, unit_price=service.price)
    done = line(world, service)
    done.plan_item = item
    done.save()
    world.client(world.admin_a).post(f"/api/v1/procedures/{done.pk}/archive/")
    item.refresh_from_db()
    assert item.status == PlanItem.Status.PLANNED


# -- deleting a patient --------------------------------------------------------------------------


def test_archiving_a_patient_removes_their_money_and_bookings(world, service):
    other = line(world, service, patient=world.patient_a2, doctor=world.doctor_a2)
    mine = line(world, service)
    payment(world, procedure=mine, amount="1000")
    now = timezone.now()
    future = Appointment.objects.create(
        clinic=world.branch_a,
        patient=world.patient_a,
        doctor=world.doctor_a,
        start_at=now + timedelta(days=2),
        end_at=now + timedelta(days=2, hours=1),
    )
    past = Appointment.objects.create(
        clinic=world.branch_a,
        patient=world.patient_a,
        doctor=world.doctor_a,
        start_at=now - timedelta(days=5),
        end_at=now - timedelta(days=5) + timedelta(hours=1),
        status=Appointment.Status.COMPLETED,
    )
    assert totals(world)["billed"] == "2000.00"

    assert world.client(world.doctor_a).post(f"/api/v1/patients/{world.patient_a.pk}/archive/").status_code == 200

    assert totals(world) == {**totals(world), "billed": "1000.00", "collected": "0.00"}
    future.refresh_from_db()
    past.refresh_from_db()
    assert future.status == Appointment.Status.CANCELLED
    assert past.status == Appointment.Status.COMPLETED
    mine.refresh_from_db()
    assert mine.archived_at is not None and other.archived_at is None


def test_archived_patient_is_hidden_from_every_staff_view(world, service):
    mine = line(world, service)
    admin = world.client(world.admin_a)
    admin.post(f"/api/v1/patients/{world.patient_a.pk}/archive/")
    assert admin.get(f"/api/v1/patients/{world.patient_a.pk}/").status_code == 404
    assert admin.get(f"/api/v1/balances/{world.patient_a.pk}/").status_code == 404
    assert admin.get("/api/v1/procedures/").json()["results"] == []
    created = admin.post(
        "/api/v1/payments/", {"patient": str(world.patient_a.pk), "amount": "5", "method": "cash"}, format="json"
    )
    assert created.status_code == 400
    assert mine.pk  # the row itself is untouched


def test_patient_restore_returns_only_what_went_with_it(world, service):
    earlier = line(world, service)
    world.client(world.admin_a).post(f"/api/v1/procedures/{earlier.pk}/archive/")
    cascaded = line(world, service)
    payment(world, patient=world.patient_a, procedure=cascaded, amount="300")
    world.client(world.admin_a).post(f"/api/v1/patients/{world.patient_a.pk}/archive/")

    listed = owner(world).get("/api/v1/archive/patients/").json()["results"]
    assert [(row["id"], row["procedures_count"], row["paid_total"]) for row in listed] == [
        (str(world.patient_a.pk), 1, "300.00")
    ]
    # Only the line deleted on its own is listed; the one that went with the patient is not.
    separate = owner(world).get("/api/v1/archive/procedures/").json()["results"]
    assert [row["id"] for row in separate] == [str(earlier.pk)]

    assert owner(world).post(f"/api/v1/archive/patients/{world.patient_a.pk}/restore/").status_code == 204
    cascaded.refresh_from_db()
    earlier.refresh_from_db()
    assert cascaded.archived_at is None
    assert earlier.archived_at is not None
    assert totals(world)["collected"] == "300.00"
    # Cancelled bookings are not revived: the desk books again.


# -- the owner's archive -------------------------------------------------------------------------


def test_archive_is_the_owners_alone(world, service):
    gone = line(world, service)
    world.client(world.admin_a).post(f"/api/v1/procedures/{gone.pk}/archive/")
    world.client(world.admin_a).post(f"/api/v1/patients/{world.patient_a2.pk}/archive/")
    for member in (world.admin_a, world.doctor_a):
        client = world.client(member)
        assert client.get("/api/v1/archive/patients/").status_code == 403
        assert client.get("/api/v1/archive/procedures/").status_code == 403
        assert client.post(f"/api/v1/archive/patients/{world.patient_a2.pk}/restore/").status_code == 403
        assert client.post(f"/api/v1/archive/patients/{world.patient_a2.pk}/erase/").status_code == 403


def test_archive_does_not_cross_clinics(world):
    world.client(world.admin_b).post(f"/api/v1/patients/{world.patient_b.pk}/archive/")
    mine = owner(world)
    assert mine.get("/api/v1/archive/patients/").json()["results"] == []
    assert mine.post(f"/api/v1/archive/patients/{world.patient_b.pk}/restore/").status_code == 404
    assert mine.post(f"/api/v1/archive/patients/{world.patient_b.pk}/erase/").status_code == 404
    world.patient_b.refresh_from_db()
    assert world.patient_b.archived_at is not None and world.patient_b.purged_at is None


def test_all_branches_view_lists_but_cannot_change(world):
    world.client(world.admin_b).post(f"/api/v1/patients/{world.patient_b.pk}/archive/")
    everywhere = world.client(world.owner, organization=world.org)
    assert [row["id"] for row in everywhere.get("/api/v1/archive/patients/").json()["results"]] == [
        str(world.patient_b.pk)
    ]
    assert everywhere.post(f"/api/v1/archive/patients/{world.patient_b.pk}/restore/").status_code == 400


def test_days_left_counts_down_from_thirty(world):
    services.archive_patient(world.patient_a, world.admin_a, now=timezone.now() - timedelta(days=12, hours=1))
    row = owner(world).get("/api/v1/archive/patients/").json()["results"][0]
    assert row["days_left"] == 18


# -- erasing -------------------------------------------------------------------------------------


def make_full_patient(world, service):
    MedicalHistory.objects.create(patient=world.patient_a, clinic=world.branch_a, allergies="penicillin")
    Prescription.objects.create(clinic=world.branch_a, patient=world.patient_a, doctor=world.doctor_a, notes="x")
    assert BotAccount.objects.filter(patient=world.patient_a).exists()  # issued by a signal on creation
    gone = line(world, service)
    gone.notes = "root canal on 36"
    gone.save()
    payment(world, procedure=gone, amount="400")
    return gone


def test_owner_erases_personal_data_but_the_row_and_money_stay(world, service):
    gone = make_full_patient(world, service)
    world.client(world.admin_a).post(f"/api/v1/patients/{world.patient_a.pk}/archive/")
    response = owner(world).post(f"/api/v1/archive/patients/{world.patient_a.pk}/erase/")
    assert response.status_code == 200
    assert response.json()["full_name"] == services.ERASED_NAME
    patient = Patient.objects.get(pk=world.patient_a.pk)
    assert (patient.phone_number, patient.notes, patient.primary_doctor, patient.purged_at is not None) == (
        "",
        "",
        None,
        True,
    )
    assert not MedicalHistory.objects.filter(patient=patient).exists()
    assert not Prescription.objects.filter(patient=patient).exists()
    assert not BotAccount.objects.filter(patient=patient).exists()
    gone.refresh_from_db()
    assert gone.notes == ""
    assert Payment.objects.filter(patient=patient).count() == 1
    # Erased means final.
    assert owner(world).post(f"/api/v1/archive/patients/{patient.pk}/restore/").status_code == 400
    assert owner(world).post(f"/api/v1/archive/patients/{patient.pk}/erase/").status_code == 400


def test_owner_erases_a_procedure(world, service):
    gone = line(world, service)
    gone.notes = "secret"
    gone.tooth = 36
    gone.save()
    world.client(world.admin_a).post(f"/api/v1/procedures/{gone.pk}/archive/")
    assert owner(world).post(f"/api/v1/archive/procedures/{gone.pk}/erase/").status_code == 200
    gone.refresh_from_db()
    assert (gone.notes, gone.tooth, gone.purged_at is not None, gone.unit_price) == ("", None, True, Decimal("1000"))


def test_thirty_days_in_the_archive_erase_by_themselves(world, service):
    make_full_patient(world, service)
    old = timezone.now() - timedelta(days=31)
    services.archive_patient(world.patient_a, world.admin_a, now=old)
    services.archive_patient(world.patient_a2, world.admin_a)  # fresh
    call_command("erase_expired_archive")
    world.patient_a.refresh_from_db()
    world.patient_a2.refresh_from_db()
    assert world.patient_a.purged_at is not None
    assert world.patient_a2.purged_at is None and world.patient_a2.full_name == "Patient A2"


def test_staff_archive_is_audited(world, service):
    from apps.audit.models import AuditLog

    world.client(world.admin_a).post(f"/api/v1/patients/{world.patient_a.pk}/archive/")
    assert AuditLog.objects.filter(action="archive", target_id=world.patient_a.pk).exists()
