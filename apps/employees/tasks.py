from celery import shared_task

from apps.employees.schedule import remind_due_shifts
from apps.employees.timesheet import close_forgotten_periods

REMIND_SHIFTS_TASK = "employees.remind_shifts"
CLOSE_FORGOTTEN_PERIODS_TASK = "employees.close_forgotten_periods"


@shared_task(name=REMIND_SHIFTS_TASK)
def remind_shifts_task() -> int:
    """Remind employees of their shift the evening before, once each (PQ-066)."""

    return remind_due_shifts()


@shared_task(name=CLOSE_FORGOTTEN_PERIODS_TASK)
def close_forgotten_periods_task() -> list:
    """Remind of a forgotten «Закончить смену», then close it (PQ-066, step 2)."""

    return list(close_forgotten_periods())
