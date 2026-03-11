from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
from zoneinfo import ZoneInfo

db = SQLAlchemy()

IST = ZoneInfo('Asia/Kolkata')

class Users(db.Model):
    """All system users: admin, doctors, and patients share this table."""
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), nullable=False, unique=True)
    email = db.Column(db.String(100), nullable=False, unique=True)
    password_hash = db.Column(db.String, nullable=False)
    fullname = db.Column(db.String(100), nullable=False, default='User')
    contact_no = db.Column(db.String(15), nullable=False, default='N/A')
    # Role: 'admin', 'doctor', 'patient'
    role = db.Column(db.String(10), nullable=False, default='patient')
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    @property
    def is_admin(self):
        return self.role == 'admin'

    @property
    def is_doctor(self):
        return self.role == 'doctor'

    @property
    def is_patient(self):
        return self.role == 'patient'


class Department(db.Model):
    """Medical department / specialization."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    description = db.Column(db.Text, nullable=True)
    # Relationship to doctors
    doctors = db.relationship('Doctor', backref='department_ref', lazy=True)


class Doctor(db.Model):
    """Doctor profile linked to a Users account."""
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True)
    department_id = db.Column(db.Integer, db.ForeignKey('department.id'), nullable=True)
    specialization = db.Column(db.String(100), nullable=False)
    experience_years = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    user = db.relationship('Users', backref=db.backref('doctor_profile', uselist=False))
    appointments = db.relationship('Appointment', backref='doctor', lazy=True)
    availability = db.relationship('DoctorAvailability', backref='doctor', lazy=True)


class DoctorAvailability(db.Model):
    """Doctor's availability slots for the next 7 days."""
    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(db.Integer, db.ForeignKey('doctor.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    start_time = db.Column(db.String(5), nullable=False)   # e.g. "09:00"
    end_time = db.Column(db.String(5), nullable=False)     # e.g. "17:00"
    is_available = db.Column(db.Boolean, default=True)


class Patient(db.Model):
    """Patient profile linked to a Users account."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True)
    date_of_birth = db.Column(db.Date, nullable=True)
    blood_group = db.Column(db.String(5), nullable=True)
    address = db.Column(db.Text, nullable=True)
    medical_history = db.Column(db.Text, nullable=True)
    is_blacklisted = db.Column(db.Boolean, default=False, nullable=False)

    user = db.relationship('Users', backref=db.backref('patient_profile', uselist=False))
    appointments = db.relationship('Appointment', backref='patient', lazy=True)


class Appointment(db.Model):
    """Appointment between a patient and a doctor."""
    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(db.Integer, db.ForeignKey('patient.id'), nullable=False)
    doctor_id = db.Column(db.Integer, db.ForeignKey('doctor.id'), nullable=True)
    date = db.Column(db.Date, nullable=False)
    time = db.Column(db.String(5), nullable=False)  # e.g. "10:30"
    # Status: Booked / Completed / Cancelled
    status = db.Column(db.String(10), nullable=False, default='Booked')
    notes = db.Column(db.Text, nullable=True)
    doctor_name_stored = db.Column(db.String(100), nullable=True)  # Preserved after doctor removal
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(IST))

    treatment = db.relationship('Treatment', backref='appointment', uselist=False)


class Treatment(db.Model):
    """Medical record / treatment record for a completed appointment."""
    id = db.Column(db.Integer, primary_key=True)
    appointment_id = db.Column(db.Integer, db.ForeignKey('appointment.id'), nullable=False, unique=True)
    diagnosis = db.Column(db.Text, nullable=True)
    prescription = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(IST))
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(IST), onupdate=lambda: datetime.now(IST))


class PatientHistory(db.Model):
    """Medical history record for a patient visit."""
    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(db.Integer, db.ForeignKey('patient.id'), nullable=False)
    doctor_id = db.Column(db.Integer, db.ForeignKey('doctor.id'), nullable=True)
    appointment_id = db.Column(db.Integer, db.ForeignKey('appointment.id'), nullable=True)
    visit_no = db.Column(db.Integer, nullable=False, default=1)
    visit_type = db.Column(db.String(50), nullable=True)
    tests_done = db.Column(db.Text, nullable=True)
    diagnosis = db.Column(db.Text, nullable=True)
    prescription = db.Column(db.Text, nullable=True)
    medicines = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(IST))

    patient_ref = db.relationship('Patient', backref='histories', lazy=True)
    doctor_ref = db.relationship('Doctor', backref='histories_added', lazy=True)
    appointment_ref = db.relationship('Appointment', backref='patient_history', uselist=False)