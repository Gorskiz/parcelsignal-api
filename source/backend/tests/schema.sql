-- Schema-only baseline for local PostgreSQL and tests.
SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: cross_source_datasets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE cross_source_datasets (
    dataset_id text NOT NULL,
    source_id text,
    name text,
    service_url text,
    kind text,
    priority bigint,
    object_id_field text,
    fields_json text,
    source_count bigint,
    fetched_count bigint DEFAULT '0'::bigint,
    last_offset bigint DEFAULT '0'::bigint,
    status text DEFAULT 'planned'::text,
    last_error text,
    first_seen_at text,
    updated_at text,
    completed_at text
);


--
-- Name: cross_source_records; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE cross_source_records (
    dataset_id text NOT NULL,
    record_key text NOT NULL,
    attributes_json text,
    geometry_json text,
    checksum_sha256 text,
    fetched_at text,
    updated_at text
);


--
-- Name: export_jobs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE export_jobs (
    export_job_id text NOT NULL,
    account_email text,
    export_type text,
    source text,
    format text,
    status text,
    records bigint DEFAULT '0'::bigint,
    size_bytes bigint DEFAULT '0'::bigint,
    filename text,
    file_path text,
    error_message text,
    created_at text,
    completed_at text
);


--
-- Name: ingestion_runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE ingestion_runs (
    run_id text NOT NULL,
    mode text,
    source_ids_json text,
    status text DEFAULT 'planned'::text,
    created_at text,
    updated_at text
);


--
-- Name: ingestion_tasks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE ingestion_tasks (
    task_id text NOT NULL,
    run_id text,
    source_id text,
    layer text,
    window_start text,
    window_end text,
    mode text,
    status text DEFAULT 'planned'::text,
    created_at text,
    updated_at text
);


--
-- Name: normalized_permits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE normalized_permits (
    normalized_permit_id text NOT NULL,
    source_id text,
    layer text,
    permit_id text,
    parcel_id text,
    civic_address text,
    municipality text,
    issued_date text,
    permit_type text,
    permit_value bigint,
    status text,
    raw_payload_page_id text,
    normalized_at text,
    created_at text,
    updated_at text
);


--
-- Name: nsprd_spatial_pid_bridge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE nsprd_spatial_pid_bridge (
    pid text NOT NULL,
    aan text DEFAULT ''::text,
    matched_at text
);


--
-- Name: property_intelligence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE property_intelligence (
    aan text,
    pid text,
    civic_address text,
    postal_code text,
    community text,
    municipal_unit text,
    county text,
    province_scope text,
    assessed_value text,
    taxable_assessed_value text,
    hrm_parcel_assessment text,
    pvsc_tax_year text,
    land_acres text,
    land_square_feet text,
    residential_living_units text,
    residential_year_built text,
    residential_sqft text,
    residential_style text,
    bedrooms text,
    bathrooms text,
    construction_grade text,
    garage text,
    commercial_tax_year text,
    commercial_year_built text,
    commercial_total_sqft text,
    commercial_leasable_area text,
    commercial_living_units text,
    commercial_excess_land_value text,
    sales_count text,
    latest_sale_date text,
    latest_sale_price text,
    max_sale_price text,
    permit_count text,
    permit_value_sum text,
    latest_permit_date text,
    hrm_permit_count text,
    cbrm_permit_count text,
    planning_app_count text,
    latest_planning_app_date text,
    planning_app_types text,
    planning_app_statuses text,
    development_agreement_count text,
    latest_development_agreement_date text,
    development_agreement_summary text,
    zoning_code text,
    zoning_name text,
    zoning_source text,
    land_use_code text,
    land_use_description text,
    latest_tax_year text,
    hrm_residential_taxable text,
    hrm_commercial_taxable text,
    hrm_resource_taxable text,
    commercial_tax_line_count text,
    inferred_property_class text,
    enrichment_sources text,
    lat text,
    lon text
);


--
-- Name: raw_payload_pages; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE raw_payload_pages (
    raw_payload_page_id text NOT NULL,
    task_id text,
    source_id text,
    layer text,
    window_start text,
    window_end text,
    result_offset bigint,
    result_record_count bigint,
    record_count bigint,
    checksum_sha256 text,
    payload_json text,
    status text,
    error_message text,
    fetched_at text,
    created_at text,
    updated_at text
);


--
-- Name: saved_searches; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE saved_searches (
    saved_search_id text NOT NULL,
    account_email text,
    name text,
    filters_json text,
    frequency text,
    alert text,
    paused bigint DEFAULT '0'::bigint,
    last_run_at text,
    last_count bigint DEFAULT '0'::bigint,
    created_at text,
    updated_at text
);


--
-- Name: spatial_pid_aan_bridge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE spatial_pid_aan_bridge (
    aan text NOT NULL,
    pid text,
    method text,
    confidence real,
    source_objectid text,
    source_update_date text,
    source_area text,
    civic_address text,
    community text,
    municipal_unit text,
    county text,
    point_lat real,
    point_lon real,
    matched_at text,
    applied_at text
);


--
-- Name: spatial_pid_bridge_processed_pids; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE spatial_pid_bridge_processed_pids (
    pid text NOT NULL,
    source_objectid text,
    first_seen_tile text,
    processed_at text,
    candidate_count bigint DEFAULT '0'::bigint,
    matched_count bigint DEFAULT '0'::bigint
);


--
-- Name: spatial_pid_bridge_tiles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE spatial_pid_bridge_tiles (
    tile_key text NOT NULL,
    south real,
    west real,
    north real,
    east real,
    status text,
    features bigint DEFAULT '0'::bigint,
    matches bigint DEFAULT '0'::bigint,
    updated_rows bigint DEFAULT '0'::bigint,
    started_at text,
    finished_at text,
    error text
);


--
-- Name: user_mls_comps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE user_mls_comps (
    mls_comp_id text NOT NULL,
    account_email text,
    import_batch_id text,
    mls_number text,
    address text,
    community text,
    pid text,
    list_price bigint,
    sold_price bigint,
    sold_date text,
    days_on_market bigint,
    bedrooms bigint,
    bathrooms real,
    square_footage real,
    year_built bigint,
    agent_remarks text,
    matched_pid text,
    matched_aan text,
    match_confidence text DEFAULT 'none'::text,
    match_method text DEFAULT 'unmatched'::text,
    match_candidates_json text,
    created_at text,
    updated_at text
);


--
-- Name: ingestion_runs idx_27846_sqlite_autoindex_ingestion_runs_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY ingestion_runs
    ADD CONSTRAINT idx_27846_sqlite_autoindex_ingestion_runs_1 PRIMARY KEY (run_id);


--
-- Name: ingestion_tasks idx_27852_sqlite_autoindex_ingestion_tasks_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY ingestion_tasks
    ADD CONSTRAINT idx_27852_sqlite_autoindex_ingestion_tasks_1 PRIMARY KEY (task_id);


--
-- Name: raw_payload_pages idx_27858_sqlite_autoindex_raw_payload_pages_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY raw_payload_pages
    ADD CONSTRAINT idx_27858_sqlite_autoindex_raw_payload_pages_1 PRIMARY KEY (raw_payload_page_id);


--
-- Name: normalized_permits idx_27863_sqlite_autoindex_normalized_permits_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY normalized_permits
    ADD CONSTRAINT idx_27863_sqlite_autoindex_normalized_permits_1 PRIMARY KEY (normalized_permit_id);


--
-- Name: cross_source_datasets idx_27868_sqlite_autoindex_cross_source_datasets_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY cross_source_datasets
    ADD CONSTRAINT idx_27868_sqlite_autoindex_cross_source_datasets_1 PRIMARY KEY (dataset_id);


--
-- Name: cross_source_records idx_27876_sqlite_autoindex_cross_source_records_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY cross_source_records
    ADD CONSTRAINT idx_27876_sqlite_autoindex_cross_source_records_1 PRIMARY KEY (dataset_id, record_key);


--
-- Name: spatial_pid_aan_bridge idx_27881_sqlite_autoindex_spatial_pid_aan_bridge_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY spatial_pid_aan_bridge
    ADD CONSTRAINT idx_27881_sqlite_autoindex_spatial_pid_aan_bridge_1 PRIMARY KEY (aan);


--
-- Name: spatial_pid_bridge_processed_pids idx_27886_sqlite_autoindex_spatial_pid_bridge_processed_pids_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY spatial_pid_bridge_processed_pids
    ADD CONSTRAINT idx_27886_sqlite_autoindex_spatial_pid_bridge_processed_pids_1 PRIMARY KEY (pid);


--
-- Name: spatial_pid_bridge_tiles idx_27893_sqlite_autoindex_spatial_pid_bridge_tiles_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY spatial_pid_bridge_tiles
    ADD CONSTRAINT idx_27893_sqlite_autoindex_spatial_pid_bridge_tiles_1 PRIMARY KEY (tile_key);


--
-- Name: saved_searches idx_27901_sqlite_autoindex_saved_searches_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY saved_searches
    ADD CONSTRAINT idx_27901_sqlite_autoindex_saved_searches_1 PRIMARY KEY (saved_search_id);


--
-- Name: export_jobs idx_27908_sqlite_autoindex_export_jobs_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY export_jobs
    ADD CONSTRAINT idx_27908_sqlite_autoindex_export_jobs_1 PRIMARY KEY (export_job_id);


--
-- Name: nsprd_spatial_pid_bridge idx_27920_sqlite_autoindex_nsprd_spatial_pid_bridge_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY nsprd_spatial_pid_bridge
    ADD CONSTRAINT idx_27920_sqlite_autoindex_nsprd_spatial_pid_bridge_1 PRIMARY KEY (pid);


--
-- Name: user_mls_comps idx_27926_sqlite_autoindex_user_mls_comps_1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY user_mls_comps
    ADD CONSTRAINT idx_27926_sqlite_autoindex_user_mls_comps_1 PRIMARY KEY (mls_comp_id);


--
-- Name: idx_27852_sqlite_autoindex_ingestion_tasks_2; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_27852_sqlite_autoindex_ingestion_tasks_2 ON ingestion_tasks USING btree (run_id, source_id, layer, window_start, window_end, mode);


--
-- Name: idx_27858_idx_raw_payload_pages_resume; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27858_idx_raw_payload_pages_resume ON raw_payload_pages USING btree (task_id, status, result_offset);


--
-- Name: idx_27858_sqlite_autoindex_raw_payload_pages_2; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_27858_sqlite_autoindex_raw_payload_pages_2 ON raw_payload_pages USING btree (task_id, result_offset);


--
-- Name: idx_27863_idx_normalized_permits_address; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27863_idx_normalized_permits_address ON normalized_permits USING btree (civic_address);


--
-- Name: idx_27863_idx_normalized_permits_parcel; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27863_idx_normalized_permits_parcel ON normalized_permits USING btree (parcel_id);


--
-- Name: idx_27863_idx_normalized_permits_source_layer_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27863_idx_normalized_permits_source_layer_date ON normalized_permits USING btree (source_id, layer, issued_date);


--
-- Name: idx_27863_idx_normalized_permits_source_status_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27863_idx_normalized_permits_source_status_date ON normalized_permits USING btree (source_id, status, issued_date);


--
-- Name: idx_27863_sqlite_autoindex_normalized_permits_2; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX idx_27863_sqlite_autoindex_normalized_permits_2 ON normalized_permits USING btree (source_id, layer, permit_id);


--
-- Name: idx_27876_idx_cross_source_records_checksum; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27876_idx_cross_source_records_checksum ON cross_source_records USING btree (checksum_sha256);


--
-- Name: idx_27876_idx_cross_source_records_dataset; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27876_idx_cross_source_records_dataset ON cross_source_records USING btree (dataset_id);


--
-- Name: idx_27876_idx_cross_source_records_dataset_fetched; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27876_idx_cross_source_records_dataset_fetched ON cross_source_records USING btree (dataset_id, fetched_at);


--
-- Name: idx_27881_idx_spatial_pid_aan_bridge_pid; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27881_idx_spatial_pid_aan_bridge_pid ON spatial_pid_aan_bridge USING btree (pid);


--
-- Name: idx_27915_idx_property_intelligence_aan; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_aan ON property_intelligence USING btree (aan);


--
-- Name: idx_27915_idx_property_intelligence_assessed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_assessed ON property_intelligence USING btree (assessed_value);


--
-- Name: idx_27915_idx_property_intelligence_class; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_class ON property_intelligence USING btree (inferred_property_class);


--
-- Name: idx_27915_idx_property_intelligence_community; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_community ON property_intelligence USING btree (community);


--
-- Name: idx_27915_idx_property_intelligence_county; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_county ON property_intelligence USING btree (county);


--
-- Name: idx_27915_idx_property_intelligence_lat_lon; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_lat_lon ON property_intelligence USING btree (lat, lon);


--
-- Name: idx_27915_idx_property_intelligence_municipal; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_municipal ON property_intelligence USING btree (municipal_unit);


--
-- Name: idx_27915_idx_property_intelligence_pid; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_pid ON property_intelligence USING btree (pid);


--
-- Name: idx_27915_idx_property_intelligence_planning; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_planning ON property_intelligence USING btree (planning_app_count, development_agreement_count);


--
-- Name: idx_27915_idx_property_intelligence_sales; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_sales ON property_intelligence USING btree (latest_sale_date, latest_sale_price);


--
-- Name: idx_27915_idx_property_intelligence_zoning; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27915_idx_property_intelligence_zoning ON property_intelligence USING btree (zoning_code, land_use_code);


--
-- Name: idx_27926_idx_user_mls_comps_account; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_27926_idx_user_mls_comps_account ON user_mls_comps USING btree (account_email);


--
-- Name: idx_cross_source_records_hrm_value; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_cross_source_records_hrm_value ON cross_source_records USING btree (dataset_id, (((COALESCE(NULLIF(regexp_replace(((attributes_json)::json ->> 'Estimated_Project_Value'::text), '[^0-9.-]'::text, ''::text, 'g'::text), ''::text), '0'::text))::numeric)::integer)) WHERE (dataset_id ~~ 'hrm_%permit%'::text);


--
-- Name: cross_source_records cross_source_records_dataset_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--



--
-- Name: ingestion_tasks ingestion_tasks_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--



--
-- Name: normalized_permits normalized_permits_raw_payload_page_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--



--
-- Name: raw_payload_pages raw_payload_pages_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--



--
-- PostgreSQL database dump complete
--


--
-- Composite UNIQUE constraints required by storage.py ON CONFLICT upserts
-- in isolated test schemas.
--
ALTER TABLE ONLY raw_payload_pages
    ADD CONSTRAINT uq_raw_payload_pages_task_offset UNIQUE (task_id, result_offset);
ALTER TABLE ONLY normalized_permits
    ADD CONSTRAINT uq_normalized_permits_src_layer_pid UNIQUE (source_id, layer, permit_id);


--
-- Beta membership accounts (users + Stripe subscription state).
--
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    organization TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    stripe_customer_id TEXT,
    subscription_id TEXT,
    subscription_status TEXT NOT NULL DEFAULT 'none',
    subscription_amount_cents BIGINT,
    subscription_currency TEXT,
    subscription_current_period_end TEXT,
    subscription_cancel_at_period_end BIGINT NOT NULL DEFAULT 0
);

--
-- Local PostGIS mirror of the NSPRD parcel fabric (scripts/nsprd_parcel_sync.py).
--
CREATE TABLE IF NOT EXISTS nsprd_parcels (
    objectid bigint PRIMARY KEY,
    pid text,
    dxf_layer text,
    source_id text,
    filename text,
    updat_date bigint,
    shape_area double precision,
    shape_len double precision,
    fetched_at text,
    geom geometry(MultiPolygon, 4326)
);
CREATE INDEX IF NOT EXISTS idx_nsprd_parcels_geom ON nsprd_parcels USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_nsprd_parcels_pid ON nsprd_parcels (pid);

CREATE TABLE IF NOT EXISTS parcel_hazards (
    pid text PRIMARY KEY,
    flood_risk_zones text,
    wetland_pct double precision,
    wetland_types text,
    arsenic_risk text,
    ard_potential text,
    surficial_aquifer_ids text,
    computed_at text
);

CREATE TABLE IF NOT EXISTS hazard_shapes (
    dataset_id text NOT NULL,
    record_key text NOT NULL,
    label text,
    geom geometry(Geometry, 4326),
    PRIMARY KEY (dataset_id, record_key)
);
CREATE INDEX IF NOT EXISTS idx_hazard_shapes_geom ON hazard_shapes USING gist (geom);
CREATE INDEX IF NOT EXISTS idx_hazard_shapes_dataset ON hazard_shapes (dataset_id);
