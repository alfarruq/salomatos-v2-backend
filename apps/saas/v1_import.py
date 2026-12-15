"""One-off import of one clinic from the SalomatOS v1 database into v2.

By default a new organization is created. With `into` the rows go into an
organization made beforehand in the platform panel, keeping its owner login.

With `merge` the target already holds an earlier import plus hand-entered rows.
Rows that came from v1 earlier are recognised by the v1 `created_at`, which the
import copies onto every patient, procedure, appointment and prescription, so a
re-run adds only what is new and can be repeated. Specialties, services and
staff are matched by name and reused; nothing in the target is edited or deleted.

A single-clinic source (an older v1 build with no `clinic_clinic` table and no
tenant columns) is read whole; its staff come in as inactive members, so the
records stay attributed to them but nobody can sign in as them.

v1 kept everyone (owner, doctors, patients) in `authentication_user` and pointed
every row's `clinic_id` at the owner's user row, not at `clinic_clinic`. v1 had
no payments table: a treatment carried `total_paid`, so each paid treatment
becomes one cash payment dated like the treatment.

The source is read through its own read-only connection; nothing is written to
v1. Every write happens in one transaction, so a failed run leaves v2 untouched.
Reports hold counts only, never names or phone numbers.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg2
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from psycopg2.extras import RealDictCursor

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.billing.models import Payment
from apps.catalog.models import Service
from apps.clinical.models import Prescription, PrescriptionItem
from apps.core.validators import FDI_TEETH, PHONE_RE
from apps.dental.models import Procedure
from apps.patients.models import Patient
from apps.saas import credentials, passwords
from apps.saas.models import Contract
from apps.scheduling.models import Appointment
from apps.tenancy.models import Clinic, Membership, Organization, Specialty
from apps.tenancy.specialties import ensure_dental_specialty, looks_dental

# v1 stored a booking time only; every slot was half an hour.
APPOINTMENT_LENGTH = timedelta(minutes=30)
# A treatment has a date and no time; midday keeps it on the same day in any report.
DEFAULT_TIME = time(12, 0)
PAYMENT_NOTE = "v1"
# Stand-ins for rows whose patient or service was deleted in v1 (the link became NULL).
DELETED_PATIENT_NAME = "O'chirilgan bemor (v1)"
DELETED_SERVICE_NAME = "O'chirilgan xizmat (v1)"
SMALLINT_MAX = 32767


class V1ImportError(Exception):
    """A problem that stops the import before anything is written."""


class _DryRun(Exception):
    pass


@dataclass
class Report:
    counts: Counter = field(default_factory=Counter)
    issues: Counter = field(default_factory=Counter)
    totals: dict = field(default_factory=dict)
    organization_id: str | None = None
    owner_username: str | None = None
    committed: bool = False


def normalize_phone(value: str | None) -> str:
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 9:
        digits = "998" + digits
    candidate = "+" + digits if digits else ""
    return candidate if PHONE_RE.match(candidate) else ""


def _name_key(value: str | None) -> str:
    return " ".join((value or "").lower().split())


def _take(candidates: list | None, item) -> None:
    if candidates and item in candidates:
        candidates.remove(item)


def _tooth(value) -> int | None:
    return value if value in FDI_TEETH else None


def _meal(value: str) -> str:
    text = (value or "").lower()
    if any(word in text for word in ("before", "oldin", "avval", "до")):
        return PrescriptionItem.MealRelation.BEFORE
    if any(word in text for word in ("after", "keyin", "кейин", "после")):
        return PrescriptionItem.MealRelation.AFTER
    if any(word in text for word in ("with", "vaqtida", "во время")):
        return PrescriptionItem.MealRelation.WITH
    return PrescriptionItem.MealRelation.ANY


def _times_per_day(value: str) -> int:
    match = re.search(r"\d+", value or "")
    return max(1, min(int(match.group()), 24)) if match else 1


def _small(value) -> int:
    return max(0, min(int(value or 0), SMALLINT_MAX))


class _Source:
    def __init__(self, conninfo: str, clinic_id: int):
        self.conn = psycopg2.connect(conninfo, cursor_factory=RealDictCursor)
        self.conn.set_session(readonly=True)
        self.clinic_id = clinic_id

    def close(self):
        self.conn.rollback()
        self.conn.close()

    def rows(self, sql: str, params=None) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params or {})
            return cur.fetchall()

    def load(self) -> dict:
        clinic = self.rows(
            "select id, name, phone_number, address, working_hours, admin_id from clinic_clinic where id = %(id)s",
            {"id": self.clinic_id},
        )
        if not clinic:
            raise V1ImportError(f"v1 clinic {self.clinic_id} not found.")
        clinic = clinic[0]
        if clinic["admin_id"] is None:
            raise V1ImportError(f"v1 clinic {self.clinic_id} has no owner.")
        tenant = {"tenant": clinic["admin_id"]}
        users = self.rows(
            "select id, username, full_name, phone_number, birth_date, address, role, is_active, doctor_id,"
            " doctor_type_id, experience, biography, created_at"
            " from authentication_user where clinic_id = %(tenant)s or id = %(tenant)s",
            tenant,
        )
        patient_ids = [u["id"] for u in users if u["role"] == "patient" and u["id"] != clinic["admin_id"]]
        scope = {**tenant, "patients": patient_ids}
        # A row counts as this clinic's when either its clinic or its patient is.
        owned = "(clinic_id = %(tenant)s or patient_id = any(%(patients)s))"
        return {
            "clinic": clinic,
            "users": users,
            "doctor_types": self.rows(
                "select id, name from authentication_doctortype where clinic_id = %(tenant)s order by id", tenant
            ),
            "treatment_types": self.rows(
                "select id, name, price, doctor_type_id from clinic_treatmenttype where clinic_id = %(tenant)s"
                " order by id",
                tenant,
            ),
            "treatments": self.rows(
                "select id, created_at, total_treatment_cost, total_paid, tooth_number, start_date, notes,"
                f" doctor_id, patient_id, treatment_type_id, status from clinic_treatment where {owned} order by id",
                scope,
            ),
            "appointments": self.rows(
                'select id, created_at, date, "time", notes, status, doctor_id, patient_id, tooth_number,'
                f" treatment_type from calendars_appointment where {owned} order by id",
                scope,
            ),
            "recipes": self.rows(
                f"select id, created_at, notes, doctor_id, patient_id from core_recipe where {owned} order by id",
                scope,
            ),
            "medicines": self.rows(
                "select m.recipe_id, m.name, m.dose, m.type, m.frequency, m.duration, m.meal, m.minutes"
                " from core_medicine m join core_recipe r on r.id = m.recipe_id"
                " where (r.clinic_id = %(tenant)s or r.patient_id = any(%(patients)s)) order by m.id",
                scope,
            ),
            "gallery": self.rows(
                "select count(*) as n from authentication_gallery where clinic_id = %(tenant)s", tenant
            )[0]["n"],
        }


class _SingleClinicSource(_Source):
    """Older v1 build: one clinic per database, so every row belongs to it."""

    def load(self) -> dict:
        users = self.rows(
            "select id, username, full_name, phone_number, birth_date, address, role, is_active, doctor_id,"
            " specialty, experience, biography, created_at from authentication_user order by id"
        )
        # Specialty was free text on the user; give each distinct text an id like v1's doctor types had.
        names = sorted({(u["specialty"] or "").strip() for u in users if u["role"] == "doctor"} - {""})
        type_ids = {name: index for index, name in enumerate(names, start=1)}
        for user in users:
            user["doctor_type_id"] = type_ids.get((user.pop("specialty") or "").strip())
        return {
            "clinic": {"name": None, "phone_number": "", "address": "", "working_hours": None, "admin_id": None},
            "users": users,
            "doctor_types": [{"id": index, "name": name} for name, index in type_ids.items()],
            "treatment_types": self.rows(
                "select id, name, price, null::bigint as doctor_type_id from clinic_treatmenttype order by id"
            ),
            "treatments": self.rows(
                "select id, created_at, total_treatment_cost, total_paid, tooth_number, start_date, notes,"
                " doctor_id, patient_id, treatment_type_id, status from clinic_treatment order by id"
            ),
            "appointments": self.rows(
                'select id, created_at, date, "time", notes, status, doctor_id, patient_id,'
                " null::integer as tooth_number, null::text as treatment_type"
                " from calendars_appointment order by id"
            ),
            "recipes": self.rows("select id, created_at, notes, doctor_id, patient_id from core_recipe order by id"),
            "medicines": self.rows(
                "select recipe_id, name, dose, type, frequency, duration, meal, minutes from core_medicine order by id"
            ),
            "gallery": self.rows("select count(*) as n from authentication_gallery")[0]["n"],
            "single_clinic": True,
        }


def _is_single_clinic(conninfo: str) -> bool:
    source = _Source(conninfo, 0)
    try:
        return source.rows("select to_regclass('clinic_clinic') is null as single")[0]["single"]
    finally:
        source.close()


class Importer:
    def __init__(
        self,
        data: dict,
        *,
        name: str | None,
        username_prefix: str,
        into: Organization | None = None,
        skip_prescriptions: bool = False,
        merge: bool = False,
        branch: str | None = None,
    ):
        self.data = data
        self.branch = branch
        self.into = into
        self.merge = merge
        self.single = data.get("single_clinic", False)
        self.skip_prescriptions = skip_prescriptions
        self.name = name or data["clinic"]["name"] or (into.name if into else None)
        if not self.name and not into:
            raise V1ImportError("This source has no clinic name; pass --name or --into.")
        self.prefix = username_prefix
        self.report = Report()
        self.audit: list[AuditLog] = []
        self._placeholder_patient: Patient | None = None
        self._placeholder_service: Service | None = None

    # -- entry point ---------------------------------------------------------

    def run(self, commit: bool) -> Report:
        self._preflight()
        try:
            with transaction.atomic():
                self._import()
                AuditLog.objects.bulk_create(self.audit)
                if not commit:
                    raise _DryRun
        except _DryRun:
            pass
        self.report.committed = commit
        return self.report

    def _preflight(self):
        if self.into is not None:
            clinics = list(self.into.clinics.all())
            if self.branch is not None:
                clinics = [c for c in clinics if str(c.pk) == self.branch]
                if not clinics:
                    raise V1ImportError("The branch is not part of the target organization.")
            elif len(clinics) != 1:
                raise V1ImportError("The target organization has several branches; pass --branch.")
            if not self.into.owners.exists():
                raise V1ImportError("The target organization has no owner.")
            # A second plain run would double every debt and payment; merge mode recognises its own rows.
            if not self.merge and Patient.objects.filter(clinic=clinics[0]).exists():
                raise V1ImportError("The target branch already has patients; refusing to import twice.")
        elif Organization.objects.filter(name=self.name).exists():
            raise V1ImportError("An organization with this name already exists; pass another --name.")
        if self.merge:
            # Staff are matched by name or given a free login when they are created.
            return
        taken = User.objects.filter(username__in=[self._username(u) for u in self._staff()]).values_list(
            "username", flat=True
        )
        if taken:
            raise V1ImportError(f"Usernames already taken in v2: {', '.join(sorted(taken))}. Use --username-prefix.")

    def _staff(self) -> list[dict]:
        owner_id = self.data["clinic"]["admin_id"]
        if self.single:
            # Admin and superadmin rows have no counterpart here; their work is kept under the owner.
            return [u for u in self.data["users"] if u["role"] == "doctor"]
        return [u for u in self.data["users"] if u["id"] == owner_id or u["role"] in ("doctor", "admin")]

    def _username(self, user: dict) -> str:
        return f"{self.prefix}{user['username'] or f'v1_{user["id"]}'}"

    # -- the import ----------------------------------------------------------

    def _import(self):
        source = self.data["clinic"]
        self.tz = ZoneInfo("Asia/Tashkent")
        if self.into is not None:
            self._use_existing()
        else:
            self._create_organization(source)

        self._specialties()
        self._staff_members(source["admin_id"])
        self._services()
        self._patients()
        self._procedures()
        self._appointments()
        if self.skip_prescriptions:
            self.report.issues["prescriptions_not_imported"] = len(self.data["recipes"])
        else:
            self._prescriptions()
        self.report.issues["gallery_files_not_imported"] = self.data["gallery"]
        for key, value in self.data.get("extra_issues", {}).items():
            self.report.issues[key] += value
        if self.single:
            self.report.issues["admin_rows_mapped_to_owner"] = sum(
                1 for u in self.data["users"] if u["role"] in ("superadmin", "admin")
            )
        else:
            self.report.issues["other_superadmins_skipped"] = sum(
                1 for u in self.data["users"] if u["role"] == "superadmin" and u["id"] != source["admin_id"]
            )

    def _use_existing(self):
        self.clinic = self.into.clinics.get(pk=self.branch) if self.branch else self.into.clinics.get()
        self.owner = (
            Membership.objects.filter(clinic=self.clinic, role=Membership.Role.OWNER, user__in=self.into.owners.all())
            .order_by("created_at")
            .first()
        )
        if self.owner is None:
            raise V1ImportError("The target owner has no membership in its branch.")
        self.report.organization_id = str(self.into.pk)
        self.report.owner_username = self.owner.user.username

    def _create_organization(self, source):
        organization = Organization.objects.create(name=self.name)
        Contract.objects.create(organization=organization)
        owner_row = next((u for u in self.data["users"] if u["id"] == source["admin_id"]), None)
        if owner_row is None:
            raise V1ImportError("The v1 owner row is missing.")
        password = passwords.generate()
        owner = User.objects.create_user(
            username=self._username(owner_row),
            password=password,
            full_name=owner_row["full_name"] or self.name,
            phone_number=normalize_phone(owner_row["phone_number"]),
        )
        # Shown once in the platform panel ("Login va parollar") until the owner gets a new one.
        credentials.issue(owner, password)
        organization.owners.add(owner)
        self.clinic = Clinic.objects.create(
            organization=organization,
            name=self.name,
            phone_number=normalize_phone(source["phone_number"]),
            address=source["address"] or "",
            working_hours=source["working_hours"] or {},
        )
        # The post_save signal on Clinic made the owner a member.
        self.owner = Membership.objects.get(user=owner, clinic=self.clinic)
        self.report.organization_id = str(organization.pk)
        self.report.owner_username = owner.username
        self.report.counts["owner"] = 1

    def _specialties(self):
        self.specialties = {}
        by_name = {}
        existing = {_name_key(s.name): s for s in Specialty.objects.filter(clinic=self.clinic)} if self.merge else {}
        for row in self.data["doctor_types"]:
            key = row["name"].strip()
            if key not in by_name:
                # v1 dentists join the clinic's built-in dental specialty, not a second one.
                if looks_dental(key):
                    by_name[key] = ensure_dental_specialty(self.clinic)
                elif _name_key(key) in existing:
                    by_name[key] = existing[_name_key(key)]
                else:
                    by_name[key] = Specialty.objects.create(clinic=self.clinic, name=key)
            self.specialties[row["id"]] = by_name[key]
        self.report.counts["specialties"] = len(by_name)

    def _staff_members(self, owner_id: int | None):
        self.doctors = {owner_id: self.owner} if owner_id is not None else {}
        known = self._known_staff() if self.merge else {}
        if self.single:
            for row in self.data["users"]:
                if row["role"] in ("superadmin", "admin"):
                    self.doctors[row["id"]] = self.owner
        for row in self._staff():
            if row["id"] == owner_id:
                continue
            match = known.get(_name_key(row["full_name"]))
            if match is not None:
                self.doctors[row["id"]] = match
                self.report.counts["staff_already_there"] += 1
                continue
            # A history-only import must not hand out working logins (or bot logins) to old staff.
            active = row["is_active"] and not self.single
            # No password: the owner sets each one in Boshqaruv before staff sign in.
            user = User.objects.create_user(
                username=self._free_username(row) if self.merge else self._username(row),
                password=None,
                full_name=row["full_name"],
                phone_number=normalize_phone(row["phone_number"]),
                is_active=active,
            )
            role = Membership.Role.DOCTOR if row["role"] == "doctor" else Membership.Role.ADMIN
            membership = Membership.objects.create(
                user=user,
                clinic=self.clinic,
                role=role,
                is_active=active,
                specialty=self.specialties.get(row["doctor_type_id"]),
                experience_years=_small(row["experience"]) if row["experience"] is not None else None,
                biography=row["biography"] or "",
            )
            self.doctors[row["id"]] = membership
            self.report.counts[f"staff_{role}"] += 1

    def _known_staff(self) -> dict[str, Membership]:
        known: dict[str, Membership] = {}
        # Doctors first so a doctor wins over an admin with the same name.
        for membership in Membership.objects.filter(clinic=self.clinic).select_related("user").order_by("-role"):
            known.setdefault(_name_key(membership.user.full_name), membership)
        return known

    def _free_username(self, row: dict) -> str:
        base = self._username(row)
        taken = set(User.objects.filter(username__startswith=base).values_list("username", flat=True))
        username, number = base, 1
        while username in taken:
            number += 1
            username = f"{base}{number}"
        return username

    def _services(self):
        self.services = {}
        self.services_by_name = {}
        existing = {}
        if self.merge:
            for service in Service.objects.filter(clinic=self.clinic).order_by("-is_active"):
                existing.setdefault(_name_key(service.name), service)
        for row in self.data["treatment_types"]:
            service = existing.get(_name_key(row["name"]))
            if service is None:
                service = Service.objects.create(
                    clinic=self.clinic,
                    name=row["name"],
                    price=Decimal(row["price"] or 0),
                    specialty=self.specialties.get(row["doctor_type_id"]),
                )
                self.report.counts["services"] += 1
            else:
                self.report.counts["services_already_there"] += 1
                if service.price != Decimal(row["price"] or 0):
                    self.report.issues["service_price_differs_kept_current"] += 1
            self.services[row["id"]] = service
            self.services_by_name.setdefault(row["name"].strip().lower(), service)

    def _patients(self):
        self.patients = {}
        by_created, by_phone = self._known_patients() if self.merge else ({}, {})
        for row in self.data["users"]:
            if row["role"] != "patient" or row["id"] == self.data["clinic"]["admin_id"]:
                continue
            phone = normalize_phone(row["phone_number"])
            if not phone:
                self.report.issues["patient_phone_invalid"] += 1
            if self.merge:
                found = by_created.get(row["created_at"])
                if found is None and phone:
                    candidate = by_phone.get(phone)
                    if candidate is not None and _name_key(candidate.full_name) == _name_key(row["full_name"]):
                        found = candidate
                    elif candidate is not None:
                        # A shared phone (family) is not proof of the same person.
                        self.report.issues["patient_phone_shared_different_name_added"] += 1
                if found is not None:
                    self.patients[row["id"]] = found
                    self.report.counts["patients_already_there"] += 1
                    continue
            patient = Patient.objects.create(
                clinic=self.clinic,
                full_name=row["full_name"],
                phone_number=phone,
                birth_date=row["birth_date"],
                address=row["address"] or "",
                primary_doctor=self.doctors.get(row["doctor_id"]) if row["doctor_id"] in self.doctors else None,
                registered_at=row["created_at"] or timezone.now(),
            )
            self._keep_created_at(Patient, patient, row["created_at"])
            self.patients[row["id"]] = patient
            self._audit(patient)
            self.report.counts["patients"] += 1

    def _doctor(self, v1_id, kind: str) -> Membership:
        doctor = self.doctors.get(v1_id)
        if doctor is None:
            # The work stays on record under the owner instead of being dropped.
            self.report.issues[f"{kind}_doctor_unknown_assigned_to_owner"] += 1
            return self.owner
        return doctor

    def _local(self, day, at: time = DEFAULT_TIME) -> datetime:
        return datetime.combine(day, at, tzinfo=self.tz)

    def _procedures(self):
        source_cost = source_paid = Decimal(0)
        cost = paid = Decimal(0)
        known = {}
        by_content: dict[tuple, list[Procedure]] = {}
        earlier_paid: Counter = Counter()
        later_paid: Counter = Counter()
        if self.merge:
            existing = list(Procedure.objects.filter(clinic=self.clinic))
            known = {(p.patient_id, p.created_at): p for p in existing}
            # A second v1 database of the same clinic holds the same treatments under other timestamps.
            for procedure in existing:
                if procedure.voided_at is None:
                    by_content.setdefault(self._content_key(procedure), []).append(procedure)
            for payment in Payment.objects.filter(clinic=self.clinic, notes=PAYMENT_NOTE):
                earlier_paid[(payment.patient_id, payment.paid_at)] += payment.amount
        for row in self.data["treatments"]:
            source_cost += row["total_treatment_cost"]
            source_paid += row["total_paid"]
            patient = self.patients.get(row["patient_id"])
            service = self.services.get(row["treatment_type_id"])
            if patient is None and row["patient_id"] is None:
                # v1 nulled the link when a patient was deleted; the money still belongs in the books.
                patient = self._deleted_patient()
                self.report.issues["treatment_patient_deleted_kept_on_placeholder"] += 1
            if patient is None:
                self.report.issues["treatment_patient_elsewhere_skipped"] += 1
                continue
            if service is None:
                service = self._deleted_service()
                self.report.issues["treatment_service_deleted_kept_on_placeholder"] += 1
            # The single-clinic build stored 0 for "no tooth".
            if row["tooth_number"] not in (None, 0) and _tooth(row["tooth_number"]) is None:
                self.report.issues["treatment_tooth_not_fdi_left_empty"] += 1
            doctor = self._doctor(row["doctor_id"], "treatment")
            performed_at = self._local(row["start_date"])
            completed = row["status"] == "completed"
            present = known.get((patient.pk, row["created_at"]))
            if present is not None:
                _take(by_content.get(self._content_key(present)), present)
            elif self.merge:
                candidates = by_content.get(
                    (patient.pk, performed_at.date(), service.pk, Decimal(row["total_treatment_cost"]))
                )
                if candidates:
                    present = candidates.pop(0)
                    self.report.counts["procedures_matched_by_content"] += 1
            if present is not None:
                self.report.counts["procedures_already_there"] += 1
                # Money rows are never edited: a changed price is reported, not rewritten.
                if present.unit_price != Decimal(row["total_treatment_cost"]):
                    self.report.issues["procedure_price_changed_in_v1_kept"] += 1
                if (present.status == Procedure.Status.COMPLETED) != completed:
                    self.report.issues["procedure_status_changed_in_v1_kept"] += 1
                cost += present.unit_price
                later_paid[(patient.pk, performed_at)] += row["total_paid"]
                continue
            procedure = Procedure.objects.create(
                clinic=self.clinic,
                patient=patient,
                doctor=doctor,
                service=service,
                unit_price=Decimal(row["total_treatment_cost"]),
                tooth=_tooth(row["tooth_number"]),
                performed_at=performed_at,
                status=Procedure.Status.COMPLETED if completed else Procedure.Status.IN_PROGRESS,
                completed_at=performed_at if completed else None,
                completed_by=doctor if completed else None,
                notes=row["notes"] or "",
            )
            self._keep_created_at(Procedure, procedure, row["created_at"])
            self._audit(procedure)
            self.report.counts["procedures"] += 1
            cost += procedure.unit_price
            if row["total_paid"] > 0:
                if row["total_paid"] > row["total_treatment_cost"]:
                    self.report.issues["treatment_overpaid"] += 1
                payment = Payment.objects.create(
                    clinic=self.clinic,
                    patient=patient,
                    amount=Decimal(row["total_paid"]),
                    method=Payment.Method.CASH,
                    # v1 kept no payment date; the user chose the treatment's date.
                    paid_at=performed_at,
                    received_by=self.owner,
                    notes=PAYMENT_NOTE,
                )
                self._audit(payment)
                self.report.counts["payments"] += 1
                paid += payment.amount
        # A treatment paid further in v1 since the last import gets the difference as a new payment.
        for (patient_id, paid_at), v1_total in later_paid.items():
            difference = v1_total - earlier_paid[(patient_id, paid_at)]
            if difference < 0:
                self.report.issues["payment_lower_in_v1_kept"] += 1
            elif difference > 0:
                payment = Payment.objects.create(
                    clinic=self.clinic,
                    patient_id=patient_id,
                    amount=difference,
                    method=Payment.Method.CASH,
                    paid_at=paid_at,
                    received_by=self.owner,
                    notes=PAYMENT_NOTE,
                )
                self._audit(payment)
                self.report.counts["payments_added_to_old_treatments"] += 1
                paid += difference
        paid += self._extra_payments()
        self.report.totals = {
            "v1_cost": source_cost,
            "v1_paid": source_paid,
            "v1_debt": source_cost - source_paid,
            "v2_cost": cost,
            "v2_paid": paid,
            "v2_debt": cost - paid,
        }

    def _extra_payments(self) -> Decimal:
        """Payments a branch source holds on days without a treatment (advances)."""
        total = Decimal(0)
        known = (
            {
                (p.patient_id, p.paid_at, p.amount)
                for p in Payment.objects.filter(clinic=self.clinic, voided_at__isnull=True)
            }
            if self.merge
            else set()
        )
        for row in self.data.get("extra_payments", []):
            patient = self.patients.get(row["patient_id"])
            if patient is None:
                self.report.issues["payment_without_patient_skipped"] += 1
                continue
            if (patient.pk, row["paid_at"], row["amount"]) in known:
                self.report.counts["payments_without_treatment_already_there"] += 1
                total += row["amount"]
                continue
            payment = Payment.objects.create(
                clinic=self.clinic,
                patient=patient,
                amount=row["amount"],
                method=Payment.Method.CASH,
                paid_at=row["paid_at"],
                received_by=self.owner,
                notes=PAYMENT_NOTE,
            )
            self._audit(payment)
            self.report.counts["payments_without_treatment"] += 1
            total += payment.amount
        return total

    def _appointments(self):
        now = timezone.now()
        known = {}
        by_start: dict[tuple, list[Appointment]] = {}
        if self.merge:
            existing = list(Appointment.objects.filter(clinic=self.clinic))
            known = {(a.patient_id, a.created_at): a for a in existing}
            for appointment in existing:
                by_start.setdefault((appointment.patient_id, appointment.start_at), []).append(appointment)
        for row in self.data["appointments"]:
            patient = self.patients.get(row["patient_id"])
            if patient is None:
                self.report.issues["appointment_without_patient_skipped"] += 1
                continue
            start = self._local(row["date"], row["time"])
            present = known.get((patient.pk, row["created_at"]))
            if present is not None:
                _take(by_start.get((present.patient_id, present.start_at)), present)
            elif self.merge:
                candidates = by_start.get((patient.pk, start))
                if candidates:
                    present = candidates.pop(0)
                    self.report.counts["appointments_matched_by_time"] += 1
            if present is not None:
                self.report.counts["appointments_already_there"] += 1
                if present.start_at != start:
                    self.report.issues["appointment_moved_in_v1_kept"] += 1
                continue
            end = start + APPOINTMENT_LENGTH
            if end <= now or row["status"] == "completed":
                status = Appointment.Status.COMPLETED
            else:
                status = Appointment.Status.SCHEDULED
            kind = (row["treatment_type"] or "").strip()
            service = self.services_by_name.get(kind.lower()) if kind else None
            notes = [row["notes"] or ""]
            if kind and service is None:
                notes.insert(0, kind)
            if row["tooth_number"]:
                notes.insert(0, f"Tish: {row['tooth_number']}")
            appointment = Appointment.objects.create(
                clinic=self.clinic,
                patient=patient,
                doctor=self._doctor(row["doctor_id"], "appointment"),
                service=service,
                start_at=start,
                end_at=end,
                status=status,
                notes="\n".join(part for part in notes if part),
            )
            self._keep_created_at(Appointment, appointment, row["created_at"])
            self._audit(appointment)
            self.report.counts[f"appointments_{status}"] += 1

    def _prescriptions(self):
        items = {}
        for row in self.data["medicines"]:
            items.setdefault(row["recipe_id"], []).append(row)
        known = (
            {(p.patient_id, p.created_at) for p in Prescription.objects.filter(clinic=self.clinic)}
            if self.merge
            else set()
        )
        for row in self.data["recipes"]:
            patient = self.patients.get(row["patient_id"])
            if patient is None:
                self.report.issues["prescription_without_patient_skipped"] += 1
                continue
            if (patient.pk, row["created_at"]) in known:
                self.report.counts["prescriptions_already_there"] += 1
                continue
            prescription = Prescription.objects.create(
                clinic=self.clinic,
                patient=patient,
                doctor=self._doctor(row["doctor_id"], "prescription"),
                notes=row["notes"] or "",
            )
            self._keep_created_at(Prescription, prescription, row["created_at"])
            self._audit(prescription)
            for item in items.get(row["id"], []):
                instructions = item["frequency"] or ""
                if item["minutes"]:
                    instructions = f"{instructions}, {item['minutes']} min".strip(", ")
                PrescriptionItem.objects.create(
                    prescription=prescription,
                    medicine=item["name"][:255],
                    dose=str(item["dose"]),
                    form=(item["type"] or "")[:64],
                    times_per_day=_times_per_day(item["frequency"]),
                    duration_days=_small(item["duration"]),
                    meal_relation=_meal(item["meal"]),
                    instructions=instructions[:255],
                )
            self.report.counts["prescriptions"] += 1

    # -- helpers -------------------------------------------------------------

    def _content_key(self, procedure: Procedure) -> tuple:
        return (
            procedure.patient_id,
            procedure.performed_at.astimezone(self.tz).date(),
            procedure.service_id,
            procedure.unit_price,
        )

    def _known_patients(self) -> tuple[dict, dict]:
        by_created, by_phone = {}, {}
        for patient in Patient.objects.filter(clinic=self.clinic).order_by("created_at"):
            by_created[patient.created_at] = patient
            if patient.phone_number:
                by_phone.setdefault(patient.phone_number, patient)
        return by_created, by_phone

    def _deleted_patient(self) -> Patient:
        if self._placeholder_patient is None and self.merge:
            self._placeholder_patient = Patient.objects.filter(
                clinic=self.clinic, full_name=DELETED_PATIENT_NAME
            ).first()
        if self._placeholder_patient is None:
            # Archived, so it stays out of every patient list and search.
            self._placeholder_patient = Patient.objects.create(
                clinic=self.clinic, full_name=DELETED_PATIENT_NAME, phone_number="", archived_at=timezone.now()
            )
            self._audit(self._placeholder_patient)
        return self._placeholder_patient

    def _deleted_service(self) -> Service:
        if self._placeholder_service is None and self.merge:
            self._placeholder_service = Service.objects.filter(clinic=self.clinic, name=DELETED_SERVICE_NAME).first()
        if self._placeholder_service is None:
            # Inactive, so nobody can pick it for new work.
            self._placeholder_service = Service.objects.create(
                clinic=self.clinic, name=DELETED_SERVICE_NAME, price=Decimal(0), is_active=False
            )
        return self._placeholder_service

    @staticmethod
    def _keep_created_at(model, obj, created_at):
        # auto_now_add ignores a passed value, so the v1 timestamp is written afterwards.
        if created_at is not None:
            model.objects.filter(pk=obj.pk).update(created_at=created_at)

    def _audit(self, obj):
        self.audit.append(
            AuditLog(
                clinic=self.clinic,
                actor=None,
                action=AuditLog.Action.CREATE,
                target_type=obj._meta.label_lower,
                target_id=obj.pk,
            )
        )


def import_clinic(
    conninfo: str,
    clinic_id: int | None,
    *,
    name=None,
    username_prefix="",
    into=None,
    skip_prescriptions=False,
    merge=False,
    branch=None,
    commit=False,
) -> Report:
    if merge and into is None:
        raise V1ImportError("--merge needs --into.")
    single = _is_single_clinic(conninfo)
    if single and clinic_id is not None:
        raise V1ImportError("This source holds one clinic only; leave out --clinic.")
    if not single and clinic_id is None:
        raise V1ImportError("This source holds several clinics; pass --clinic.")
    if single and into is None:
        raise V1ImportError("A single-clinic source has no owner to copy; pass --into with a panel-made organization.")
    target = None
    if into is not None:
        try:
            target = Organization.objects.filter(pk=into).first()
        except DjangoValidationError:
            target = None
        if target is None:
            raise V1ImportError("Target organization not found.")
    source = _SingleClinicSource(conninfo, 0) if single else _Source(conninfo, clinic_id)
    try:
        data = source.load()
    finally:
        source.close()
    return Importer(
        data,
        name=name,
        username_prefix=username_prefix,
        into=target,
        skip_prescriptions=skip_prescriptions,
        merge=merge,
        branch=branch,
    ).run(commit)


def import_branch(source_branch: str, *, into: str, branch: str | None = None, merge=True, commit=False) -> Report:
    """Merge one branch of another v2 organization (same clinic, earlier period) into `into`."""
    from apps.saas.branch_source import load_branch

    try:
        source = Clinic.objects.filter(pk=source_branch).first()
        target = Organization.objects.filter(pk=into).first()
    except DjangoValidationError:
        source = target = None
    if source is None:
        raise V1ImportError("Source branch not found.")
    if target is None:
        raise V1ImportError("Target organization not found.")
    if source.organization_id == target.pk and (branch is None or str(source.pk) == branch):
        raise V1ImportError("The source branch is the target branch.")
    data = load_branch(source, DELETED_PATIENT_NAME, DELETED_SERVICE_NAME)
    return Importer(
        data, name=None, username_prefix="", into=target, skip_prescriptions=True, merge=merge, branch=branch
    ).run(commit)
