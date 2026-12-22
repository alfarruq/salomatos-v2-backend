"""Editing a recorded procedure: who may, what is kept, and that money follows the price."""

from decimal import Decimal

from apps.catalog.models import Service
from apps.dental.models import Procedure, ProcedureEdit

from .test_finance import payment, procedure

PROCEDURES = "/api/v1/procedures/"


def url(proc):
    return f"{PROCEDURES}{proc.pk}/"


def debt(client, patient):
    return Decimal(client.get(f"/api/v1/balances/{patient.pk}/").json()["debt"])


def test_price_change_needs_a_reason_and_moves_the_debt_but_keeps_payments(world):
    proc = procedure(world, amount="1000000")
    payment(world, amount="400000")
    admin = world.client(world.admin_a)

    assert admin.patch(url(proc), {"unit_price": "800000"}, format="json").status_code == 400
    response = admin.patch(url(proc), {"unit_price": "800000", "reason": "Discount agreed"}, format="json")
    assert response.status_code == 200, response.json()

    assert debt(admin, world.patient_a) == Decimal("400000")
    edit = ProcedureEdit.objects.get(procedure=proc)
    assert edit.changes == {"unit_price": ["1000000.00", "800000.00"]}
    assert edit.reason == "Discount agreed"
    assert edit.edited_by == world.admin_a


def test_doctor_edits_own_line_including_price_but_not_a_colleagues(world):
    mine = procedure(world)
    colleagues = procedure(world, doctor=world.doctor_a2)
    doctor = world.client(world.doctor_a)

    body = {"unit_price": "900000", "tooth": 16, "reason": "Fixed price"}
    assert doctor.patch(url(mine), body, format="json").status_code == 200
    assert doctor.patch(url(colleagues), body, format="json").status_code == 404
    # A doctor cannot hand their line to a colleague.
    assert doctor.patch(url(mine), {"doctor": str(world.doctor_a2.pk)}, format="json").status_code == 403
    # An admin can.
    admin = world.client(world.admin_a)
    assert admin.patch(url(mine), {"doctor": str(world.doctor_a2.pk)}, format="json").status_code == 200


def test_edit_rejects_foreign_service_voided_line_and_unneeded_surfaces(world):
    proc = procedure(world)
    foreign = Service.objects.create(clinic=world.other_clinic, name="X", price=Decimal("1"))
    admin = world.client(world.admin_a)

    assert admin.patch(url(proc), {"service": str(foreign.pk)}, format="json").status_code == 400
    assert admin.patch(url(proc), {"surfaces": ["O"]}, format="json").status_code == 400
    assert admin.patch(url(proc), {"tooth": 99}, format="json").status_code == 400

    admin.post(f"{url(proc)}void/", {"reason": "mistake"}, format="json")
    assert admin.patch(url(proc), {"notes": "x"}, format="json").status_code == 400


def test_other_clinic_and_status_roundtrip(world):
    proc = procedure(world)
    assert world.client(world.other_admin).patch(url(proc), {"notes": "x"}, format="json").status_code == 404

    admin = world.client(world.admin_a)
    assert admin.patch(url(proc), {"status": "in_progress"}, format="json").status_code == 200
    proc.refresh_from_db()
    assert proc.status == Procedure.Status.IN_PROGRESS and proc.completed_at is None
    assert admin.patch(url(proc), {"status": "completed"}, format="json").status_code == 200
    proc.refresh_from_db()
    assert proc.completed_at is not None and proc.completed_by == world.admin_a
