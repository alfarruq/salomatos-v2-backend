from django.core.management.base import BaseCommand

from apps.archive.services import erase_expired


class Command(BaseCommand):
    help = "Erases the personal data of patients and procedures that sat in the archive for 30 days."

    def handle(self, *args, **options):
        self.stdout.write(f"Erased {erase_expired()} archived items.")
