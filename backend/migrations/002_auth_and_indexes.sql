CREATE INDEX IF NOT EXISTS idx_slots_doctor_start
    ON slots(doctor, start);

CREATE INDEX IF NOT EXISTS idx_appointments_phone_status
    ON appointments(phone, status);

CREATE INDEX IF NOT EXISTS idx_appointments_owner
    ON appointments(owner_principal)
    WHERE owner_principal IS NOT NULL;
