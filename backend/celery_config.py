"""
Celery configuration for Hospital Management System background tasks.
Module-level `celery` instance so CLI can use: celery -A celery_config.celery worker
"""
from celery import Celery
from celery.schedules import crontab
import os


# --------------- module-level celery instance ---------------
celery = Celery('hms_tasks', include=['tasks'])

celery.conf.update(
    broker_url=os.getenv('CELERY_BROKER_URL', 'redis://localhost:6379/0'),
    result_backend=os.getenv('CELERY_RESULT_BACKEND', 'redis://localhost:6379/1'),
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='Asia/Kolkata',
    enable_utc=True,

    # Production beat schedule
    beat_schedule={
        'expire-past-appointments': {
            'task': 'tasks.expire_past_appointments',
            'schedule': crontab(minute='*'),  # every minute
        },
        'daily-appointment-reminder': {
            'task': 'tasks.send_daily_reminder',
            'schedule': crontab(hour=7, minute=0),   # every day at 07:00 IST
        },
        'monthly-doctor-report': {
            'task': 'tasks.send_monthly_doctor_report',
            'schedule': crontab(day_of_month=1, hour=8, minute=0),  # 1st of month at 08:00
        },
    },
)