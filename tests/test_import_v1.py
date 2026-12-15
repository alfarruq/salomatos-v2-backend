from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.utils import timezone
from psycopg2.extensions import make_dsn

from apps.accounts.models import User
from apps.billing.models import Payment
from apps.clinical.models import Prescription
from apps.dental.models import Procedure
from apps.patients.models import Patient
from apps.saas import credentials
from apps.scheduling.models import Appointment
from apps.tenancy.models import Membership, Organization

# Only the v1 columns the importer reads; foreign keys are left out on purpose so
# rows can point at missing users, as they can in a real v1 database.
V1_SCHEMA = """
create schema v1src;
set search_path = v1src;
create table authentication_user (id bigint primary key, username varchar(255), full_name varchar(255) not null,
  phone_number varchar(14) not null, birth_date date, address varchar(255), role varchar(200) not null,
  is_active boolean not null, doctor_id bigint, doctor_type_id bigint, experience integer, biography text,
  created_at timestamptz, clinic_id bigint);
create table clinic_clinic (id bigint primary key, name varchar(255) not null, phone_number varchar(14) not null,
  address varchar(255) not null, working_hours jsonb, admin_id bigint);
create table authentication_doctortype (id bigint primary key, name varchar(255) not null, clinic_id bigint);
create table clinic_treatmenttype (id bigint primary key, name varchar(255) not null, price integer,
  clinic_id bigint, doctor_type_id bigint);
create table clinic_treatment (id bigint primary key, created_at timestamptz, total_treatment_cost integer not null,
  total_paid integer not null, tooth_number integer, start_date date not null, notes text, doctor_id bigint,
  patient_id bigint, treatment_type_id bigint, status varchar(20) not null, clinic_id bigint);
create table calendars_appointment (id bigint primary key, created_at timestamptz, date date not null,
  "time" time not null, notes text, status varchar(20) not null, doctor_id bigint not null, patient_id bigint,
  clinic_id bigint, tooth_number integer, treatment_type varchar(255));
create table core_recipe (id bigint primary key, created_at timestamptz, notes text, doctor_id bigint,
  patient_id bigint, clinic_id bigint);
create table core_medicine (id bigint primary key, name varchar(255) not null, dose integer not null,
  type varchar(255) not null, frequency varchar(255) not null, duration integer not null,
  meal varchar(255) not null, minutes integer not null, recipe_id bigint not null);
create table authentication_gallery (id bigint primary key, clinic_id bigint);
"""

PAST = date(2026, 3, 10)
FUTURE = timezone.localdate() + timedelta(days=30)


def _seed(cur):
    cur.execute(V1_SCHEMA)
    users = [
        # id, username, name, phone, role, doctor_id, doctor_type, clinic_id
        (10, "alixmed", "Owner", "+998901110000", "superadmin", None, None, None),
        (11, "dr_one", "Doctor One", "+998901110001", "doctor", None, 1, 10),
        (12, "reception", "Admin One", "+998901110002", "admin", None, None, 10),
        (13, None, "Patient One", "+998901110003", "patient", 11, None, 10),
        (14, None, "Patient Two", "90 111 00 04", "patient", None, None, 10),
        (20, "dentaflow", "Other Owner", "+998901110020", "superadmin", None, None, None),
        (30, None, "Other Patient", "+998901110030", "patient", None, None, 20),
    ]
    for uid, username, name, phone, role, doctor_id, doctor_type, clinic_id in users:
        cur.execute(
            "insert into authentication_user (id, username, full_name, phone_number, role, is_active, doctor_id,"
            " doctor_type_id, experience, created_at, clinic_id) values (%s,%s,%s,%s,%s,true,%s,%s,5,now(),%s)",
            (uid, username, name, phone, role, doctor_id, doctor_type, clinic_id),
        )
    cur.execute(
        "insert into clinic_clinic values (2, 'ALI X MED', '+998901110000', 'Addr', null, 10),"
        " (1, 'Denta Flow', '+998901110020', 'Addr', null, 20)"
    )
    cur.execute("insert into authentication_doctortype values (1, 'Terapevt', 10)")
    cur.execute(
        "insert into clinic_treatmenttype values (1, 'Plomba', 300000, 10, 1), (2, 'Konsultatsiya', null, 10, null),"
        " (3, 'Other clinic service', 1, 20, null)"
    )
    cur.execute(
        "insert into clinic_treatment values"
        " (1, now(), 500000, 200000, 36, %(past)s, 'n', 11, 13, 1, 'completed', 10),"
        " (2, now(), 100000, 0, 99, %(past)s, null, 11, 14, 2, 'in_progress', 10),"
        " (3, now(), 50000, 50000, null, %(past)s, null, 999, 13, 2, 'in_progress', 10),"
        " (4, now(), 70000, 70000, null, %(past)s, null, 20, 30, 3, 'completed', 20),"
        # v1 nulls the link when a patient or a service is deleted.
        " (5, now(), 30000, 30000, null, %(past)s, null, 11, null, 1, 'completed', 10),"
        " (6, now(), 20000, 10000, null, %(past)s, null, 11, 13, null, 'completed', 10)",
        {"past": PAST},
    )
    cur.execute(
        "insert into calendars_appointment values"
        " (1, now(), %(past)s, '10:00', null, 'in_progress', 11, 13, 10, 36, 'Plomba'),"
        " (2, now(), %(future)s, '11:00', 'note', 'in_progress', 11, 14, 10, null, 'Unknown kind'),"
        " (3, now(), %(future)s, '11:00', null, 'in_progress', 20, 30, 20, null, null)",
        {"past": PAST, "future": FUTURE},
    )
    cur.execute("insert into core_recipe values (1, now(), null, 11, 13, 10)")
    cur.execute("insert into core_medicine values (1, 'Ibuprofen', 400, 'tablet', '3 marta', 5, 'keyin', 0, 1)")
    cur.execute("insert into authentication_gallery values (1, 10), (2, 20)")
    # The seeding cursor shares Django's connection, which must go back to the v2 tables.
    cur.execute("reset search_path")


@pytest.fixture
def v1_source(transactional_db):
    with connection.cursor() as cur:
        _seed(cur)
    settings = connection.settings_dict
    conninfo = make_dsn(
        dbname=settings["NAME"],
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
        options="-c search_path=v1src",
    )
    yield conninfo
    with connection.cursor() as cur:
        cur.execute("drop schema v1src cascade")


def _run(conninfo, *extra) -> str:
    out = StringIO()
    call_command("import_v1", "--source", conninfo, "--clinic", "2", *extra, stdout=out)
    return out.getvalue()


def test_dry_run_saves_nothing(v1_source):
    output = _run(v1_source)
    assert "Dry run" in output
    assert "patients: 2" in output
    assert not Organization.objects.exists()
    assert not Patient.objects.exists()
    assert not User.objects.exists()


def test_output_has_no_patient_data(v1_source):
    output = _run(v1_source, "--commit")
    for value in ("Patient One", "Patient Two", "+998901110003", "Ibuprofen"):
        assert value not in output


def test_commit_imports_only_the_chosen_clinic(v1_source):
    _run(v1_source, "--commit", "--name", "ALI X MED (test)")

    org = Organization.objects.get()
    assert org.name == "ALI X MED (test)"
    clinic = org.clinics.get()
    assert Patient.objects.filter(clinic=clinic, archived_at__isnull=True).count() == 2
    assert Patient.objects.count() == 3
    assert not User.objects.filter(username="dentaflow").exists()

    owner = User.objects.get(username="alixmed")
    assert org.owners.filter(pk=owner.pk).exists()
    assert credentials.current(owner)
    doctor = Membership.objects.get(user__username="dr_one")
    assert doctor.role == Membership.Role.DOCTOR
    assert doctor.specialty.name == "Terapevt"
    assert not doctor.user.has_usable_password()
    assert Membership.objects.get(user__username="reception").role == Membership.Role.ADMIN


def test_money_matches_v1(v1_source):
    output = _run(v1_source, "--commit")
    assert Procedure.objects.count() == 5
    assert sum(p.unit_price for p in Procedure.objects.all()) == Decimal("700000")
    payments = Payment.objects.all()
    assert sum(p.amount for p in payments) == Decimal("290000")
    assert {timezone.localtime(p.paid_at).date() for p in payments} == {PAST}
    assert "v1_debt: 410000" in output
    assert "v2_debt: 410000\n" in output


def test_mapping_rules(v1_source):
    output = _run(v1_source, "--commit")
    filled = Procedure.objects.get(unit_price=500000)
    assert filled.tooth == 36
    assert filled.status == Procedure.Status.COMPLETED
    assert Procedure.objects.get(unit_price=100000).tooth is None
    # Unknown doctor: kept under the owner, and reported.
    owner = Membership.objects.get(role=Membership.Role.OWNER)
    assert Procedure.objects.get(unit_price=50000).doctor == owner
    assert "treatment_doctor_unknown_assigned_to_owner: 1" in output

    past = Appointment.objects.get(start_at__date=PAST)
    assert past.status == Appointment.Status.COMPLETED
    assert past.end_at - past.start_at == timedelta(minutes=30)
    assert past.service.name == "Plomba"
    future = Appointment.objects.get(status=Appointment.Status.SCHEDULED)
    assert future.service is None
    assert "Unknown kind" in future.notes

    assert Patient.objects.get(full_name="Patient Two").phone_number == "+998901110004"
    item = Prescription.objects.get().items.get()
    assert item.times_per_day == 3
    assert item.meal_relation == "after"
    assert "gallery_files_not_imported: 1" in output


def test_second_run_with_the_same_name_is_refused(v1_source):
    _run(v1_source, "--commit")
    with pytest.raises(CommandError):
        _run(v1_source, "--commit")
    assert Organization.objects.count() == 1


def test_existing_username_needs_a_prefix(v1_source):
    User.objects.create_user(username="dr_one", password="x", full_name="Someone")
    with pytest.raises(CommandError):
        _run(v1_source, "--commit")
    _run(v1_source, "--commit", "--username-prefix", "t_")
    assert User.objects.filter(username="t_dr_one").exists()


def test_rows_whose_patient_or_service_was_deleted_are_kept(v1_source):
    output = _run(v1_source, "--commit")
    orphan = Procedure.objects.get(unit_price=30000)
    assert orphan.patient.archived_at is not None
    assert orphan.patient.full_name == "O'chirilgan bemor (v1)"
    assert orphan.patient.payments.get().amount == Decimal("30000")
    no_service = Procedure.objects.get(unit_price=20000)
    assert no_service.patient.full_name == "Patient One"
    assert no_service.service.name == "O'chirilgan xizmat (v1)"
    assert not no_service.service.is_active
    assert "treatment_patient_deleted_kept_on_placeholder: 1" in output
    assert "treatment_service_deleted_kept_on_placeholder: 1" in output


# The older single-clinic build: no clinic table, no tenant columns, specialty as text.
ARCHIVE_SCHEMA = """
create schema archsrc;
set search_path = archsrc;
create table authentication_user (id bigint primary key, username varchar(255), full_name varchar(255) not null,
  phone_number varchar(14) not null, birth_date date, address varchar(255), role varchar(200) not null,
  is_active boolean not null, doctor_id bigint, specialty varchar(255), experience integer, biography text,
  created_at timestamptz);
create table clinic_treatmenttype (id bigint primary key, name varchar(255) not null, price integer);
create table clinic_treatment (id bigint primary key, created_at timestamptz, total_treatment_cost integer not null,
  total_paid integer not null, visit_number integer not null, tooth_number integer not null, start_date date not null,
  notes text, doctor_id bigint, patient_id bigint, treatment_type_id bigint, status varchar(20) not null);
create table calendars_appointment (id bigint primary key, created_at timestamptz, date date not null,
  "time" time not null, notes text, status varchar(20) not null, doctor_id bigint not null,
  patient_id bigint not null);
create table core_recipe (id bigint primary key, created_at timestamptz, notes text, doctor_id bigint,
  patient_id bigint);
create table core_medicine (id bigint primary key, name varchar(255) not null, dose integer not null,
  type varchar(255) not null, frequency varchar(255) not null, duration integer not null,
  meal varchar(255) not null, minutes integer not null, recipe_id bigint not null);
create table authentication_gallery (id bigint primary key);
"""


def _seed_archive(cur):
    cur.execute(ARCHIVE_SCHEMA)
    users = [
        (1, "boss", "Boss", "+998901110000", "superadmin", None, None),
        (2, "doc", "Doc", "+998901110001", "doctor", None, "Terapevt"),
        (3, None, "Archive Patient", "+998901110003", "patient", 2, None),
    ]
    for uid, username, name, phone, role, doctor_id, specialty in users:
        cur.execute(
            "insert into authentication_user (id, username, full_name, phone_number, role, is_active, doctor_id,"
            " specialty, created_at) values (%s,%s,%s,%s,%s,true,%s,%s,now())",
            (uid, username, name, phone, role, doctor_id, specialty),
        )
    cur.execute("insert into clinic_treatmenttype values (1, 'Plomba', 300000)")
    cur.execute(
        "insert into clinic_treatment values"
        " (1, now(), 500000, 200000, 1, 0, %(past)s, null, 2, 3, 1, 'completed'),"
        " (2, now(), 100000, 100000, 1, 36, %(past)s, null, 1, 3, 1, 'completed')",
        {"past": PAST},
    )
    cur.execute(
        "insert into calendars_appointment values (1, now(), %(past)s, '10:00', null, 'in_progress', 2, 3)",
        {"past": PAST},
    )
    cur.execute("insert into core_recipe values (1, now(), null, 2, 3)")
    cur.execute("insert into core_medicine values (1, 'Ibuprofen', 400, 'tablet', '3 marta', 5, 'keyin', 0, 1)")
    cur.execute("reset search_path")


@pytest.fixture
def archive_source(transactional_db):
    with connection.cursor() as cur:
        _seed_archive(cur)
    settings = connection.settings_dict
    yield make_dsn(
        dbname=settings["NAME"],
        user=settings["USER"],
        password=settings["PASSWORD"],
        host=settings["HOST"],
        port=settings["PORT"],
        options="-c search_path=archsrc",
    )
    with connection.cursor() as cur:
        cur.execute("drop schema archsrc cascade")


@pytest.fixture
def panel_org(transactional_db):
    from apps.tenancy.models import Clinic

    owner = User.objects.create_user(username="arch_owner", password="x", full_name="Owner")
    org = Organization.objects.create(name="Archive")
    org.owners.add(owner)
    Clinic.objects.create(organization=org, name="Archive")
    return org


def _archive(conninfo, org, *extra) -> str:
    out = StringIO()
    call_command("import_v1", "--source", conninfo, "--into", str(org.pk), "--skip-prescriptions", *extra, stdout=out)
    return out.getvalue()


def test_single_clinic_source_goes_into_the_panel_organization(archive_source, panel_org):
    output = _archive(archive_source, panel_org, "--commit")

    assert Organization.objects.count() == 1
    clinic = panel_org.clinics.get()
    assert Patient.objects.get().clinic == clinic
    assert "owner login arch_owner" in output
    owner = Membership.objects.get(clinic=clinic, role=Membership.Role.OWNER)
    doctor = Membership.objects.get(user__username="doc")
    # History only: old staff stay on the records but cannot sign in.
    assert not doctor.is_active
    assert not doctor.user.is_active
    assert doctor.specialty.name == "Terapevt"
    assert not User.objects.filter(username="boss").exists()
    assert Procedure.objects.get(unit_price=100000).doctor == owner
    assert Procedure.objects.get(unit_price=500000).tooth is None
    assert "treatment_tooth_not_fdi_left_empty" not in output
    assert "v2_debt: 300000\n" in output
    assert Appointment.objects.get().doctor == doctor
    assert not Prescription.objects.exists()
    assert "prescriptions_not_imported: 1" in output
    assert "Archive Patient" not in output


def test_single_clinic_source_needs_into_and_no_clinic(archive_source, panel_org):
    with pytest.raises(CommandError):
        _run(archive_source)
    with pytest.raises(CommandError):
        call_command("import_v1", "--source", archive_source, stdout=StringIO())


def test_importing_twice_into_the_same_organization_is_refused(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    with pytest.raises(CommandError):
        _archive(archive_source, panel_org, "--commit")
    assert Patient.objects.count() == 1


def test_into_needs_a_known_organization(archive_source, panel_org):
    with pytest.raises(CommandError):
        call_command("import_v1", "--source", archive_source, "--into", "not-a-uuid", stdout=StringIO())


# -- merge: a later v1 dump into an organization that already holds an earlier import --


def _merge(conninfo, org, *extra) -> str:
    out = StringIO()
    call_command(
        "import_v1", "--source", conninfo, "--clinic", "2", "--into", str(org.pk), "--merge", *extra, stdout=out
    )
    return out.getvalue()


def _earlier_import(v1_source, panel_org):
    """First import (plain, into the panel org's own clinic) as the November run did."""
    from apps.saas.v1_import import import_clinic

    import_clinic(v1_source, 2, into=str(panel_org.pk), commit=True)


def test_merge_into_an_earlier_import_adds_nothing_twice(v1_source, panel_org):
    _earlier_import(v1_source, panel_org)
    before = {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment, Prescription)}

    output = _merge(v1_source, panel_org, "--commit")

    assert {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment, Prescription)} == before
    assert "patients_already_there: 2" in output
    assert "procedures_already_there" in output
    assert "payments_added_to_old_treatments" not in output


def test_merge_adds_new_rows_and_the_extra_payment(v1_source, panel_org):
    _earlier_import(v1_source, panel_org)
    paid_before = sum(p.amount for p in Payment.objects.all())
    patients_before = Patient.objects.count()
    with connection.cursor() as cur:
        cur.execute("set search_path = v1src")
        cur.execute(
            "insert into authentication_user (id, username, full_name, phone_number, role, is_active, created_at,"
            " clinic_id) values (15, null, 'Patient New', '+998901110005', 'patient', true, now(), 10)"
        )
        cur.execute(
            "insert into clinic_treatment values (7, now(), 80000, 80000, null, %s, null, 11, 15, 1, 'completed', 10)",
            (PAST,),
        )
        # Patient One paid 100000 more on treatment 1 after the first import.
        cur.execute("update clinic_treatment set total_paid = 300000 where id = 1")
        cur.execute("reset search_path")

    output = _merge(v1_source, panel_org, "--commit")

    assert Patient.objects.count() == patients_before + 1

    assert Procedure.objects.filter(unit_price=80000).count() == 1
    assert "payments_added_to_old_treatments: 1" in output
    assert sum(p.amount for p in Payment.objects.all()) == paid_before + 80000 + 100000

    # Repeating the merge is a no-op.
    again = _merge(v1_source, panel_org, "--commit")
    assert Patient.objects.count() == patients_before + 1
    assert "payments_added_to_old_treatments" not in again
    assert sum(p.amount for p in Payment.objects.all()) == paid_before + 80000 + 100000


def test_merge_reuses_hand_entered_staff_services_and_same_person(v1_source, panel_org):
    from apps.catalog.models import Service
    from apps.tenancy.models import Specialty

    clinic = panel_org.clinics.get()
    hand_doctor = User.objects.create_user(username="hand_doc", password=None, full_name="doctor  one")
    Membership.objects.create(user=hand_doctor, clinic=clinic, role=Membership.Role.DOCTOR)
    Service.objects.create(clinic=clinic, name="PLOMBA", price=999)
    Specialty.objects.create(clinic=clinic, name="terapevt")
    hand_patient = Patient.objects.create(clinic=clinic, full_name="Patient One", phone_number="+998901110003")
    same_phone_other_name = Patient.objects.create(
        clinic=clinic, full_name="Someone Else", phone_number="+998901110004"
    )

    output = _merge(v1_source, panel_org, "--commit")

    assert Membership.objects.filter(clinic=clinic, role=Membership.Role.DOCTOR).count() == 1
    assert Service.objects.filter(clinic=clinic, name__iexact="plomba").count() == 1
    assert Specialty.objects.filter(clinic=clinic, name__iexact="terapevt").count() == 1
    assert Procedure.objects.filter(patient=hand_patient).exists()
    assert not Procedure.objects.filter(patient=same_phone_other_name).exists()
    # Patient Two shares a phone with a different name: kept apart, and reported.
    assert Patient.objects.filter(full_name="Patient Two").exists()
    assert "patient_phone_shared_different_name_added: 1" in output
    assert "service_price_differs_kept_current: 1" in output


def test_merge_dry_run_saves_nothing_and_needs_into(v1_source, panel_org):
    output = _merge(v1_source, panel_org)
    assert "Dry run" in output
    assert not Patient.objects.exists()
    with pytest.raises(CommandError):
        call_command("import_v1", "--source", v1_source, "--clinic", "2", "--merge", stdout=StringIO())


def test_merge_recognises_the_same_work_under_other_timestamps(v1_source, panel_org):
    """The same clinic's older database holds the same treatments with different created_at values."""
    _earlier_import(v1_source, panel_org)
    shift = timedelta(days=3)
    for model in (Patient, Procedure, Appointment):
        for row in model.objects.all():
            model.objects.filter(pk=row.pk).update(created_at=row.created_at - shift)
    before = {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment)}

    output = _merge(v1_source, panel_org, "--commit")

    assert {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment)} == before
    assert "procedures_matched_by_content" in output
    assert "appointments_matched_by_time" in output
    assert "payments_added_to_old_treatments" not in output


def test_single_clinic_source_can_be_merged_and_repeated(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    before = {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment)}

    output = _archive(archive_source, panel_org, "--merge", "--commit")

    assert {m.__name__: m.objects.count() for m in (Patient, Procedure, Payment, Appointment)} == before
    assert "patients_already_there: 1" in output


def test_branch_picks_one_of_several_and_unknown_branch_is_refused(v1_source, panel_org):
    from apps.tenancy.models import Clinic

    second = Clinic.objects.create(organization=panel_org, name="Second")
    first = panel_org.clinics.exclude(pk=second.pk).get()
    with pytest.raises(CommandError):
        _merge(v1_source, panel_org)
    with pytest.raises(CommandError):
        _merge(v1_source, panel_org, "--branch", "00000000-0000-0000-0000-000000000000")

    _merge(v1_source, panel_org, "--branch", str(first.pk), "--commit")

    assert Patient.objects.filter(clinic=first).exists()
    assert not Patient.objects.filter(clinic=second).exists()


# -- merging one v2 branch into another (history archive into the live branch) --


def _second_org():
    from apps.tenancy.models import Clinic

    owner = User.objects.create_user(username="live_owner", password="x", full_name="Live Owner")
    org = Organization.objects.create(name="Live")
    org.owners.add(owner)
    return org, Clinic.objects.create(organization=org, name="Live")


def _from_branch(source_clinic, org, *extra) -> str:
    out = StringIO()
    call_command("import_v1", "--from-branch", str(source_clinic.pk), "--into", str(org.pk), *extra, stdout=out)
    return out.getvalue()


def _totals(clinic):
    from django.db.models import Sum

    return (
        Patient.objects.filter(clinic=clinic).count(),
        Procedure.objects.filter(clinic=clinic).count(),
        Appointment.objects.filter(clinic=clinic).count(),
        Procedure.objects.filter(clinic=clinic).aggregate(t=Sum("unit_price"))["t"],
        Payment.objects.filter(clinic=clinic).aggregate(t=Sum("amount"))["t"],
    )


def test_branch_merge_copies_history_with_the_same_money_and_is_repeatable(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    source = panel_org.clinics.get()
    live, live_clinic = _second_org()

    dry = _from_branch(source, live)
    assert "Dry run" in dry
    assert not Patient.objects.filter(clinic=live_clinic).exists()

    _from_branch(source, live, "--commit")
    assert _totals(live_clinic) == _totals(source)

    again = _from_branch(source, live, "--commit")
    assert _totals(live_clinic) == _totals(source)
    assert "patients_already_there" in again


def test_branch_merge_refuses_the_same_branch_and_unknown_ids(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    source = panel_org.clinics.get()
    with pytest.raises(CommandError):
        _from_branch(source, panel_org)
    with pytest.raises(CommandError):
        call_command("import_v1", "--from-branch", "nope", "--into", str(panel_org.pk), stdout=StringIO())
    with pytest.raises(CommandError):
        call_command("import_v1", stdout=StringIO())


def test_branch_merge_keeps_an_overpaid_treatment_overpaid(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    source = panel_org.clinics.get()
    payment = Payment.objects.get(clinic=source, patient__clinic=source, amount=Decimal("100000"))
    Payment.objects.filter(pk=payment.pk).update(amount=payment.amount + Decimal("400000"))
    live, live_clinic = _second_org()

    _from_branch(source, live, "--commit")

    assert _totals(live_clinic) == _totals(source)


def test_branch_merge_carries_a_payment_made_on_a_day_without_work(archive_source, panel_org):
    _archive(archive_source, panel_org, "--commit")
    source = panel_org.clinics.get()
    existing = Payment.objects.filter(clinic=source).first()
    Payment.objects.create(
        clinic=source,
        patient=existing.patient,
        amount=Decimal("77000"),
        method=Payment.Method.CASH,
        paid_at=existing.paid_at - timedelta(days=5),
        received_by=existing.received_by,
    )
    live, live_clinic = _second_org()

    _from_branch(source, live, "--commit")
    assert _totals(live_clinic) == _totals(source)

    again = _from_branch(source, live, "--commit")
    assert _totals(live_clinic) == _totals(source)
    assert "payments_without_treatment_already_there: 1" in again
