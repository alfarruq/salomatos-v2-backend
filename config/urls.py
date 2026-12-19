from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from apps.accounts import views as accounts
from apps.archive.views import ArchivedPatientViewSet, ArchivedProcedureViewSet
from apps.audit.views import AuditLogViewSet
from apps.billing.views import PatientBalanceViewSet, PaymentViewSet
from apps.bot.views import MyBotAccessViewSet
from apps.catalog.views import ServiceCategoryViewSet, ServiceViewSet
from apps.clinical.views import PrescriptionViewSet
from apps.dental.views import ProcedureViewSet, ToothRecordViewSet, TreatmentPlanViewSet
from apps.finance.views import (
    CompensationViewSet,
    EarningsViewSet,
    ExpenseViewSet,
    PayrollViewSet,
    RecurringExpenseViewSet,
    ReportViewSet,
)
from apps.imaging.views import AttachmentViewSet
from apps.patients.views import PatientViewSet
from apps.scheduling.views import AppointmentViewSet, ChairViewSet
from apps.tenancy.branches import BranchViewSet
from apps.tenancy.views import CurrentClinicView, SpecialtyViewSet, StaffViewSet
from apps.voice.views import VoiceViewSet

admin.site.site_header = "SalomatOS Admin"

router = DefaultRouter()
router.include_root_view = False
router.register("branches", BranchViewSet, basename="branch")
router.register("specialties", SpecialtyViewSet, basename="specialty")
router.register("staff", StaffViewSet, basename="staff")
router.register("patients", PatientViewSet, basename="patient")
router.register("service-categories", ServiceCategoryViewSet, basename="service-category")
router.register("services", ServiceViewSet, basename="service")
router.register("chairs", ChairViewSet, basename="chair")
router.register("appointments", AppointmentViewSet, basename="appointment")
router.register("prescriptions", PrescriptionViewSet, basename="prescription")
router.register("attachments", AttachmentViewSet, basename="attachment")
router.register("tooth-records", ToothRecordViewSet, basename="tooth-record")
router.register("treatment-plans", TreatmentPlanViewSet, basename="treatment-plan")
router.register("procedures", ProcedureViewSet, basename="procedure")
router.register("payments", PaymentViewSet, basename="payment")
router.register("balances", PatientBalanceViewSet, basename="balance")
router.register("expenses", ExpenseViewSet, basename="expense")
router.register("recurring-expenses", RecurringExpenseViewSet, basename="recurring-expense")
router.register("compensations", CompensationViewSet, basename="compensation")
router.register("archive/patients", ArchivedPatientViewSet, basename="archived-patient")
router.register("archive/procedures", ArchivedProcedureViewSet, basename="archived-procedure")
router.register("audit-logs", AuditLogViewSet, basename="audit-log")
router.register("voice", VoiceViewSet, basename="voice")

api_v1 = [
    path("auth/login/", accounts.LoginView.as_view(), name="login"),
    path("auth/refresh/", accounts.RefreshView.as_view(), name="refresh"),
    path("auth/logout/", accounts.LogoutView.as_view(), name="logout"),
    path("auth/me/", accounts.MeView.as_view(), name="me"),
    path("auth/change-password/", accounts.ChangePasswordView.as_view(), name="change-password"),
    path("clinic/", CurrentClinicView.as_view(), name="current-clinic"),
    # Routed by hand: these views compute rows, so they have no detail route.
    path("payroll/", PayrollViewSet.as_view({"get": "list"}), name="payroll-list"),
    path("payroll/pay/", PayrollViewSet.as_view({"post": "pay"}), name="payroll-pay"),
    path("reports/finance/", ReportViewSet.as_view({"get": "finance"}), name="report-finance"),
    path("me/earnings/", EarningsViewSet.as_view({"get": "earnings"}), name="my-earnings"),
    path("me/bot-access/", MyBotAccessViewSet.as_view({"get": "bot_access"}), name="my-bot-access"),
    path("reports/statistics/", ReportViewSet.as_view({"get": "statistics"}), name="report-statistics"),
    *router.urls,
]

# No media/ route on purpose: uploaded files hold PHI and are only reachable
# through the authenticated download endpoints.
urlpatterns = [
    # Configurable so a deployment can move the operator login off the guessable path.
    path(settings.ADMIN_URL, admin.site.urls),
    path("api/v1/", include(api_v1)),
    # The vendor's panel: a separate site with its own login; it never reads patient rows.
    path("api/platform/v1/", include("apps.saas.urls")),
]

# The schema maps every endpoint and field; it is a development aid, not a public page.
if settings.DEBUG:
    urlpatterns += [
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
        path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="docs"),
    ]
