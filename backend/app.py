from __future__ import annotations
import os
import logging
import smtplib
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders

from flask import Flask, request
from flask_cors import CORS
from flask_restful import Resource, Api
from flask_caching import Cache
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

# ──────────────────────────── App bootstrap ────────────────────────────
hms_app = Flask(__name__)
hms_api = Api(hms_app)
CORS(hms_app, supports_credentials=True)

hms_app.config.update(
    SECRET_KEY=os.getenv('SECRET_KEY', 'hms_secret_key_2025'),
    SQLALCHEMY_DATABASE_URI=os.getenv('SQLALCHEMY_DATABASE_URI', 'sqlite:///hospital_management.db'),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    JWT_SECRET_KEY=os.getenv('JWT_SECRET_KEY', 'hms_jwt_key_2025'),
    CACHE_TYPE='RedisCache',
    CACHE_REDIS_URL='redis://localhost:6379/2',
    CACHE_DEFAULT_TIMEOUT=300,
)

from models import db, Users, Department, Doctor, DoctorAvailability, Patient, Appointment, Treatment, PatientHistory

db.init_app(hms_app)
data_cache = Cache(hms_app)
jwt_auth = JWTManager(hms_app)

IST = ZoneInfo('Asia/Kolkata')

@jwt_auth.unauthorized_loader
def handle_missing_token(reason):
    return {'error': 'Missing or invalid authorization token', 'detail': reason}, 401

@jwt_auth.invalid_token_loader
def handle_invalid_token(reason):
    return {'error': 'Invalid token', 'detail': reason}, 422

@jwt_auth.expired_token_loader
def handle_expired_token(jwt_header, jwt_payload):
    return {'error': 'Token has expired'}, 401

# ──────────────────────────── Celery setup ────────────────────────────
try:
    from celery_config import celery as celery_app
    from tasks import send_email, send_appointment_reminder, send_daily_reminder
    CELERY_AVAILABLE = True
except ImportError:
    celery_app = None
    CELERY_AVAILABLE = False
    send_email = None
    send_appointment_reminder = None
    send_daily_reminder = None

# ──────────────────────────── Email config ────────────────────────────
EMAIL_SETTINGS = {
    'server': os.getenv('SMTP_SERVER', 'localhost'),
    'port': int(os.getenv('SMTP_PORT', 1025)),
    'email': os.getenv('SENDER_EMAIL', 'noreply@hospital.com'),
    'password': os.getenv('SENDER_PASSWORD', '')
}

# ──────────────────────────── Helpers ────────────────────────────
class InputValidator:
    @staticmethod
    def check_email(email):
        return bool(email and '@' in email and '.' in email and len(email) <= 100)

    @staticmethod
    def check_password(pw):
        return (6 <= len(pw) <= 20
                and any(c.isdigit() for c in pw)
                and any(c.isalpha() for c in pw)
                and any(c in '!@#$%^&*()_+-=[]{}|;:,.<>?/' for c in pw))


def get_current_user():
    uid = get_jwt_identity()
    return Users.query.get(uid)


def require_role(*roles):
    """Decorator: checks that the JWT user has one of the allowed roles."""
    from functools import wraps
    def decorator(fn):
        @jwt_required()
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user or user.role not in roles:
                return {'error': f'Access restricted to {", ".join(roles)}'}, 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def doctor_dict(doctor):
    u = doctor.user
    dept = doctor.department_ref
    return {
        'id': doctor.id,
        'user_id': u.id,
        'name': u.fullname,
        'username': u.username,
        'email': u.email,
        'contact_no': u.contact_no,
        'specialization': doctor.specialization,
        'experience_years': doctor.experience_years,
        'department_id': doctor.department_id,
        'department_name': dept.name if dept else None,
        'is_active': doctor.is_active,
    }


def appointment_dict(appt):
    doc_name = (appt.doctor.user.fullname if appt.doctor and appt.doctor.user
                else appt.doctor_name_stored or 'N/A')
    pat_name = appt.patient.user.fullname if appt.patient and appt.patient.user else 'N/A'
    spec = appt.doctor.specialization if appt.doctor else 'N/A'
    treatment = None
    if appt.treatment:
        treatment = {
            'diagnosis': appt.treatment.diagnosis,
            'prescription': appt.treatment.prescription,
            'notes': appt.treatment.notes,
        }
    return {
        'id': appt.id,
        'patient_id': appt.patient_id,
        'patient_name': pat_name,
        'doctor_id': appt.doctor_id,
        'doctor_name': doc_name,
        'doctor_specialization': spec,
        'date': appt.date.isoformat() if appt.date else None,
        'time': appt.time,
        'status': appt.status,
        'notes': appt.notes,
        'created_at': appt.created_at.isoformat() if appt.created_at else None,
        'treatment': treatment,
    }


# ──────────────────────────── DB init ────────────────────────────
def setup_database():
    with hms_app.app_context():
        db.create_all()
        _run_migrations()
        _seed_initial_data()


def _run_migrations():
    """Lightweight schema migrations for SQLite (no Alembic)."""
    import sqlite3
    db_path = hms_app.config['SQLALCHEMY_DATABASE_URI'].replace('sqlite:///', '')
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    conn.execute("PRAGMA foreign_keys = OFF")

    # --- Migrate appointment table: make doctor_id nullable + add doctor_name_stored ---
    cursor.execute("PRAGMA table_info(appointment)")
    appt_cols = {row[1]: row for row in cursor.fetchall()}

    needs_rebuild = False
    # Check if doctor_id is NOT NULL (notnull flag is index 3)
    if 'doctor_id' in appt_cols and appt_cols['doctor_id'][3] == 1:
        needs_rebuild = True
    if 'doctor_name_stored' not in appt_cols:
        needs_rebuild = True

    if needs_rebuild:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS appointment_new (
                id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL REFERENCES patient(id),
                doctor_id INTEGER REFERENCES doctor(id),
                date DATE NOT NULL,
                time VARCHAR(5) NOT NULL,
                status VARCHAR(10) NOT NULL DEFAULT 'Booked',
                notes TEXT,
                doctor_name_stored VARCHAR(100),
                created_at DATETIME
            )
        """)
        # Copy existing data
        if 'doctor_name_stored' in appt_cols:
            cursor.execute("INSERT INTO appointment_new SELECT id, patient_id, doctor_id, date, time, status, notes, doctor_name_stored, created_at FROM appointment")
        else:
            cursor.execute("INSERT INTO appointment_new SELECT id, patient_id, doctor_id, date, time, status, notes, NULL, created_at FROM appointment")
        cursor.execute("DROP TABLE appointment")
        cursor.execute("ALTER TABLE appointment_new RENAME TO appointment")

    # --- Migrate patient_history table: make doctor_id nullable ---
    cursor.execute("PRAGMA table_info(patient_history)")
    ph_cols = {row[1]: row for row in cursor.fetchall()}

    if 'doctor_id' in ph_cols and ph_cols['doctor_id'][3] == 1:
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS patient_history_new (
                id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL REFERENCES patient(id),
                doctor_id INTEGER REFERENCES doctor(id),
                appointment_id INTEGER REFERENCES appointment(id),
                visit_no INTEGER NOT NULL DEFAULT 1,
                visit_type VARCHAR(50),
                tests_done TEXT,
                diagnosis TEXT,
                prescription TEXT,
                medicines TEXT,
                created_at DATETIME
            )
        """)
        cursor.execute("INSERT INTO patient_history_new SELECT * FROM patient_history")
        cursor.execute("DROP TABLE patient_history")
        cursor.execute("ALTER TABLE patient_history_new RENAME TO patient_history")

    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    conn.close()


def _seed_initial_data():
    # Admin user
    existing_admin = Users.query.filter_by(role='admin').first()
    if not existing_admin:
        admin = Users(
            username='hmsadmin',
            email='admin@gmail.com',
            fullname='Hospital Admin',
            contact_no='9800000000',
            role='admin',
            password_hash=generate_password_hash(os.getenv('ADMIN_PASSWORD', 'Admin@2025'))
        )
        db.session.add(admin)
    else:
        # Migrate old email to new one if needed
        if existing_admin.email == 'admin@hospital.com':
            existing_admin.email = 'admin@gmail.com'
            existing_admin.password_hash = generate_password_hash(os.getenv('ADMIN_PASSWORD', 'Admin@2025'))

    # Default departments
    default_depts = [
        ('Cardiology', 'Heart and cardiovascular diseases'),
        ('Neurology', 'Brain and nervous system disorders'),
        ('Orthopedics', 'Bone, joint and muscle conditions'),
        ('Pediatrics', 'Medical care for children'),
        ('General Medicine', 'General outpatient medical care'),
        ('Dermatology', 'Skin, hair and nail conditions'),
        ('Gynecology', "Women's reproductive health"),
        ('Oncology', 'Cancer diagnosis and treatment'),
    ]
    for name, desc in default_depts:
        if not Department.query.filter_by(name=name).first():
            db.session.add(Department(name=name, description=desc))

    db.session.commit()


# ════════════════════════════════════════════════════════════════
#  AUTH ENDPOINTS
# ════════════════════════════════════════════════════════════════

class PatientRegistration(Resource):
    """POST /api/register → register a new patient."""
    def post(self):
        data = request.get_json() or {}
        username = (data.get('username') or data.get('name') or '').strip()
        email = (data.get('email') or '').strip()
        password = (data.get('password') or '').strip()
        fullname = (data.get('fullname') or username).strip()
        contact_no = (data.get('contact_no') or data.get('phone') or 'N/A').strip()

        if not all([username, email, password]):
            return {'error': 'username, email and password are required'}, 400
        if not InputValidator.check_email(email):
            return {'error': 'Invalid email address'}, 400
        if not InputValidator.check_password(password):
            return {'error': 'Password needs 6-20 characters with letters, numbers and symbols'}, 400
        if Users.query.filter_by(email=email).first():
            return {'error': 'Email already registered'}, 400
        if Users.query.filter_by(username=username).first():
            return {'error': 'Username already taken'}, 400

        user = Users(
            username=username,
            email=email,
            fullname=fullname,
            contact_no=contact_no,
            role='patient',
            password_hash=generate_password_hash(password)
        )
        db.session.add(user)
        db.session.flush()

        patient = Patient(user_id=user.id)
        db.session.add(patient)
        db.session.commit()

        return {'message': 'Patient account created successfully!'}, 201


class UserLogin(Resource):
    """POST /api/login → returns JWT for admin / doctor / patient."""
    def post(self):
        data = request.get_json() or {}
        email = (data.get('email') or '').strip()
        password = (data.get('password') or '').strip()

        if not email or not password:
            return {'error': 'Email and password are required'}, 400

        user = Users.query.filter_by(email=email).first()
        if not user:
            return {'error': 'Account not found'}, 404

        admin_pw = os.getenv('ADMIN_PASSWORD', 'Admin@2025')
        if user.is_admin:
            ok = check_password_hash(user.password_hash, password) or password == admin_pw
        else:
            ok = check_password_hash(user.password_hash, password)

        if not ok:
            return {'error': 'Invalid credentials'}, 401
            
        if user.is_patient and user.patient_profile and user.patient_profile.is_blacklisted:
            return {'error': 'You have been blacklisted by the administrator.'}, 403

        if not user.is_active:
            return {'error': 'Account has been deactivated'}, 403

        token = create_access_token(
            identity=str(user.id),
            additional_claims={'role': user.role},
            expires_delta=timedelta(days=1)
        )

        profile = {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'fullname': user.fullname,
            'contact_no': user.contact_no,
            'role': user.role,
        }
        # attach doctor_id or patient_id for convenience
        if user.is_doctor and user.doctor_profile:
            profile['doctor_id'] = user.doctor_profile.id
        if user.is_patient and user.patient_profile:
            profile['patient_id'] = user.patient_profile.id

        return {'message': 'Login successful', 'access_token': token, 'user': profile}, 200


class WelcomeEndpoint(Resource):
    def get(self):
        return {'message': 'Welcome to the Hospital Management System API'}, 200


# ════════════════════════════════════════════════════════════════
#  ADMIN ENDPOINTS
# ════════════════════════════════════════════════════════════════

class AdminDashboard(Resource):
    @require_role('admin')
    def get(self):
        total_doctors = Doctor.query.filter_by(is_active=True).count()
        total_patients = Patient.query.count()
        total_appointments = Appointment.query.count()
        upcoming_query = Appointment.query.filter(
            Appointment.status == 'Booked',
            Appointment.date >= date.today()
        ).all()
        
        # Strictly count only future appointments
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        upcoming = 0
        for a in upcoming_query:
            time_str = a.time[:5] if a.time else "00:00"
            date_str = a.date.isoformat() if hasattr(a.date, 'isoformat') else str(a.date)
            if f"{date_str} {time_str}" >= now_str:
                upcoming += 1

        return {
            'total_doctors': total_doctors,
            'total_patients': total_patients,
            'total_appointments': total_appointments,
            'upcoming_appointments': upcoming,
        }, 200


class AdminDoctorList(Resource):
    @require_role('admin')
    @data_cache.cached(timeout=300, query_string=True)
    def get(self):
        doctors = Doctor.query.all()
        return {'doctors': [doctor_dict(d) for d in doctors]}, 200

    @require_role('admin')
    def post(self):
        """Add a new doctor (creates Users + Doctor rows)."""
        data = request.get_json() or {}
        username = (data.get('username') or '').strip()
        email = (data.get('email') or '').strip()
        password = (data.get('password') or 'Doctor@2025').strip()
        fullname = (data.get('fullname') or data.get('name') or '').strip()
        contact_no = (data.get('contact_no') or data.get('phone') or 'N/A').strip()
        specialization = (data.get('specialization') or '').strip()
        department_id = data.get('department_id')
        experience_years = data.get('experience_years', 0)

        if not all([username, email, fullname, specialization]):
            return {'error': 'username, email, fullname and specialization are required'}, 400
        if not InputValidator.check_email(email):
            return {'error': 'Invalid email'}, 400
        if Users.query.filter_by(email=email).first():
            return {'error': 'Email already exists'}, 400
        if Users.query.filter_by(username=username).first():
            return {'error': 'Username already taken'}, 400

        user = Users(
            username=username,
            email=email,
            fullname=fullname,
            contact_no=contact_no,
            role='doctor',
            password_hash=generate_password_hash(password)
        )
        db.session.add(user)
        db.session.flush()

        doctor = Doctor(
            user_id=user.id,
            specialization=specialization,
            department_id=department_id,
            experience_years=int(experience_years)
        )
        db.session.add(doctor)
        db.session.commit()
        data_cache.clear()
        return {'message': 'Doctor added successfully', 'doctor': doctor_dict(doctor)}, 201


class AdminDoctorDetail(Resource):
    @require_role('admin')
    def put(self, doctor_id):
        doctor = Doctor.query.get(doctor_id)
        if not doctor:
            return {'error': 'Doctor not found'}, 404
        data = request.get_json() or {}
        u = doctor.user
        if 'fullname' in data:
            u.fullname = data['fullname'].strip()
        if 'contact_no' in data:
            u.contact_no = data['contact_no'].strip()
        if 'email' in data:
            new_email = data['email'].strip()
            existing = Users.query.filter_by(email=new_email).first()
            if existing and existing.id != u.id:
                return {'error': 'Email already used'}, 400
            u.email = new_email
        if 'specialization' in data:
            doctor.specialization = data['specialization'].strip()
        if 'department_id' in data:
            doctor.department_id = data['department_id']
        if 'experience_years' in data:
            doctor.experience_years = int(data['experience_years'])
        if 'is_active' in data:
            doctor.is_active = bool(data['is_active'])
            u.is_active = bool(data['is_active'])
        db.session.commit()
        data_cache.clear()
        return {'message': 'Doctor updated', 'doctor': doctor_dict(doctor)}, 200

    @require_role('admin')
    def delete(self, doctor_id):
        doctor = Doctor.query.get(doctor_id)
        if not doctor:
            return {'error': 'Doctor not found'}, 404

        # Check for active appointments — only block on Booked/Pending/Upcoming
        active_statuses = ('Booked', 'Pending', 'Upcoming')
        active_count = Appointment.query.filter(
            Appointment.doctor_id == doctor.id,
            Appointment.status.in_(active_statuses)
        ).count()

        if active_count > 0:
            return {
                'error': 'Doctor cannot be removed because there are active appointments assigned to this doctor.'
            }, 409

        try:
            user = doctor.user
            doctor_name = user.fullname if user else 'Unknown'

            # Store doctor name on appointment records for history
            db.session.execute(
                db.text("UPDATE appointment SET doctor_name_stored = :name WHERE doctor_id = :did"),
                {'name': doctor_name, 'did': doctor.id}
            )

            # Nullify doctor FK on appointments so they survive deletion
            db.session.execute(
                db.text("UPDATE appointment SET doctor_id = NULL WHERE doctor_id = :did"),
                {'did': doctor.id}
            )

            # Nullify doctor FK on patient_history records
            db.session.execute(
                db.text("UPDATE patient_history SET doctor_id = NULL WHERE doctor_id = :did"),
                {'did': doctor.id}
            )

            # Remove availability slots
            db.session.execute(
                db.text("DELETE FROM doctor_availability WHERE doctor_id = :did"),
                {'did': doctor.id}
            )

            # Delete doctor and user records
            db.session.delete(doctor)
            if user:
                db.session.delete(user)

            db.session.commit()
            data_cache.clear()
            return {'message': 'Doctor removed successfully'}, 200
        except Exception as e:
            db.session.rollback()
            return {'error': f'Failed to remove doctor: {str(e)}'}, 500


class AdminDoctorAvailabilityResource(Resource):
    @require_role('admin')
    def get(self, doctor_id):
        doctor = Doctor.query.get(doctor_id)
        if not doctor:
            return {'error': 'Doctor not found'}, 404
            
        slots = DoctorAvailability.query.filter(
            DoctorAvailability.doctor_id == doctor.id,
            DoctorAvailability.date >= date.today()
        ).order_by(DoctorAvailability.date).all()
        return {'availability': [{
            'id': s.id, 'date': s.date.isoformat(),
            'start_time': s.start_time, 'end_time': s.end_time,
            'is_available': s.is_available
        } for s in slots]}, 200

    @require_role('admin')
    def post(self, doctor_id):
        doctor = Doctor.query.get(doctor_id)
        if not doctor:
            return {'error': 'Doctor not found'}, 404

        data = request.get_json() or {}
        slots = data.get('slots', [])  # list of {date, start_time, end_time, is_available}

        for slot_data in slots:
            slot_date = slot_data.get('date')
            start_time = slot_data.get('start_time', '09:00')
            end_time = slot_data.get('end_time', '17:00')
            is_available = slot_data.get('is_available', True)

            if not slot_date:
                continue
            try:
                slot_date_obj = date.fromisoformat(slot_date)
            except ValueError:
                continue
                
            existing_slot = DoctorAvailability.query.filter_by(
                doctor_id=doctor.id, date=slot_date_obj
            ).first()
            if existing_slot:
                existing_slot.start_time = start_time
                existing_slot.end_time = end_time
                existing_slot.is_available = is_available
            else:
                new_slot = DoctorAvailability(
                    doctor_id=doctor.id, date=slot_date_obj,
                    start_time=start_time, end_time=end_time,
                    is_available=is_available
                )
                db.session.add(new_slot)
        
        db.session.commit()
        data_cache.clear()
        return {'message': 'Availability updated successfully'}, 200


class AdminPatientList(Resource):
    @require_role('admin')
    def get(self):
        patients = Patient.query.all()
        result = []
        for p in patients:
            u = p.user
            result.append({
                'id': p.id,
                'user_id': u.id,
                'name': u.fullname,
                'username': u.username,
                'email': u.email,
                'contact_no': u.contact_no,
                'blood_group': p.blood_group,
                'is_active': u.is_active,
                'is_blacklisted': p.is_blacklisted,
            })
        return {'patients': result}, 200


class AdminPatientBlacklist(Resource):
    @require_role('admin')
    def post(self, patient_id):
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}, 404
            
        patient.is_blacklisted = True
        patient.user.is_active = False  # Deactivate the user as well
        db.session.commit()
        return {'message': 'Patient has been blacklisted successfully'}, 200


class AdminPatientDetail(Resource):
    @require_role('admin')
    def put(self, patient_id):
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}, 404
        data = request.get_json() or {}
        u = patient.user
        if 'fullname' in data:
            u.fullname = data['fullname']
        if 'contact_no' in data:
            u.contact_no = data['contact_no']
        if 'is_active' in data:
            u.is_active = bool(data['is_active'])
        if 'blood_group' in data:
            patient.blood_group = data['blood_group']
        if 'address' in data:
            patient.address = data['address']
        db.session.commit()
        return {'message': 'Patient updated'}, 200

    @require_role('admin')
    def delete(self, patient_id):
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}, 404
        patient.user.is_active = False
        db.session.commit()
        return {'message': 'Patient deactivated'}, 200


class AdminAppointmentList(Resource):
    @require_role('admin')
    def get(self):
        appts = Appointment.query.order_by(Appointment.date.desc(), Appointment.time.desc()).all()
        return {'appointments': [appointment_dict(a) for a in appts]}, 200


class AdminAppointmentDetail(Resource):
    @require_role('admin')
    def put(self, appointment_id):
        """Admin updates appointment status to Completed or Cancelled."""
        appt = Appointment.query.get(appointment_id)
        if not appt:
            return {'error': 'Appointment not found'}, 404

        data = request.get_json() or {}
        new_status = data.get('status')
        if new_status not in ('Booked', 'Completed', 'Cancelled'):
            return {'error': 'status must be Booked, Completed or Cancelled'}, 400

        appt.status = new_status
        db.session.commit()
        data_cache.clear()
        return {'message': f'Appointment marked as {new_status}', 'appointment': appointment_dict(appt)}, 200


class AdminSearch(Resource):
    @require_role('admin')
    def get(self):
        query = (request.args.get('q') or '').strip()
        search_type = request.args.get('type', 'all')  # 'patient', 'doctor', 'all'
        results = {'doctors': [], 'patients': []}

        if query:
            like = f'%{query}%'

            if search_type in ('doctor', 'all'):
                docs = Doctor.query.join(Users).filter(
                    (Users.fullname.ilike(like)) |
                    (Users.email.ilike(like)) |
                    (Doctor.specialization.ilike(like))
                ).all()
                results['doctors'] = [doctor_dict(d) for d in docs]

            if search_type in ('patient', 'all'):
                pats = Patient.query.join(Users).filter(
                    (Users.fullname.ilike(like)) |
                    (Users.email.ilike(like))
                ).all()
                results['patients'] = [{
                    'id': p.id, 'name': p.user.fullname, 'email': p.user.email,
                    'contact_no': p.user.contact_no, 'blood_group': p.blood_group,
                } for p in pats]

        return results, 200


# ════════════════════════════════════════════════════════════════
#  DOCTOR ENDPOINTS
# ════════════════════════════════════════════════════════════════

class DoctorDashboard(Resource):
    @require_role('doctor')
    def get(self):
        user = get_current_user()
        doctor = user.doctor_profile
        if not doctor:
            return {'error': 'Doctor profile not found'}, 404

        today = date.today()
        week_end = today + timedelta(days=7)

        upcoming_query = Appointment.query.filter(
            Appointment.doctor_id == doctor.id,
            Appointment.status == 'Booked',
            Appointment.date >= today
        ).order_by(Appointment.date, Appointment.time).all()
        
        # Filter strictly >= current_time
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        upcoming = []
        for a in upcoming_query:
            time_str = a.time[:5] if a.time else "00:00"
            date_str = a.date.isoformat() if hasattr(a.date, 'isoformat') else str(a.date)
            if f"{date_str} {time_str}" >= now_str:
                upcoming.append(a)

        # Patients assigned (have at least one appointment)
        patient_ids = {a.patient_id for a in doctor.appointments}
        return {
            'doctor': doctor_dict(doctor),
            'upcoming_appointments': [appointment_dict(a) for a in upcoming],
            'total_patients': len(patient_ids),
        }, 200


class DoctorAppointments(Resource):
    @require_role('doctor')
    def get(self):
        user = get_current_user()
        doctor = user.doctor_profile
        if not doctor:
            return {'error': 'Doctor profile not found'}, 404
        appts = Appointment.query.filter_by(doctor_id=doctor.id).order_by(
            Appointment.date.desc(), Appointment.time.desc()
        ).all()
        return {'appointments': [appointment_dict(a) for a in appts]}, 200


class DoctorAppointmentAction(Resource):
    @require_role('doctor')
    def put(self, appointment_id):
        """Doctor marks appointment as Completed or Cancelled and optionally adds treatment."""
        user = get_current_user()
        doctor = user.doctor_profile
        appt = Appointment.query.get(appointment_id)
        if not appt or appt.doctor_id != doctor.id:
            return {'error': 'Appointment not found'}, 404

        data = request.get_json() or {}
        new_status = data.get('status')
        if new_status not in ('Completed', 'Cancelled'):
            return {'error': 'status must be Completed or Cancelled'}, 400

        appt.status = new_status

        if new_status == 'Completed':
            diagnosis = data.get('diagnosis', '')
            prescription = data.get('prescription', '')
            notes = data.get('notes', '')

            if appt.treatment:
                appt.treatment.diagnosis = diagnosis
                appt.treatment.prescription = prescription
                appt.treatment.notes = notes
                appt.treatment.updated_at = datetime.now(IST)
            else:
                treatment = Treatment(
                    appointment_id=appt.id,
                    diagnosis=diagnosis,
                    prescription=prescription,
                    notes=notes
                )
                db.session.add(treatment)

        db.session.commit()
        data_cache.clear()
        return {'message': f'Appointment marked as {new_status}', 'appointment': appointment_dict(appt)}, 200


class DoctorPatientHistory(Resource):
    @require_role('doctor')
    def get(self, patient_id):
        """Get full appointment + treatment history for a patient."""
        user = get_current_user()
        doctor = user.doctor_profile
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}, 404

        appts = Appointment.query.filter_by(
            doctor_id=doctor.id, patient_id=patient_id
        ).order_by(Appointment.date.desc()).all()

        return {
            'patient': {
                'id': patient.id,
                'name': patient.user.fullname,
                'email': patient.user.email,
                'contact_no': patient.user.contact_no,
                'blood_group': patient.blood_group,
                'medical_history': patient.medical_history,
            },
            'appointments': [appointment_dict(a) for a in appts]
        }, 200


class DoctorAvailabilityResource(Resource):
    @require_role('doctor')
    def get(self):
        user = get_current_user()
        doctor = user.doctor_profile
        if not doctor:
            return {'error': 'Doctor profile not found'}, 404
        slots = DoctorAvailability.query.filter(
            DoctorAvailability.doctor_id == doctor.id,
            DoctorAvailability.date >= date.today()
        ).order_by(DoctorAvailability.date).all()
        return {'availability': [{
            'id': s.id, 'date': s.date.isoformat(),
            'start_time': s.start_time, 'end_time': s.end_time,
            'is_available': s.is_available
        } for s in slots]}, 200

    @require_role('doctor')
    def post(self):
        """Set availability slots for the next 7 days."""
        user = get_current_user()
        doctor = user.doctor_profile
        if not doctor:
            return {'error': 'Doctor profile not found'}, 404

        data = request.get_json() or {}
        slots = data.get('slots', [])  # list of {date, start_time, end_time, is_available}

        for slot_data in slots:
            slot_date = slot_data.get('date')
            start_time = slot_data.get('start_time', '09:00')
            end_time = slot_data.get('end_time', '17:00')
            is_available = slot_data.get('is_available', True)

            if not slot_date:
                continue
            try:
                slot_date_obj = date.fromisoformat(slot_date)
            except ValueError:
                continue

            existing = DoctorAvailability.query.filter_by(
                doctor_id=doctor.id, date=slot_date_obj
            ).first()
            if existing:
                existing.start_time = start_time
                existing.end_time = end_time
                existing.is_available = is_available
            else:
                db.session.add(DoctorAvailability(
                    doctor_id=doctor.id,
                    date=slot_date_obj,
                    start_time=start_time,
                    end_time=end_time,
                    is_available=is_available
                ))

        db.session.commit()
        data_cache.clear()
        return {'message': 'Availability updated successfully'}, 200


# ════════════════════════════════════════════════════════════════
#  PATIENT ENDPOINTS
# ════════════════════════════════════════════════════════════════

class PatientProfile(Resource):
    @jwt_required()
    def get(self):
        user = get_current_user()
        if not user:
            return {'error': 'User not found'}, 404
        profile = {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'fullname': user.fullname,
            'contact_no': user.contact_no,
            'role': user.role,
        }
        if user.is_patient and user.patient_profile:
            p = user.patient_profile
            profile.update({
                'patient_id': p.id,
                'blood_group': p.blood_group,
                'address': p.address,
                'medical_history': p.medical_history,
                'date_of_birth': p.date_of_birth.isoformat() if p.date_of_birth else None,
            })
        return {'profile': profile}, 200

    @jwt_required()
    def put(self):
        user = get_current_user()
        data = request.get_json() or {}
        if 'fullname' in data:
            user.fullname = data['fullname']
        if 'contact_no' in data:
            user.contact_no = data['contact_no']

        if user.is_patient and user.patient_profile:
            p = user.patient_profile
            if 'blood_group' in data:
                p.blood_group = data['blood_group']
            if 'address' in data:
                p.address = data['address']
            if 'medical_history' in data:
                p.medical_history = data['medical_history']
            if 'date_of_birth' in data:
                try:
                    p.date_of_birth = date.fromisoformat(data['date_of_birth'])
                except Exception:
                    pass

        db.session.commit()
        return {'message': 'Profile updated'}, 200


class DoctorSearchForPatient(Resource):
    """Patients can search doctors by specialization / availability."""
    @jwt_required()
    @data_cache.cached(timeout=300, query_string=True)
    def get(self):
        specialization = (request.args.get('specialization') or '').strip()
        dept_id = request.args.get('department_id')
        available_on = request.args.get('date')   # YYYY-MM-DD

        query = Doctor.query.join(Users).filter(Doctor.is_active == True, Users.is_active == True)

        if specialization:
            query = query.filter(Doctor.specialization.ilike(f'%{specialization}%'))
        if dept_id:
            query = query.filter(Doctor.department_id == int(dept_id))

        doctors = query.all()

        result = []
        for d in doctors:
            info = doctor_dict(d)
            if available_on:
                try:
                    avail_date = date.fromisoformat(available_on)
                    slot = DoctorAvailability.query.filter_by(
                        doctor_id=d.id, date=avail_date, is_available=True
                    ).first()
                    info['available_on_date'] = slot is not None
                    info['slot'] = {'start': slot.start_time, 'end': slot.end_time} if slot else None
                except ValueError:
                    pass
            result.append(info)

        return {'doctors': result}, 200


class PatientAppointmentList(Resource):
    @require_role('patient')
    def get(self):
        user = get_current_user()
        patient = user.patient_profile
        if not patient:
            return {'error': 'Patient profile not found'}, 404
        appts = Appointment.query.filter_by(patient_id=patient.id).order_by(
            Appointment.date.desc(), Appointment.time.desc()
        ).all()
        return {'appointments': [appointment_dict(a) for a in appts]}, 200

    @require_role('patient')
    def post(self):
        """Book a new appointment."""
        user = get_current_user()
        patient = user.patient_profile
        if not patient:
            return {'error': 'Patient profile not found'}, 404

        data = request.get_json() or {}
        doctor_id = data.get('doctor_id')
        appt_date = data.get('date')
        appt_time = data.get('time')
        notes = data.get('notes', '')

        if not all([doctor_id, appt_date, appt_time]):
            return {'error': 'doctor_id, date and time are required'}, 400

        doctor = Doctor.query.get(doctor_id)
        if not doctor or not doctor.is_active:
            return {'error': 'Doctor not found or inactive'}, 404

        try:
            appt_date_obj = date.fromisoformat(appt_date)
            # Parse full datetime to check if it's strictly in the past
            time_str = appt_time[:5] # ensure HH:MM format
            appt_datetime = datetime.strptime(f"{appt_date} {time_str}", "%Y-%m-%d %H:%M")
            if appt_datetime < datetime.now():
                return {'error': 'Cannot book an appointment in the past. Please select a future time slot.'}, 400
        except ValueError:
            return {'error': 'Invalid date or time format. Use YYYY-MM-DD and HH:MM'}, 400

        # Check for double booking
        conflict = Appointment.query.filter_by(
            doctor_id=doctor_id,
            date=appt_date_obj,
            time=appt_time,
            status='Booked'
        ).first()
        if conflict:
            return {'error': 'This slot is already booked. Please select another slot.'}, 409

        appt = Appointment(
            patient_id=patient.id,
            doctor_id=doctor_id,
            date=appt_date_obj,
            time=appt_time,
            status='Booked',
            notes=notes
        )
        db.session.add(appt)
        db.session.commit()
        data_cache.clear()

        # Send reminder if Celery available
        if CELERY_AVAILABLE and send_appointment_reminder:
            try:
                send_appointment_reminder.delay(
                    user.email, user.fullname,
                    doctor.user.fullname, appt_date, appt_time
                )
            except Exception:
                pass

        return {'message': 'Appointment booked successfully!', 'appointment': appointment_dict(appt)}, 201


class PatientAppointmentDetail(Resource):
    @require_role('patient')
    def put(self, appointment_id):
        """Reschedule appointment."""
        user = get_current_user()
        patient = user.patient_profile
        appt = Appointment.query.get(appointment_id)
        if not appt or appt.patient_id != patient.id:
            return {'error': 'Appointment not found'}, 404
        if appt.status != 'Booked':
            return {'error': 'Only Booked appointments can be rescheduled'}, 400

        data = request.get_json() or {}
        new_date = data.get('date')
        new_time = data.get('time')

        if not new_date or not new_time:
            return {'error': 'New date and time required'}, 400

        try:
            new_date_obj = date.fromisoformat(new_date)
            time_str = new_time[:5]
            new_datetime = datetime.strptime(f"{new_date} {time_str}", "%Y-%m-%d %H:%M")
            if new_datetime < datetime.now():
                return {'error': 'Cannot book an appointment in the past. Please select a future time slot.'}, 400
        except ValueError:
            return {'error': 'Invalid date or time format'}, 400

        conflict = Appointment.query.filter_by(
            doctor_id=appt.doctor_id, date=new_date_obj, time=new_time, status='Booked'
        ).filter(Appointment.id != appointment_id).first()
        if conflict:
            return {'error': 'Slot already taken'}, 409

        appt.date = new_date_obj
        appt.time = new_time
        db.session.commit()
        data_cache.clear()
        return {'message': 'Appointment rescheduled', 'appointment': appointment_dict(appt)}, 200

    @require_role('patient')
    def delete(self, appointment_id):
        """Cancel appointment."""
        user = get_current_user()
        patient = user.patient_profile
        appt = Appointment.query.get(appointment_id)
        if not appt or appt.patient_id != patient.id:
            return {'error': 'Appointment not found'}, 404
        if appt.status != 'Booked':
            return {'error': 'Only Booked appointments can be cancelled'}, 400

        appt.status = 'Cancelled'
        db.session.commit()
        data_cache.clear()
        return {'message': 'Appointment cancelled'}, 200


# ════════════════════════════════════════════════════════════════
#  DEPARTMENT ENDPOINTS
# ════════════════════════════════════════════════════════════════

class DepartmentList(Resource):
    @data_cache.cached(timeout=300, query_string=True)
    def get(self):
        depts = Department.query.all()
        return {'departments': [{
            'id': d.id,
            'name': d.name,
            'description': d.description,
            'doctor_count': len([doc for doc in d.doctors if doc.is_active])
        } for d in depts]}, 200

    @require_role('admin')
    def post(self):
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        description = (data.get('description') or '').strip()
        if not name:
            return {'error': 'Department name required'}, 400
        if Department.query.filter_by(name=name).first():
            return {'error': 'Department already exists'}, 400
        dept = Department(name=name, description=description)
        db.session.add(dept)
        db.session.commit()
        data_cache.clear()
        return {'message': 'Department created', 'id': dept.id}, 201


class DepartmentDetail(Resource):
    def get(self, dept_id):
        dept = Department.query.get(dept_id)
        if not dept:
            return {'error': 'Department not found'}, 404
        doctors = [doctor_dict(d) for d in dept.doctors if d.is_active]
        return {
            'id': dept.id,
            'name': dept.name,
            'description': dept.description,
            'doctors': doctors
        }, 200

    @require_role('admin')
    def put(self, dept_id):
        dept = Department.query.get(dept_id)
        if not dept:
            return {'error': 'Department not found'}, 404
        data = request.get_json() or {}
        if 'name' in data:
            dept.name = data['name']
        if 'description' in data:
            dept.description = data['description']
        db.session.commit()
        data_cache.clear()
        return {'message': 'Department updated'}, 200


# ════════════════════════════════════════════════════════════════
#  PUBLIC DOCTOR AVAILABILITY (for patients selecting slots)
# ════════════════════════════════════════════════════════════════

class PublicDoctorAvailability(Resource):
    @jwt_required()
    @data_cache.cached(timeout=300, query_string=True)
    def get(self, doctor_id):
        doctor = Doctor.query.get(doctor_id)
        if not doctor:
            return {'error': 'Doctor not found'}, 404

        today = date.today()
        week_end = today + timedelta(days=7)

        # Get the raw availability ranges
        availability_rows = DoctorAvailability.query.filter(
            DoctorAvailability.doctor_id == doctor_id,
            DoctorAvailability.date >= today,
            DoctorAvailability.date <= week_end,
            DoctorAvailability.is_available == True
        ).order_by(DoctorAvailability.date).all()

        # Get all currently booked appointments for this doctor in this timeframe
        booked_appts = Appointment.query.filter(
            Appointment.doctor_id == doctor_id,
            Appointment.date >= today,
            Appointment.date <= week_end,
            Appointment.status == 'Booked' # Only ignore slots that are actively booked
        ).all()
        
        # Build a fast lookup dict: mapped_bookings[date_str] = set(time_strs)
        mapped_bookings = {}
        for appt in booked_appts:
            d_str = appt.date.isoformat()
            if d_str not in mapped_bookings:
                mapped_bookings[d_str] = set()
            mapped_bookings[d_str].add(appt.time[:5]) # Store as 'HH:MM'
            
        result_availability = []
        
        for row in availability_rows:
            d_str = row.date.isoformat()
            start_hour = int(row.start_time.split(':')[0])
            end_hour = int(row.end_time.split(':')[0])
            
            slots_for_day = []
            
            now = datetime.now()
            # Generate 1 hour slots
            for hour in range(start_hour, end_hour):
                time_str = f"{hour:02d}:00"
                
                # Check if slot is in the past
                try:
                    slot_datetime = datetime.strptime(f"{d_str} {time_str}", "%Y-%m-%d %H:%M")
                    if slot_datetime < now:
                        continue # Skip past slots
                except ValueError:
                    pass

                # Check if this specific slot is already booked
                if d_str in mapped_bookings and time_str in mapped_bookings[d_str]:
                    continue # Skip, it's booked
                    
                slots_for_day.append({
                    'time': time_str,
                    'label': f"{time_str} - {hour+1:02d}:00"
                })
                
            if slots_for_day: # Only add days that actually have remaining slots
                result_availability.append({
                    'date': d_str,
                    'slots': slots_for_day
                })

        return {'doctor': doctor_dict(doctor), 'availability': result_availability}, 200


# ════════════════════════════════════════════════════════════════
#  TREATMENT (doctor updates patient history)
# ════════════════════════════════════════════════════════════════

class TreatmentResource(Resource):
    @require_role('doctor')
    def put(self, appointment_id):
        user = get_current_user()
        doctor = user.doctor_profile
        appt = Appointment.query.get(appointment_id)
        if not appt or appt.doctor_id != doctor.id:
            return {'error': 'Appointment not found'}, 404

        data = request.get_json() or {}
        if appt.treatment:
            t = appt.treatment
        else:
            t = Treatment(appointment_id=appt.id)
            db.session.add(t)

        t.diagnosis = data.get('diagnosis', t.diagnosis)
        t.prescription = data.get('prescription', t.prescription)
        t.notes = data.get('notes', t.notes)
        t.updated_at = datetime.now(IST)
        db.session.commit()

        return {'message': 'Treatment record updated', 'treatment': {
            'diagnosis': t.diagnosis,
            'prescription': t.prescription,
            'notes': t.notes,
        }}, 200


# ════════════════════════════════════════════════════════════════
#  PATIENT HISTORY
# ════════════════════════════════════════════════════════════════

class PatientHistoryResource(Resource):
    @jwt_required()
    def get(self, patient_id):
        user = get_current_user()
        if user.is_patient and user.patient_profile.id != patient_id:
            return {'error': 'Access denied'}, 403
            
        patient = Patient.query.get(patient_id)
        if not patient:
            return {'error': 'Patient not found'}, 404
            
        history = PatientHistory.query.filter_by(patient_id=patient_id).order_by(PatientHistory.created_at.desc()).all()
        result = []
        for h in history:
            result.append({
                'id': h.id,
                'patient_id': h.patient_id,
                'doctor_id': h.doctor_id,
                'doctor_name': h.doctor_ref.user.fullname if h.doctor_ref else 'Unknown',
                'appointment_id': h.appointment_id,
                'visit_no': h.visit_no,
                'visit_type': h.visit_type,
                'tests_done': h.tests_done,
                'diagnosis': h.diagnosis,
                'prescription': h.prescription,
                'medicines': h.medicines,
                'created_at': h.created_at.isoformat() if h.created_at else None
            })
            
        return {
            'patient': {
                'id': patient.id,
                'name': patient.user.fullname,
                'email': patient.user.email,
                'blood_group': patient.blood_group
            },
            'history': result
        }, 200

    @require_role('doctor')
    def post(self):
        user = get_current_user()
        doctor = user.doctor_profile
        data = request.get_json() or {}
        
        patient_id = data.get('patient_id')
        if not patient_id:
            return {'error': 'patient_id is required'}, 400
            
        # Calculate visit_no
        last_visit = PatientHistory.query.filter_by(patient_id=patient_id).order_by(PatientHistory.visit_no.desc()).first()
        visit_no = (last_visit.visit_no + 1) if last_visit else 1
        
        h = PatientHistory(
            patient_id=patient_id,
            doctor_id=doctor.id,
            appointment_id=data.get('appointment_id'),
            visit_no=visit_no,
            visit_type=data.get('visit_type'),
            tests_done=data.get('tests_done'),
            diagnosis=data.get('diagnosis'),
            prescription=data.get('prescription'),
            medicines=data.get('medicines')
        )
        db.session.add(h)
        db.session.commit()
        return {'message': 'History added successfully'}, 201


class PatientHistoryDetailResource(Resource):
    @require_role('doctor')
    def put(self, history_id):
        user = get_current_user()
        doctor = user.doctor_profile
        h = PatientHistory.query.get(history_id)
        if not h:
            return {'error': 'History record not found'}, 404
        if h.doctor_id != doctor.id:
            return {'error': 'Can only edit history you created'}, 403
            
        data = request.get_json() or {}
        if 'visit_type' in data: h.visit_type = data['visit_type']
        if 'tests_done' in data: h.tests_done = data['tests_done']
        if 'diagnosis' in data: h.diagnosis = data['diagnosis']
        if 'prescription' in data: h.prescription = data['prescription']
        if 'medicines' in data: h.medicines = data['medicines']
        
        db.session.commit()
        return {'message': 'History updated successfully'}, 200


# ════════════════════════════════════════════════════════════════
#  PATIENT HISTORY EXPORT
# ════════════════════════════════════════════════════════════════

from flask import send_from_directory

class PatientExportTrigger(Resource):
    @jwt_required()
    def post(self, patient_id):
        user = get_current_user()
        if user.is_patient and user.patient_profile.id != patient_id:
            return {'error': 'Access denied'}, 403

        if not CELERY_AVAILABLE:
            return {'error': 'Celery is not configured. Background jobs disabled.'}, 501

        format_type = request.args.get('format', 'csv').lower()
        if format_type == 'pdf':
            from tasks import export_patient_history_pdf_task
            task = export_patient_history_pdf_task.delay(patient_id)
        else:
            from tasks import export_patient_history_csv_task
            task = export_patient_history_csv_task.delay(patient_id)

        return {'message': 'Export job started', 'task_id': task.id}, 202


class PatientExportStatus(Resource):
    @jwt_required()
    def get(self, task_id):
        if not CELERY_AVAILABLE:
            return {'error': 'Celery is not configured'}, 501
            
        from tasks import celery
        task_result = celery.AsyncResult(task_id)

        response = {
            "status": task_result.state
        }

        if task_result.state == 'SUCCESS':
            result_data = task_result.get()
            if isinstance(result_data, dict) and 'filename' in result_data:
                response['filename'] = result_data['filename']
        elif task_result.state == 'FAILURE':
            response['error'] = str(task_result.info)

        return response, 200


class PatientExportDownload(Resource):
    @jwt_required()
    def get(self, filename):
        import os
        # Ensure only safe filenames are passed
        from werkzeug.utils import secure_filename
        safe_filename = secure_filename(filename)
        
        exports_dir = os.path.join(os.path.dirname(__file__), 'exports')
        return send_from_directory(exports_dir, safe_filename, as_attachment=True)


# ════════════════════════════════════════════════════════════════
#  ROUTE REGISTRATION
# ════════════════════════════════════════════════════════════════

hms_api.add_resource(WelcomeEndpoint, '/api/')
hms_api.add_resource(PatientRegistration, '/api/register')
hms_api.add_resource(UserLogin, '/api/login')

# Admin
hms_api.add_resource(AdminDashboard, '/api/admin/dashboard')
hms_api.add_resource(AdminDoctorList, '/api/admin/doctors')
hms_api.add_resource(AdminDoctorDetail, '/api/admin/doctors/<int:doctor_id>')
hms_api.add_resource(AdminDoctorAvailabilityResource, '/api/admin/doctors/<int:doctor_id>/availability')
hms_api.add_resource(AdminPatientList, '/api/admin/patients')
hms_api.add_resource(AdminPatientDetail, '/api/admin/patients/<int:patient_id>')
hms_api.add_resource(AdminPatientBlacklist, '/api/admin/patients/<int:patient_id>/blacklist')
hms_api.add_resource(AdminAppointmentList, '/api/admin/appointments')
hms_api.add_resource(AdminAppointmentDetail, '/api/admin/appointments/<int:appointment_id>')
hms_api.add_resource(AdminSearch, '/api/admin/search')

# Doctor
hms_api.add_resource(DoctorDashboard, '/api/doctor/dashboard')
hms_api.add_resource(DoctorAppointments, '/api/doctor/appointments')
hms_api.add_resource(DoctorAppointmentAction, '/api/doctor/appointments/<int:appointment_id>')
hms_api.add_resource(DoctorPatientHistory, '/api/doctor/patient/<int:patient_id>/history')
hms_api.add_resource(DoctorAvailabilityResource, '/api/doctor/availability')
hms_api.add_resource(TreatmentResource, '/api/doctor/treatment/<int:appointment_id>')

# Patient
hms_api.add_resource(PatientProfile, '/api/patient/profile')
hms_api.add_resource(DoctorSearchForPatient, '/api/patient/doctors/search')
hms_api.add_resource(PatientAppointmentList, '/api/patient/appointments')
hms_api.add_resource(PatientAppointmentDetail, '/api/patient/appointments/<int:appointment_id>')
hms_api.add_resource(PublicDoctorAvailability, '/api/doctors/<int:doctor_id>/availability')

# Departments (public read, admin write)
hms_api.add_resource(DepartmentList, '/api/departments')
hms_api.add_resource(DepartmentDetail, '/api/departments/<int:dept_id>')

# Patient History
hms_api.add_resource(PatientHistoryResource, '/api/history/<int:patient_id>', endpoint='history_get')
hms_api.add_resource(PatientHistoryResource, '/api/history', endpoint='history_post', methods=['POST'])
hms_api.add_resource(PatientHistoryDetailResource, '/api/history/<int:history_id>', endpoint='history_put')

# Exports
hms_api.add_resource(PatientExportTrigger, '/api/history/<int:patient_id>/export', endpoint='history_export')
hms_api.add_resource(PatientExportStatus, '/api/export-status/<task_id>', endpoint='history_export_status')
hms_api.add_resource(PatientExportDownload, '/api/download/exports/<filename>', endpoint='history_export_download')

# ════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ════════════════════════════════════════════════════════════════

if __name__ == '__main__':
    setup_database()
    hms_app.run(debug=True, port=5000)
