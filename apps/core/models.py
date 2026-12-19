import uuid

from django.db import models


class BaseModel(models.Model):
    """UUID primary key and timestamps for every table.

    Sequential ids let anyone who sees one record guess the next, so no table
    exposes an integer key.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["-created_at"]


class LedgerQuerySet(models.QuerySet):
    """Rows that carry money: procedures and payments.

    `live()` is the one definition of "counts": a row counts unless it was voided
    (a mistake) or archived (deleted by staff, owner may restore). Every balance,
    report and statistic goes through it so the two can never drift apart.
    """

    def live(self):
        return self.filter(voided_at__isnull=True, archived_at__isnull=True)
