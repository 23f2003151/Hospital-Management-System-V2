  
  Mailhog (open mailhog.exe from files and minimise it and open it on the browser from below)
   - Web UI: http://localhost:8025
   - SMTP: localhost:1025



<< Flask Backend
```bash
-  cd backend 
-  python -m venv venv
   .\venv\Scripts\activate
   pip install -r requirements.txt
   python app.py

<< Frontend
-  cd frontend
    npm install
    npm run dev
```
<< Redis
```bash
-   wsl
-   redis-server     or    sudo service redis-server start
-   redis-cli PING ({check status, if you get PONG as a output message then it's working})
-   sudo service redis-server stop

<< Celery
-   cd backend
-   .\venv\Scripts\activate
-   celery -A tasks worker --loglevel=info --pool=solo --queues=celery,emails,reports 
```

<< Celery Beat
```bash
-   cd backend
-   .\venv\Scripts\activate
-   celery -A tasks beat --loglevel=info --schedule=celerybeat-schedule
```



### Environment Variables
```bash
CELERY_BROKER_URL=redis://localhost:6379/0
CELERY_RESULT_BACKEND=redis://localhost:6379/1
SMTP_SERVER=localhost
SMTP_PORT=1025
SENDER_EMAIL=support@gaddiparking.com
```

### Scheduled Tasks (Celery Beat)
- Daily at 9:00 AM - Daily system reminder to active users
- Monthly on 1st at 10:00 AM - Monthly usage report to each user

### Email Tasks
- `send_email` - Send individual emails
- `send_checkout_receipt` - Automatic checkout receipts  

### Reporting Tasks
- `generate_daily_report` - Send daily system reminders to active users
- `generate_monthly_report` - Send personalized monthly usage reports to users

### Export Tasks  
- `generate_user_parking_csv_export` - Generate comprehensive CSV export of user's parking history
- `send_data_export` - Send basic CSV data via email (legacy compatibility)


To add new tasks:

1. Create task function in `tasks.py`:
```python
@celery.task(bind=True)
def my_new_task(self, param1, param2):
    try:
        # Task logic here
        return "Task completed successfully"
    except Exception as exc:
        raise self.retry(exc=exc)
```

2. Import and use in `app.py`:
```python
from tasks import my_new_task

# Queue the task
my_new_task.delay("value1", "value2")
```

3. Add to appropriate queue in `celery_config.py` if needed.