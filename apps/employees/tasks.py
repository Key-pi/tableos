from celery import shared_task

from apps.employees.schedule import remind_due_shifts

REMIND_SHIFTS_TASK = "employees.remind_shifts"


@shared_task(name=REMIND_SHIFTS_TASK)
def remind_shifts_task() -> int:
    """Remind employees of their shift the evening before, once each (PQ-066)."""

    return remind_due_shifts()
