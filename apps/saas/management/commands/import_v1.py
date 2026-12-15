from django.core.management.base import BaseCommand, CommandError

from apps.saas.v1_import import V1ImportError, import_branch, import_clinic


class Command(BaseCommand):
    help = (
        "Imports one v1 clinic into a new v2 organization, or into an existing one with --into. "
        "Dry run unless --commit. "
        "Reads v1 through --source (a libpq connection string to a restored copy of the v1 database)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--source", help='libpq string, e.g. "dbname=salomatos_v1"')
        parser.add_argument(
            "--from-branch",
            help="Instead of --source: id of a branch here to merge into --into (same clinic, earlier data)",
        )
        parser.add_argument("--clinic", type=int, help="clinic_clinic.id in v1; left out for a single-clinic source")
        parser.add_argument("--into", help="Id of an organization made in the platform panel to import into")
        parser.add_argument("--skip-prescriptions", action="store_true", help="Leave v1 prescriptions out")
        parser.add_argument("--branch", help="With --into: id of the branch to fill when the organization has several")
        parser.add_argument(
            "--merge",
            action="store_true",
            help="With --into: add only what an earlier import of the same clinic lacks; safe to repeat",
        )
        parser.add_argument("--name", help="Name of the new organization and branch (default: the v1 name)")
        parser.add_argument("--username-prefix", default="", help="Prepended to every imported staff login")
        parser.add_argument("--commit", action="store_true", help="Write the import; without it nothing is saved")

    def handle(
        self,
        *args,
        source,
        from_branch,
        clinic,
        name,
        username_prefix,
        into,
        skip_prescriptions,
        merge,
        branch,
        commit,
        **options,
    ):
        if bool(source) == bool(from_branch):
            raise CommandError("Pass exactly one of --source and --from-branch.")
        try:
            if from_branch:
                if not into:
                    raise V1ImportError("--from-branch needs --into.")
                report = import_branch(from_branch, into=into, branch=branch, merge=True, commit=commit)
            else:
                report = import_clinic(
                    source,
                    clinic,
                    name=name,
                    username_prefix=username_prefix,
                    into=into,
                    skip_prescriptions=skip_prescriptions,
                    merge=merge,
                    branch=branch,
                    commit=commit,
                )
        except V1ImportError as err:
            raise CommandError(str(err)) from err

        # Counts and ids only: the terminal output must not carry patient data.
        self.stdout.write("Imported:" if report.committed else "Dry run, nothing saved. Would import:")
        for key, value in sorted(report.counts.items()):
            self.stdout.write(f"  {key}: {value}")
        self.stdout.write("Money (UZS):")
        for key, value in report.totals.items():
            self.stdout.write(f"  {key}: {value}")
        issues = {key: value for key, value in report.issues.items() if value}
        if issues:
            self.stdout.write("Check:")
            for key, value in sorted(issues.items()):
                self.stdout.write(f"  {key}: {value}")
        if report.committed:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Organization {report.organization_id}, owner login {report.owner_username}. "
                    "The owner's password is in the platform panel."
                )
            )
