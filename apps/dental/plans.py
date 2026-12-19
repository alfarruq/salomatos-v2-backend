from apps.dental.models import PlanItem, TreatmentPlan


def close_plan_item(procedure) -> None:
    """A plan item is done only when its work is finished, not when it starts."""
    plan_item = procedure.plan_item
    if plan_item is None:
        return
    plan_item.status = PlanItem.Status.DONE
    plan_item.save(update_fields=["status", "updated_at"])
    plan = plan_item.plan
    if not plan.items.filter(status=PlanItem.Status.PLANNED).exists():
        plan.status = TreatmentPlan.Status.COMPLETED
        plan.save(update_fields=["status", "updated_at"])


def reopen_plan_item(procedure) -> None:
    """The work is undone on paper, so the plan item is open again (the link to it is kept)."""
    if procedure.plan_item_id is None:
        return
    PlanItem.objects.filter(pk=procedure.plan_item_id).update(status=PlanItem.Status.PLANNED)
    TreatmentPlan.objects.filter(items__pk=procedure.plan_item_id, status=TreatmentPlan.Status.COMPLETED).update(
        status=TreatmentPlan.Status.ACCEPTED
    )
