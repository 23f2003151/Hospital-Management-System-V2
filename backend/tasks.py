"""
Celery background tasks for the Hospital Management System (HMS)
"""
import smtplib
import os
import csv
import io
import uuid
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from fpdf import FPDF

from celery_config import celery

EXPORTS_DIR = os.path.join(os.path.dirname(__file__), 'exports')
os.makedirs(EXPORTS_DIR, exist_ok=True)

EMAIL_SETTINGS = {
    'server': os.getenv('SMTP_SERVER', 'localhost'),
    'port': int(os.getenv('SMTP_PORT', '1025')),
    'email': os.getenv('SENDER_EMAIL', 'noreply@hospital.com'),
    'password': os.getenv('SENDER_PASSWORD', '')
}

IST = ZoneInfo('Asia/Kolkata')


# ──────────────────────────── Base email helper ────────────────────────────

@celery.task(bind=True, retry_kwargs={'max_retries': 3, 'countdown': 60})
def send_email(self, recipient, subject, text_content, html_content=None, csv_attachment=None, file_name='attachment.csv'):
    """Send an email with optional HTML body or CSV attachment."""
    try:
        msg = MIMEMultipart()
        msg['From'] = EMAIL_SETTINGS['email']
        msg['To'] = recipient
        msg['Subject'] = subject
        msg.attach(MIMEText(html_content or text_content, 'html' if html_content else 'plain'))

        if csv_attachment:
            part = MIMEBase('application', 'octet-stream')
            part.set_payload(csv_attachment.encode('utf-8'))
            encoders.encode_base64(part)
            part.add_header('Content-Disposition', f'attachment; filename="{file_name}"')
            msg.attach(part)

        with smtplib.SMTP(EMAIL_SETTINGS['server'], EMAIL_SETTINGS['port']) as server:
            server.sendmail(EMAIL_SETTINGS['email'], recipient, msg.as_string())
        return f"Email sent to {recipient}"
    except Exception as exc:
        raise self.retry(exc=exc)


# ──────────────────────────── Appointment confirmation ────────────────────────────

@celery.task(bind=True)
def send_appointment_reminder(self, patient_email, patient_name, doctor_name, appt_date, appt_time):
    """Send appointment confirmation / reminder to a patient."""
    subject = "Appointment Confirmation – Hospital Management System"
    html = f"""
    <html><body style="font-family:Arial,sans-serif;color:#333">
    <div style="max-width:600px;margin:auto;padding:20px;border:1px solid #ddd;border-radius:8px">
        <h2 style="color:#2c7be5;text-align:center">🏥 Appointment Confirmed</h2>
        <p>Dear <strong>{patient_name}</strong>,</p>
        <p>Your appointment has been successfully booked.</p>
        <table style="width:100%;border-collapse:collapse;margin:16px 0">
            <tr><td style="padding:8px;background:#f0f4ff"><strong>Doctor</strong></td>
                <td style="padding:8px">Dr. {doctor_name}</td></tr>
            <tr><td style="padding:8px;background:#f0f4ff"><strong>Date</strong></td>
                <td style="padding:8px">{appt_date}</td></tr>
            <tr><td style="padding:8px;background:#f0f4ff"><strong>Time</strong></td>
                <td style="padding:8px">{appt_time}</td></tr>
        </table>
        <p>Please arrive 10 minutes early. To cancel or reschedule, log in to the HMS portal.</p>
        <p style="text-align:center;color:#888;font-size:12px">Hospital Management System</p>
    </div></body></html>
    """
    return send_email.delay(patient_email, subject, '', html)


# ──────────────────────────── Daily Appointment Reminder ────────────────────────────

@celery.task(bind=True)
def send_daily_reminder(self):
    """
    Daily scheduled task: email each patient who has an appointment TODAY.
    """
    try:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from app import hms_app
        from models import db, Users, Patient, Appointment, Doctor

        with hms_app.app_context():
            today = date.today()
            appts = Appointment.query.filter_by(date=today, status='Booked').all()

            sent = 0
            for appt in appts:
                patient_user = appt.patient.user if appt.patient else None
                doctor_user = appt.doctor.user if appt.doctor else None
                if not patient_user or not patient_user.email:
                    continue

                doctor_name = doctor_user.fullname if doctor_user else 'N/A'
                subject = f"Reminder: You have an appointment today – {today.strftime('%d %B %Y')}"
                html = f"""
                <html><body style="font-family:Arial,sans-serif;color:#333">
                <div style="max-width:600px;margin:auto;padding:20px;border:1px solid #ddd;border-radius:8px">
                    <h2 style="color:#2c7be5;text-align:center">🏥 Appointment Reminder</h2>
                    <p>Dear <strong>{patient_user.fullname}</strong>,</p>
                    <p>Reminder: You have an appointment today with <strong>Dr. {doctor_name}</strong> at <strong>{appt.time}</strong>.</p>
                    <table style="width:100%;border-collapse:collapse;margin:16px 0">
                        <tr><td style="padding:8px;background:#f0f4ff"><strong>Doctor</strong></td>
                            <td style="padding:8px">Dr. {doctor_name}</td></tr>
                        <tr><td style="padding:8px;background:#f0f4ff"><strong>Date</strong></td>
                            <td style="padding:8px">{today.strftime('%d %B %Y')}</td></tr>
                        <tr><td style="padding:8px;background:#f0f4ff"><strong>Time</strong></td>
                            <td style="padding:8px">{appt.time}</td></tr>
                    </table>
                    <p>Please arrive 10 minutes early.</p>
                    <p style="text-align:center;color:#888;font-size:12px">Hospital Management System</p>
                </div></body></html>
                """
                try:
                    send_email.delay(patient_user.email, subject, '', html)
                    sent += 1
                except Exception:
                    pass

            return f"Daily reminders sent for {sent} appointments on {today}"
    except Exception as e:
        return f"Daily reminder failed: {e}"


# ──────────────────────────── Monthly Doctor Activity Report ────────────────────────────

@celery.task(bind=True)
def send_monthly_doctor_report(self):
    """
    Monthly scheduled task (1st of month): email each active doctor
    a professional HTML report of their activity in the previous month.
    """
    try:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from app import hms_app
        from models import db, Users, Doctor, Appointment, Treatment

        with hms_app.app_context():
            now = datetime.now(IST)
            # Previous month range
            first_of_this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            last_month_end = first_of_this_month - timedelta(days=1)
            last_month_start = last_month_end.replace(day=1)
            month_label = last_month_start.strftime('%B %Y')

            doctors = Doctor.query.filter_by(is_active=True).all()
            sent = 0

            for doctor in doctors:
                user = doctor.user
                if not user or not user.email:
                    continue

                # Query last month's appointments
                monthly_appts = Appointment.query.filter(
                    Appointment.doctor_id == doctor.id,
                    Appointment.date >= last_month_start.date(),
                    Appointment.date <= last_month_end.date()
                ).all()

                total = len(monthly_appts)
                completed = sum(1 for a in monthly_appts if a.status == 'Completed')
                cancelled = sum(1 for a in monthly_appts if a.status == 'Cancelled')
                booked = sum(1 for a in monthly_appts if a.status == 'Booked')

                # Unique patient count
                unique_patients = len({a.patient_id for a in monthly_appts})

                # Diagnosis summary (aggregate from treatments)
                diagnoses = []
                treatments_list = []
                for a in monthly_appts:
                    if a.treatment:
                        if a.treatment.diagnosis:
                            diagnoses.append(a.treatment.diagnosis)
                        if a.treatment.prescription:
                            treatments_list.append(a.treatment.prescription)

                diagnosis_summary = ', '.join(set(diagnoses)) if diagnoses else 'None recorded'
                treatments_summary = ', '.join(set(treatments_list)) if treatments_list else 'None recorded'

                subject = f"Monthly Activity Report – {month_label} – HMS"
                html = f"""
                <html><body style="font-family:Arial,sans-serif;color:#333">
                <div style="max-width:650px;margin:auto;padding:24px;border:1px solid #ddd;border-radius:8px">
                    <h2 style="color:#2c7be5;text-align:center">🏥 Monthly Activity Report</h2>
                    <p>Dear <strong>Dr. {user.fullname}</strong>,</p>
                    <p>Here is your activity summary for <strong>{month_label}</strong>:</p>

                    <table style="width:100%;border-collapse:collapse;margin:16px 0">
                        <tr><td style="padding:10px;background:#f0f4ff;border:1px solid #e0e0e0"><strong>Total Appointments</strong></td>
                            <td style="padding:10px;border:1px solid #e0e0e0">{total}</td></tr>
                        <tr><td style="padding:10px;background:#f0f4ff;border:1px solid #e0e0e0"><strong>Completed</strong></td>
                            <td style="padding:10px;border:1px solid #e0e0e0">{completed}</td></tr>
                        <tr><td style="padding:10px;background:#f0f4ff;border:1px solid #e0e0e0"><strong>Cancelled</strong></td>
                            <td style="padding:10px;border:1px solid #e0e0e0">{cancelled}</td></tr>
                        <tr><td style="padding:10px;background:#f0f4ff;border:1px solid #e0e0e0"><strong>Booked (Pending)</strong></td>
                            <td style="padding:10px;border:1px solid #e0e0e0">{booked}</td></tr>
                        <tr><td style="padding:10px;background:#f0f4ff;border:1px solid #e0e0e0"><strong>Unique Patients</strong></td>
                            <td style="padding:10px;border:1px solid #e0e0e0">{unique_patients}</td></tr>
                    </table>

                    <h3 style="color:#2c7be5">Diagnosis Summary</h3>
                    <p>{diagnosis_summary}</p>

                    <h3 style="color:#2c7be5">Treatments Provided</h3>
                    <p>{treatments_summary}</p>

                    <hr style="margin:20px 0;border:none;border-top:1px solid #eee">
                    <p style="text-align:center;color:#888;font-size:12px">Hospital Management System – Auto-generated Report</p>
                </div></body></html>
                """
                try:
                    send_email.delay(user.email, subject, '', html)
                    sent += 1
                except Exception:
                    pass

            return f"Monthly doctor reports sent to {sent} doctors for {month_label}"
    except Exception as e:
        return f"Monthly doctor report failed: {e}"


# ──────────────────────────── Expire Past Appointments ────────────────────────────

@celery.task(bind=True)
def expire_past_appointments(self):
    """
    Periodic task to cancel appointments that are in the past but still 'Booked'.
    """
    try:
        import sys
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from app import hms_app
        from models import db, Appointment

        with hms_app.app_context():
            now = datetime.now(IST)
            now_str = now.strftime("%Y-%m-%d %H:%M")
            today = now.date()

            appts = Appointment.query.filter(
                Appointment.status == 'Booked',
                Appointment.date <= today
            ).all()

            expired_count = 0
            for a in appts:
                time_str = a.time[:5] if a.time else "00:00"
                date_str = a.date.isoformat() if hasattr(a.date, 'isoformat') else str(a.date)
                
                if f"{date_str} {time_str}" < now_str:
                    a.status = 'Cancelled'
                    expired_count += 1
            
            if expired_count > 0:
                db.session.commit()
                
            return f"Expired {expired_count} past appointments."
    except Exception as e:
        return f"Expire past appointments failed: {e}"


# ──────────────────────────── CSV Export ────────────────────────────

@celery.task(bind=True)
def export_patient_history_csv_task(self, patient_id):
    """Export a patient's medical history to CSV."""
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from app import hms_app
    from models import PatientHistory, Patient

    with hms_app.app_context():
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}

        histories = PatientHistory.query.filter_by(patient_id=patient_id).order_by(PatientHistory.created_at.desc()).all()

        timestamp = datetime.now(IST).strftime('%Y%m%d%H%M%S')
        filename = f"patient_history_{patient_id}_{timestamp}.csv"
        filepath = os.path.join(EXPORTS_DIR, filename)

        with open(filepath, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow([
                'Patient ID', 'Patient Name', 'Doctor Name', 'Department',
                'Appointment Date', 'Diagnosis', 'Prescription', 'Medicines'
            ])

            for h in histories:
                pat_name = h.patient_ref.user.fullname if h.patient_ref and h.patient_ref.user else 'N/A'
                doc_name = h.doctor_ref.user.fullname if h.doctor_ref and h.doctor_ref.user else 'N/A'
                dept = h.doctor_ref.department_ref.name if h.doctor_ref and h.doctor_ref.department_ref else 'N/A'
                appt_date = h.appointment_ref.date.strftime('%Y-%m-%d') if h.appointment_ref and h.appointment_ref.date else 'N/A'

                writer.writerow([
                    patient_id,
                    pat_name,
                    doc_name,
                    dept,
                    appt_date,
                    h.diagnosis or '',
                    h.prescription or '',
                    h.medicines or ''
                ])

        return {'status': 'completed', 'filename': filename}


# ──────────────────────────── PDF Export ────────────────────────────

@celery.task(bind=True)
def export_patient_history_pdf_task(self, patient_id):
    """Export a patient's medical history to PDF."""
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from app import hms_app
    from models import PatientHistory, Patient

    with hms_app.app_context():
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}

        histories = PatientHistory.query.filter_by(patient_id=patient_id).order_by(PatientHistory.created_at.desc()).all()

        timestamp = datetime.now(IST).strftime('%Y%m%d%H%M%S')
        filename = f"patient_history_{patient_id}_{timestamp}.pdf"
        filepath = os.path.join(EXPORTS_DIR, filename)

        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica", style="B", size=16)
        pat_name = patient.user.fullname if patient.user else f"ID: {patient_id}"
        pdf.cell(200, 10, txt=f"Medical History Report", ln=True, align='C')
        pdf.set_font("Helvetica", size=12)
        pdf.cell(200, 10, txt=f"Patient: {pat_name}", ln=True, align='C')
        pdf.cell(200, 10, txt=f"Generated: {datetime.now(IST).strftime('%Y-%m-%d %H:%M')}", ln=True, align='C')
        pdf.ln(10)

        for h in histories:
            pdf.set_font("Helvetica", style="B", size=12)
            doc_name = h.doctor_ref.user.fullname if h.doctor_ref and h.doctor_ref.user else 'N/A'
            dept = h.doctor_ref.department_ref.name if h.doctor_ref and h.doctor_ref.department_ref else 'N/A'
            appt_date = h.appointment_ref.date.strftime('%Y-%m-%d') if h.appointment_ref and h.appointment_ref.date else 'N/A'

            pdf.cell(0, 10, txt=f"Visit: {h.visit_no} | Date: {appt_date} | Type: {h.visit_type or 'N/A'}", ln=True, border='B')
            pdf.set_font("Helvetica", size=10)
            pdf.cell(0, 6, txt=f"Doctor: Dr. {doc_name} ({dept})", ln=True)
            pdf.multi_cell(0, 6, txt=f"Tests Done: {h.tests_done or 'None'}")
            pdf.multi_cell(0, 6, txt=f"Diagnosis: {h.diagnosis or 'N/A'}")
            pdf.multi_cell(0, 6, txt=f"Prescription: {h.prescription or 'None'}")
            pdf.multi_cell(0, 6, txt=f"Medicines: {h.medicines or 'None'}")
            pdf.ln(5)

        pdf.output(filepath)

        return {'status': 'completed', 'filename': filename}