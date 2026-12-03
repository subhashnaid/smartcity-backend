-- =============================================================================
-- SMART CITY DATABASE SCHEMA: MANGALAGIRI-TADEPALLI MUNICIPAL CORPORATION (MTMC)
-- =============================================================================
-- Exact column parity with FastAPI SQLModel definitions (models/*.py).
-- Compatible with PostgreSQL 14+ and Supabase.

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. MTMC Wards Directory (64 Wards with Boundary Geometry & 2025 Baseline)
CREATE TABLE IF NOT EXISTS mtmc_wards (
    ward_no INTEGER PRIMARY KEY,
    ward_id VARCHAR(100) NOT NULL,
    ward_name VARCHAR(100) NOT NULL,
    municipality VARCHAR(50) NOT NULL DEFAULT 'Mangalagiri-Tadepalli',
    district VARCHAR(50) NOT NULL DEFAULT 'Guntur',
    state VARCHAR(50) NOT NULL DEFAULT 'AndhraPradesh',
    ward_area_km2 NUMERIC(8, 4) NOT NULL,
    center_latitude NUMERIC(9, 6) NOT NULL,
    center_longitude NUMERIC(9, 6) NOT NULL,
    boundary_geojson JSONB NOT NULL,
    population_total INTEGER NOT NULL DEFAULT 0,
    households_total INTEGER NOT NULL DEFAULT 0,
    builtup_area_km2 NUMERIC(8, 4) NOT NULL DEFAULT 0.0,
    builtup_percentage NUMERIC(6, 2) NOT NULL DEFAULT 0.0,
    water_connections INTEGER NOT NULL DEFAULT 0,
    water_pipeline_length_km NUMERIC(8, 2) NOT NULL DEFAULT 0.0,
    water_demand_mld NUMERIC(8, 4) NOT NULL DEFAULT 0.0,
    water_supply_mld NUMERIC(8, 4) NOT NULL DEFAULT 0.0,
    sewer_connections INTEGER NOT NULL DEFAULT 0,
    sewer_pipeline_length_km NUMERIC(8, 2) NOT NULL DEFAULT 0.0,
    sewer_demand_mld NUMERIC(8, 4) NOT NULL DEFAULT 0.0,
    drainage_length_km NUMERIC(8, 4) NOT NULL DEFAULT 0.0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_mtmc_wards_ward_id ON mtmc_wards(ward_id);
CREATE INDEX IF NOT EXISTS ix_mtmc_wards_ward_name ON mtmc_wards(ward_name);
CREATE INDEX IF NOT EXISTS ix_mtmc_wards_municipality ON mtmc_wards(municipality);

-- 2. MTMC Ward Civic Yearly History (2017 to 2025)
CREATE TABLE IF NOT EXISTS mtmc_ward_civic_history (
    id SERIAL PRIMARY KEY,
    ward_no INTEGER NOT NULL REFERENCES mtmc_wards(ward_no) ON DELETE CASCADE,
    year INTEGER NOT NULL,
    population_total INTEGER NOT NULL DEFAULT 0,
    households_total INTEGER NOT NULL DEFAULT 0,
    builtup_percentage DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    water_connections INTEGER NOT NULL DEFAULT 0,
    water_demand_mld DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    water_supply_mld DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    sewer_demand_mld DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    drainage_length_km DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    CONSTRAINT uq_ward_civic_history_ward_year UNIQUE (ward_no, year)
);

CREATE INDEX IF NOT EXISTS ix_mtmc_ward_civic_history_ward_no ON mtmc_ward_civic_history(ward_no);
CREATE INDEX IF NOT EXISTS ix_mtmc_ward_civic_history_year ON mtmc_ward_civic_history(year);

-- 3. Users Directory (Synced with Supabase Auth UUID)
CREATE TABLE IF NOT EXISTS users (
    id VARCHAR PRIMARY KEY,
    fullname VARCHAR NOT NULL,
    email VARCHAR UNIQUE NOT NULL,
    role VARCHAR NOT NULL DEFAULT 'operator',
    is_verified BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_users_fullname ON users(fullname);
CREATE INDEX IF NOT EXISTS ix_users_email ON users(email);

-- 4. Audit Logs
CREATE TABLE IF NOT EXISTS logs (
    id SERIAL PRIMARY KEY,
    user_email VARCHAR NOT NULL,
    action VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    timestamp TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_logs_user_email ON logs(user_email);

-- 5. Water Tanks & Daily KPIs
CREATE TABLE IF NOT EXISTS water_tanks (
    device_id VARCHAR PRIMARY KEY,
    id UUID UNIQUE NOT NULL DEFAULT gen_random_uuid(),
    title VARCHAR,
    city VARCHAR NOT NULL DEFAULT 'Mangalagiri-Tadepalli',
    area VARCHAR NOT NULL,
    location JSONB,
    channel_id INTEGER,
    channel_name VARCHAR,
    tank_height DOUBLE PRECISION NOT NULL,
    tank_capacity DOUBLE PRECISION NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'online',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_water_tanks_city ON water_tanks(city);
CREATE INDEX IF NOT EXISTS ix_water_tanks_area ON water_tanks(area);

CREATE TABLE IF NOT EXISTS water_tank_daily_kpis (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES water_tanks(device_id) ON DELETE CASCADE,
    kpi_date DATE NOT NULL,
    fill_level_percent DOUBLE PRECISION NOT NULL,
    is_overflow_incident BOOLEAN NOT NULL DEFAULT FALSE,
    is_leak_incident BOOLEAN NOT NULL DEFAULT FALSE,
    daily_water_consumption_liters DOUBLE PRECISION NOT NULL,
    refill_frequency_per_week INTEGER NOT NULL,
    battery_life_forecast_days DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_water_tank_daily_kpi_device_date UNIQUE (device_id, kpi_date)
);

CREATE INDEX IF NOT EXISTS ix_water_tank_daily_kpis_device_id ON water_tank_daily_kpis(device_id);
CREATE INDEX IF NOT EXISTS ix_water_tank_daily_kpis_kpi_date ON water_tank_daily_kpis(kpi_date);

-- 6. Dustbins, Daily KPIs & Collection Events
CREATE TABLE IF NOT EXISTS dustbins (
    device_id VARCHAR PRIMARY KEY,
    id UUID UNIQUE NOT NULL DEFAULT gen_random_uuid(),
    title VARCHAR,
    city VARCHAR NOT NULL DEFAULT 'Mangalagiri-Tadepalli',
    area VARCHAR NOT NULL,
    location JSONB,
    channel_id INTEGER,
    channel_name VARCHAR,
    bin_height DOUBLE PRECISION NOT NULL,
    fire_alert_threshold_celsius DOUBLE PRECISION NOT NULL DEFAULT 60.0,
    status VARCHAR NOT NULL DEFAULT 'online',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_dustbins_city ON dustbins(city);
CREATE INDEX IF NOT EXISTS ix_dustbins_area ON dustbins(area);

CREATE TABLE IF NOT EXISTS dustbin_daily_kpis (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES dustbins(device_id) ON DELETE CASCADE,
    kpi_date DATE NOT NULL,
    fill_level_percent DOUBLE PRECISION NOT NULL,
    is_overflow_alert BOOLEAN NOT NULL DEFAULT FALSE,
    is_fire_alert BOOLEAN NOT NULL DEFAULT FALSE,
    is_toppled BOOLEAN NOT NULL DEFAULT FALSE,
    collection_frequency_per_week INTEGER NOT NULL,
    avg_full_to_empty_time_hours DOUBLE PRECISION NOT NULL,
    battery_life_forecast_days DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_dustbin_daily_kpi_device_date UNIQUE (device_id, kpi_date)
);

CREATE INDEX IF NOT EXISTS ix_dustbin_daily_kpis_device_id ON dustbin_daily_kpis(device_id);
CREATE INDEX IF NOT EXISTS ix_dustbin_daily_kpis_kpi_date ON dustbin_daily_kpis(kpi_date);

CREATE TABLE IF NOT EXISTS dustbin_collection_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES dustbins(device_id) ON DELETE CASCADE,
    collected_at TIMESTAMPTZ NOT NULL,
    threshold_crossed_at TIMESTAMPTZ,
    was_on_time BOOLEAN NOT NULL,
    overflow_duration_minutes DOUBLE PRECISION,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_dustbin_collection_event_device_time UNIQUE (device_id, collected_at)
);

CREATE INDEX IF NOT EXISTS ix_dustbin_collection_events_device_id ON dustbin_collection_events(device_id);
CREATE INDEX IF NOT EXISTS ix_dustbin_collection_events_collected_at ON dustbin_collection_events(collected_at);

-- 7. Drainages & Daily KPIs
CREATE TABLE IF NOT EXISTS drainages (
    device_id VARCHAR PRIMARY KEY,
    id UUID UNIQUE NOT NULL DEFAULT gen_random_uuid(),
    title VARCHAR,
    city VARCHAR NOT NULL DEFAULT 'Mangalagiri-Tadepalli',
    area VARCHAR NOT NULL,
    location JSONB,
    channel_id INTEGER,
    channel_name VARCHAR,
    drain_height DOUBLE PRECISION NOT NULL,
    critical_level_percent DOUBLE PRECISION NOT NULL DEFAULT 90.0,
    status VARCHAR NOT NULL DEFAULT 'online',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_drainages_city ON drainages(city);
CREATE INDEX IF NOT EXISTS ix_drainages_area ON drainages(area);

CREATE TABLE IF NOT EXISTS drainage_daily_kpis (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES drainages(device_id) ON DELETE CASCADE,
    kpi_date DATE NOT NULL,
    water_level_percent DOUBLE PRECISION NOT NULL,
    is_critical_breach BOOLEAN NOT NULL DEFAULT FALSE,
    is_flood_warning BOOLEAN NOT NULL DEFAULT FALSE,
    rate_of_rise_percent_per_min DOUBLE PRECISION NOT NULL,
    is_blockage_detected BOOLEAN NOT NULL DEFAULT FALSE,
    battery_life_forecast_days DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_drainage_daily_kpi_device_date UNIQUE (device_id, kpi_date)
);

CREATE INDEX IF NOT EXISTS ix_drainage_daily_kpis_device_id ON drainage_daily_kpis(device_id);
CREATE INDEX IF NOT EXISTS ix_drainage_daily_kpis_kpi_date ON drainage_daily_kpis(kpi_date);

CREATE TABLE IF NOT EXISTS drain_inspections (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES drainages(device_id) ON DELETE CASCADE,
    inspector_name VARCHAR NOT NULL,
    inspected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    silt_level VARCHAR NOT NULL DEFAULT 'none',
    silt_depth_cm DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    solid_waste_level VARCHAR NOT NULL DEFAULT 'none',
    blockage_observed BOOLEAN NOT NULL DEFAULT FALSE,
    blockage_location VARCHAR,
    observed_condition VARCHAR NOT NULL DEFAULT 'Normal',
    maintenance_status VARCHAR NOT NULL DEFAULT 'none',
    cleaning_performed BOOLEAN NOT NULL DEFAULT FALSE,
    cleaned_at TIMESTAMPTZ,
    cleaned_by VARCHAR,
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_drain_inspections_device_id ON drain_inspections(device_id);
CREATE INDEX IF NOT EXISTS ix_drain_inspections_inspected_at ON drain_inspections(inspected_at DESC);
CREATE INDEX IF NOT EXISTS ix_drain_inspections_observed_condition ON drain_inspections(observed_condition);
CREATE INDEX IF NOT EXISTS ix_drain_inspections_maintenance_status ON drain_inspections(maintenance_status);

CREATE TABLE IF NOT EXISTS drain_condition_alerts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES drainages(device_id) ON DELETE CASCADE,
    alert_type VARCHAR NOT NULL,
    severity VARCHAR NOT NULL DEFAULT 'Warning',
    title VARCHAR NOT NULL,
    description TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    acknowledged_at TIMESTAMPTZ,
    acknowledged_by VARCHAR,
    resolved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_drain_condition_alerts_device_id ON drain_condition_alerts(device_id);
CREATE INDEX IF NOT EXISTS ix_drain_condition_alerts_is_active ON drain_condition_alerts(is_active);
CREATE INDEX IF NOT EXISTS ix_drain_condition_alerts_severity ON drain_condition_alerts(severity);
CREATE INDEX IF NOT EXISTS ix_drain_condition_alerts_created_at ON drain_condition_alerts(created_at DESC);

-- 8. Smart Parking Slots, Payments, Bookings & Daily KPIs
CREATE TABLE IF NOT EXISTS parking_slots (
    device_id VARCHAR PRIMARY KEY,
    id UUID UNIQUE NOT NULL DEFAULT gen_random_uuid(),
    title VARCHAR,
    city VARCHAR NOT NULL DEFAULT 'Mangalagiri-Tadepalli',
    area VARCHAR NOT NULL,
    zone VARCHAR NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'online',
    booking_status VARCHAR NOT NULL DEFAULT 'available',
    location JSONB,
    channel_id INTEGER,
    channel_name VARCHAR,
    parking_tariff_per_hour DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS ix_parking_slots_city ON parking_slots(city);
CREATE INDEX IF NOT EXISTS ix_parking_slots_area ON parking_slots(area);
CREATE INDEX IF NOT EXISTS ix_parking_slots_zone ON parking_slots(zone);
CREATE INDEX IF NOT EXISTS ix_parking_slots_booking_status ON parking_slots(booking_status);

CREATE TABLE IF NOT EXISTS parking_payments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pay_id VARCHAR,
    ord_id VARCHAR UNIQUE NOT NULL,
    amount DOUBLE PRECISION NOT NULL,
    country_code VARCHAR NOT NULL DEFAULT 'IN',
    currency VARCHAR NOT NULL DEFAULT 'INR',
    device_id VARCHAR NOT NULL REFERENCES parking_slots(device_id),
    city VARCHAR NOT NULL,
    area VARCHAR NOT NULL,
    zone VARCHAR NOT NULL,
    booking_date DATE NOT NULL,
    from_time TIME NOT NULL,
    to_time TIME NOT NULL,
    vehicle_number VARCHAR NOT NULL,
    user_id VARCHAR NOT NULL REFERENCES users(id),
    status VARCHAR NOT NULL DEFAULT 'created',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_parking_payments_pay_id ON parking_payments(pay_id);
CREATE INDEX IF NOT EXISTS ix_parking_payments_device_id ON parking_payments(device_id);
CREATE INDEX IF NOT EXISTS ix_parking_payments_user_id ON parking_payments(user_id);
CREATE INDEX IF NOT EXISTS ix_parking_payments_status ON parking_payments(status);

CREATE TABLE IF NOT EXISTS parking_bookings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES parking_slots(device_id),
    user_id VARCHAR NOT NULL REFERENCES users(id),
    payment_id UUID NOT NULL REFERENCES parking_payments(id),
    city VARCHAR NOT NULL,
    area VARCHAR NOT NULL,
    zone VARCHAR NOT NULL,
    customer_name VARCHAR NOT NULL,
    customer_email VARCHAR NOT NULL,
    customer_phone VARCHAR NOT NULL,
    vehicle_number VARCHAR NOT NULL,
    booking_date DATE NOT NULL,
    from_time TIME NOT NULL,
    to_time TIME NOT NULL,
    rate_per_hour DOUBLE PRECISION NOT NULL,
    total_amount DOUBLE PRECISION NOT NULL,
    status VARCHAR NOT NULL DEFAULT 'confirmed',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_parking_bookings_device_id ON parking_bookings(device_id);
CREATE INDEX IF NOT EXISTS ix_parking_bookings_user_id ON parking_bookings(user_id);
CREATE INDEX IF NOT EXISTS ix_parking_bookings_payment_id ON parking_bookings(payment_id);
CREATE INDEX IF NOT EXISTS ix_parking_bookings_zone ON parking_bookings(zone);
CREATE INDEX IF NOT EXISTS ix_parking_bookings_booking_date ON parking_bookings(booking_date);
CREATE INDEX IF NOT EXISTS ix_parking_bookings_status ON parking_bookings(status);

CREATE TABLE IF NOT EXISTS parking_daily_kpis (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    device_id VARCHAR NOT NULL REFERENCES parking_slots(device_id) ON DELETE CASCADE,
    kpi_date DATE NOT NULL,
    is_occupied BOOLEAN NOT NULL DEFAULT FALSE,
    occupancy_percent DOUBLE PRECISION NOT NULL,
    avg_dwell_time_minutes DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    turnover_rate_per_day DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_parking_daily_kpi_device_date UNIQUE (device_id, kpi_date)
);

CREATE INDEX IF NOT EXISTS ix_parking_daily_kpis_device_id ON parking_daily_kpis(device_id);
CREATE INDEX IF NOT EXISTS ix_parking_daily_kpis_kpi_date ON parking_daily_kpis(kpi_date);
