"""Correcting a payment: who may, that the reason and the old values are kept, and that debt follows."""

from decimal import Decimal

from apps.billing.models import PaymentEdit

from .test_finance import payment, procedure

PAYMENTS = "/api/v1/payments/"


def url(pay):
    return f"{PAYMENTS}{pay.pk}/"


def debt(client, patient):
    return Decimal(client.get(f"/api/v1/balances/{patient.pk}/").json()["debt"])


def test_amount_change_needs_a_reason_keeps_old_value_and_moves_debt(world):
    procedure(world, amount="1000000")
    pay = payment(world, amount="400000")
    admin = world.client(world.admin_a)

    assert admin.patch(url(pay), {"amount": "300000"}, format="json").status_code == 400
    response = admin.patch(url(pay), {"amount": "300000", "method": "card", "reason": "Typo"}, format="json")
    assert response.status_code == 200, response.json()
    assert response.json()["amount"] == "300000.00"

    assert debt(admin, world.patient_a) == Decimal("700000")
    edit = PaymentEdit.objects.get(payment=pay)
    assert edit.changes == {"amount": ["400000.00", "300000.00"], "method": ["cash", "card"]}
    assert edit.reason == "Typo"
    assert edit.edited_by == world.admin_a


def test_doctor_edits_own_patients_payment_only_and_voided_or_future_is_refused(world):
    mine = payment(world)
    other = payment(world, patient=world.patient_a2)
    doctor = world.client(world.doctor_a)
    body = {"amount": "1", "reason": "Fix"}

    assert doctor.patch(url(mine), body, format="json").status_code == 200
    assert doctor.patch(url(other), body, format="json").status_code == 404

    admin = world.client(world.admin_a)
    assert (
        admin.patch(url(mine), {"paid_at": "2999-01-01T00:00:00Z", "reason": "Fix"}, format="json").status_code == 400
    )
    assert admin.delete(url(mine)).status_code in {403, 405}


def test_foreign_clinic_payment_is_not_found_and_voided_is_locked(world):
    foreign = payment(world, patient=world.patient_b)
    admin = world.client(world.admin_a)
    assert admin.patch(url(foreign), {"amount": "1", "reason": "Fix"}, format="json").status_code == 404

    mine = payment(world)
    owner = world.client(world.owner, clinic=world.branch_a)
    owner.post(f"{url(mine)}void/", {"reason": "mistake"}, format="json")
    assert admin.patch(url(mine), {"amount": "1", "reason": "Fix"}, format="json").status_code == 400
