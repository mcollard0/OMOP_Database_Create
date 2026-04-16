#!/usr/bin/env python3
"""
generate_omop_import.py
Globs all *.csv (tab-delimited) files in the current directory, reads the first
line of each for column names, then:
  1. Prompts for CDM version and Athena download date (or accepts via --version/--date)
  2. Loads OMOP_CDM_sqlite.sql      (CDM clinical + vocabulary + cdm_source definitions)
  3. Generates Athena vocabulary schema in-memory and applies directly to the DB
  4. Imports all CSV data via Python csv.QUOTE_NONE  (bypasses SQLite CLI quote parsing)
  5. Verifies DB row counts against CSV line counts; exits on 0-row error
  6. Runs build queries to populate vocabulary and cdm_source from loaded data

Usage:
  python3 generate_omop_import.py                              # interactive prompts
  python3 generate_omop_import.py --version 5.4 --date 2024-04-14
  python3 generate_omop_import.py --version 5.4 --date 2024-04-14 TABLE ...
"""

import argparse ;
import csv ;
import glob ;
import os ;
import re ;
import sqlite3 ;
import sys ;
from dataclasses import dataclass ;
from datetime import datetime ;

try:
    import psycopg2 ;
except ImportError:
    psycopg2 = None ;

DB_FILE      = "OMOP.db" ;
BATCH_SIZE   = 50_000 ;

# ── Database adapter ──────────────────────────────────────────────────────────

@dataclass
class DbAdapter:
    """SQL dialect differences between backends.  All other logic is shared."""
    name            : str   # "sqlite"  |  "postgres"
    placeholder     : str   # "?"       |  "%s"
    insert_ignore   : str   # "INSERT OR IGNORE INTO"  |  "INSERT INTO"
    conflict_suffix : str   # ""  |  " ON CONFLICT DO NOTHING"
    current_date    : str   # "date('now')"  |  "CURRENT_DATE"
    datetime_type   : str   # "DATETIME"     |  "TIMESTAMP"
    use_pragma      : bool  # emit PRAGMA statements in schema SQL
    use_copy        : bool  # use COPY FROM STDIN for bulk load (PG only)

SQLITE_ADAPTER = DbAdapter(
    name            = "sqlite",
    placeholder     = "?",
    insert_ignore   = "INSERT OR IGNORE INTO",
    conflict_suffix = "",
    current_date    = "date('now')",
    datetime_type   = "DATETIME",
    use_pragma      = True,
    use_copy        = False,
) ;

POSTGRES_ADAPTER = DbAdapter(
    name            = "postgres",
    placeholder     = "%s",
    insert_ignore   = "INSERT INTO",
    conflict_suffix = " ON CONFLICT DO NOTHING",
    current_date    = "CURRENT_DATE",
    datetime_type   = "TIMESTAMP",
    use_pragma      = False,
    use_copy        = True,
) ;

SQLITE_ALIASES = { "sqlite", "sqlite3" } ;
PG_ALIASES     = { "pg", "postgres", "pgsql", "postgresql" } ;

# Per-table unique index column override.
# Tables not listed here get a UNIQUE INDEX on their first column only.
# Tables where col-1 is NOT unique by itself need a composite key listed here.
UNIQUE_INDEX_COLS = {
    "CONCEPT_RELATIONSHIP" : ( "concept_id_1",          "concept_id_2",         "relationship_id" ),
    "CONCEPT_ANCESTOR"     : ( "ancestor_concept_id",   "descendant_concept_id" ),
    "CONCEPT_SYNONYM"      : ( "concept_id",            "concept_synonym_name",  "language_concept_id" ),
    "DRUG_STRENGTH"        : ( "drug_concept_id",       "ingredient_concept_id" ),
} ;

DATE_FMTS = [
    "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d",
    "%m-%d-%Y", "%m/%d/%Y", "%d-%m-%Y", "%d/%m/%Y",
] ;

# ── Date / version helpers ─────────────────────────────────────────────────────

def parse_date( s ):
    """Accept common date formats with - or /; return a date object."""
    s = s.strip() ;
    for fmt in DATE_FMTS:
        try:
            return datetime.strptime( s, fmt ).date() ;
        except ValueError:
            pass ;
    raise ValueError( f"Cannot parse date: '{s}'.  Expected ISO-8601, e.g. 2024-04-14" ) ;

def normalize_version( s ):
    """Ensure CDM version has a 'v' prefix  (5.4 -> v5.4)."""
    s = s.strip() ;
    return s if s.startswith( "v" ) else "v" + s ;

def athena_version( d ):
    """Format date as vYYYYMMDD for vocabulary_version fields."""
    return "v" + d.strftime( "%Y%m%d" ) ;

# ── CSV / table helpers ────────────────────────────────────────────────────────

def get_headers( csv_path ):
    with open( csv_path, "r", encoding="utf-8" ) as f:
        return f.readline().rstrip( "\r\n" ).split( "\t" ) ;

def table_name( csv_path ):
    return os.path.splitext( os.path.basename( csv_path ) )[0].lower() ;

def unique_cols( table, headers ):
    """Return the column(s) that form the unique key for this table."""
    return UNIQUE_INDEX_COLS.get( table.upper(), ( headers[ 0 ], ) ) ;

# ── CDM schema ──────────────────────────────────────────────────────────────────

def exec_multi_sql( conn, adapter, sql ):
    """Run a block of SQL that may contain multiple semicolon-delimited statements."""
    if adapter.name == "sqlite":
        conn.executescript( sql ) ;
    else:
        cur = conn.cursor() ;
        for stmt in sql.split( ";" ):
            stmt = re.sub( r'--[^\n]*', '', stmt ).strip() ;
            if stmt:
                cur.execute( stmt ) ;
        conn.commit() ;

def query_one( conn, sql ):
    """Execute a SELECT and return the first column of the first row."""
    cur = conn.cursor() ;
    cur.execute( sql ) ;
    return cur.fetchone()[ 0 ] ;

def open_connection( adapter, args ):
    """Open and configure a DB connection for the selected adapter."""
    if adapter.name == "sqlite":
        conn = sqlite3.connect( DB_FILE ) ;
        conn.execute( "PRAGMA journal_mode = WAL" ) ;
        conn.execute( "PRAGMA synchronous  = NORMAL" ) ;
        return conn ;
    if psycopg2 is None:
        print( "ERROR: psycopg2 not installed.  Run: pip install psycopg2-binary" ) ;
        sys.exit( 1 ) ;
    conn = psycopg2.connect(
        host     = args.pg_host,
        port     = args.pg_port,
        dbname   = args.pg_dbname,
        user     = args.pg_user,
        password = args.pg_password,
    ) ;
    conn.autocommit = False ;
    return conn ;

def create_cdm_schema( conn, adapter ):
    """Create OMOP CDM 5.4 tables (38 tables per spec) + indexes directly.

    Groups:
      Core            : person, observation_period, visit_occurrence, visit_detail
      Clinical events : condition_occurrence, drug_exposure, measurement,
                        procedure_occurrence, observation, device_exposure, death
      Specimen / links: specimen, fact_relationship
      Supporting      : location, care_site, provider
      Notes           : note, note_nlp
      Health economics: payer_plan_period, cost
      ETL             : source_to_concept_map
      Vocabulary/meta : vocabulary, cdm_source, metadata
      Derived eras    : drug_era, dose_era, condition_era
      Episodes (5.4)  : episode, episode_event
      Cohort          : cohort
    DATETIME columns are substituted per adapter (DATETIME for SQLite, TIMESTAMP for PG).
    BIGINT is used directly -- SQLite maps it to INTEGER affinity, PG uses native 64-bit.
    """
    sql = """
-- OMOP CDM 5.4 Schema

-- 1. PERSON
CREATE TABLE IF NOT EXISTS person (
    person_id                   INTEGER       NOT NULL,
    gender_concept_id           INTEGER       NOT NULL,
    year_of_birth               INTEGER       NOT NULL,
    month_of_birth              INTEGER       NULL,
    day_of_birth                INTEGER       NULL,
    birth_datetime              DATETIME      NULL,
    race_concept_id             INTEGER       NOT NULL,
    ethnicity_concept_id        INTEGER       NOT NULL,
    location_id                 INTEGER       NULL,
    provider_id                 INTEGER       NULL,
    care_site_id                INTEGER       NULL,
    person_source_value         VARCHAR(50)   NULL,
    gender_source_value         VARCHAR(50)   NULL,
    gender_source_concept_id    INTEGER       NULL,
    race_source_value           VARCHAR(50)   NULL,
    race_source_concept_id      INTEGER       NULL,
    ethnicity_source_value      VARCHAR(50)   NULL,
    ethnicity_source_concept_id INTEGER       NULL,
    PRIMARY KEY (person_id)
);

-- 2. OBSERVATION_PERIOD
CREATE TABLE IF NOT EXISTS observation_period (
    observation_period_id         INTEGER   NOT NULL,
    person_id                     INTEGER   NOT NULL,
    observation_period_start_date DATE      NOT NULL,
    observation_period_end_date   DATE      NOT NULL,
    period_type_concept_id        INTEGER   NOT NULL,
    PRIMARY KEY (observation_period_id)
);

-- 3. VISIT_OCCURRENCE
CREATE TABLE IF NOT EXISTS visit_occurrence (
    visit_occurrence_id           INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    visit_concept_id              INTEGER       NOT NULL,
    visit_start_date              DATE          NOT NULL,
    visit_start_datetime          DATETIME      NULL,
    visit_end_date                DATE          NOT NULL,
    visit_end_datetime            DATETIME      NULL,
    visit_type_concept_id         INTEGER       NOT NULL,
    provider_id                   INTEGER       NULL,
    care_site_id                  INTEGER       NULL,
    visit_source_value            VARCHAR(50)   NULL,
    visit_source_concept_id       INTEGER       NULL,
    admitted_from_concept_id      INTEGER       NULL,
    admitted_from_source_value    VARCHAR(50)   NULL,
    discharged_to_concept_id      INTEGER       NULL,
    discharged_to_source_value    VARCHAR(50)   NULL,
    preceding_visit_occurrence_id INTEGER       NULL,
    PRIMARY KEY (visit_occurrence_id)
);

-- 3b. VISIT_DETAIL
CREATE TABLE IF NOT EXISTS visit_detail (
    visit_detail_id                INTEGER       NOT NULL,
    person_id                      INTEGER       NOT NULL,
    visit_detail_concept_id        INTEGER       NOT NULL,
    visit_detail_start_date        DATE          NOT NULL,
    visit_detail_start_datetime    DATETIME      NULL,
    visit_detail_end_date          DATE          NOT NULL,
    visit_detail_end_datetime      DATETIME      NULL,
    visit_detail_type_concept_id   INTEGER       NOT NULL,
    provider_id                    INTEGER       NULL,
    care_site_id                   INTEGER       NULL,
    visit_detail_source_value      VARCHAR(50)   NULL,
    visit_detail_source_concept_id INTEGER       NULL,
    admitted_from_concept_id       INTEGER       NULL,
    admitted_from_source_value     VARCHAR(50)   NULL,
    discharged_to_source_value     VARCHAR(50)   NULL,
    discharged_to_concept_id       INTEGER       NULL,
    preceding_visit_detail_id      INTEGER       NULL,
    parent_visit_detail_id         INTEGER       NULL,
    visit_occurrence_id            INTEGER       NOT NULL,
    PRIMARY KEY (visit_detail_id)
);

-- 4. CONDITION_OCCURRENCE
CREATE TABLE IF NOT EXISTS condition_occurrence (
    condition_occurrence_id       INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    condition_concept_id          INTEGER       NOT NULL,
    condition_start_date          DATE          NOT NULL,
    condition_start_datetime      DATETIME      NULL,
    condition_end_date            DATE          NULL,
    condition_end_datetime        DATETIME      NULL,
    condition_type_concept_id     INTEGER       NOT NULL,
    condition_status_concept_id   INTEGER       NULL,
    stop_reason                   VARCHAR(20)   NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    condition_source_value        VARCHAR(50)   NULL,
    condition_source_concept_id   INTEGER       NULL,
    condition_status_source_value VARCHAR(50)   NULL,
    PRIMARY KEY (condition_occurrence_id)
);

-- 5. DRUG_EXPOSURE
CREATE TABLE IF NOT EXISTS drug_exposure (
    drug_exposure_id              INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    drug_concept_id               INTEGER       NOT NULL,
    drug_exposure_start_date      DATE          NOT NULL,
    drug_exposure_start_datetime  DATETIME      NULL,
    drug_exposure_end_date        DATE          NOT NULL,
    drug_exposure_end_datetime    DATETIME      NULL,
    verbatim_end_date             DATE          NULL,
    drug_type_concept_id          INTEGER       NOT NULL,
    stop_reason                   VARCHAR(20)   NULL,
    refills                       INTEGER       NULL,
    quantity                      FLOAT         NULL,
    days_supply                   INTEGER       NULL,
    sig                           TEXT          NULL,
    route_concept_id              INTEGER       NULL,
    lot_number                    VARCHAR(50)   NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    drug_source_value             VARCHAR(50)   NULL,
    drug_source_concept_id        INTEGER       NULL,
    route_source_value            VARCHAR(50)   NULL,
    dose_unit_source_value        VARCHAR(50)   NULL,
    PRIMARY KEY (drug_exposure_id)
);

-- 6. VOCABULARY
CREATE TABLE IF NOT EXISTS vocabulary (
    vocabulary_id         VARCHAR(20)   NOT NULL,
    vocabulary_name       VARCHAR(255)  NOT NULL,
    vocabulary_reference  VARCHAR(255)  NULL,
    vocabulary_version    VARCHAR(255)  NULL,
    vocabulary_concept_id INTEGER       NOT NULL,
    PRIMARY KEY (vocabulary_id)
);

-- 7. CDM_SOURCE
CREATE TABLE IF NOT EXISTS cdm_source (
    cdm_source_name                VARCHAR(255)  NOT NULL,
    cdm_source_abbreviation        VARCHAR(25)   NOT NULL,
    cdm_holder                     VARCHAR(255)  NOT NULL,
    source_description             TEXT          NULL,
    source_documentation_reference VARCHAR(255)  NULL,
    cdm_etl_reference              VARCHAR(255)  NULL,
    source_release_date            DATE          NOT NULL,
    cdm_release_date               DATE          NOT NULL,
    cdm_version                    VARCHAR(10)   NULL,
    cdm_version_concept_id         INTEGER       NULL,
    vocabulary_version             VARCHAR(20)   NULL,
    PRIMARY KEY (cdm_source_name)
);

-- ── Supporting / Lookup Tables ──────────────────────────────────────────────────

-- 8. LOCATION
CREATE TABLE IF NOT EXISTS location (
    location_id                   INTEGER       NOT NULL,
    address_1                     VARCHAR(50)   NULL,
    address_2                     VARCHAR(50)   NULL,
    city                          VARCHAR(50)   NULL,
    state                         VARCHAR(2)    NULL,
    zip                           VARCHAR(9)    NULL,
    county                        VARCHAR(20)   NULL,
    location_source_value         VARCHAR(50)   NULL,
    country_concept_id            INTEGER       NULL,
    country_source_value          VARCHAR(80)   NULL,
    latitude                      FLOAT         NULL,
    longitude                     FLOAT         NULL,
    PRIMARY KEY (location_id)
);

-- 9. CARE_SITE
CREATE TABLE IF NOT EXISTS care_site (
    care_site_id                  INTEGER       NOT NULL,
    care_site_name                VARCHAR(255)  NULL,
    place_of_service_concept_id   INTEGER       NULL,
    location_id                   INTEGER       NULL,
    care_site_source_value        VARCHAR(50)   NULL,
    place_of_service_source_value VARCHAR(50)   NULL,
    PRIMARY KEY (care_site_id)
);

-- 10. PROVIDER
CREATE TABLE IF NOT EXISTS provider (
    provider_id                   INTEGER       NOT NULL,
    provider_name                 VARCHAR(255)  NULL,
    npi                           VARCHAR(20)   NULL,
    dea                           VARCHAR(20)   NULL,
    specialty_concept_id          INTEGER       NULL,
    care_site_id                  INTEGER       NULL,
    year_of_birth                 INTEGER       NULL,
    gender_concept_id             INTEGER       NULL,
    provider_source_value         VARCHAR(50)   NULL,
    specialty_source_value        VARCHAR(50)   NULL,
    specialty_source_concept_id   INTEGER       NULL,
    gender_source_value           VARCHAR(50)   NULL,
    gender_source_concept_id      INTEGER       NULL,
    PRIMARY KEY (provider_id)
);

-- ── Health Economics Tables ────────────────────────────────────────────────────

-- 20. PAYER_PLAN_PERIOD
CREATE TABLE IF NOT EXISTS payer_plan_period (
    payer_plan_period_id          INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    payer_plan_period_start_date  DATE          NOT NULL,
    payer_plan_period_end_date    DATE          NOT NULL,
    payer_concept_id              INTEGER       NULL,
    payer_source_value            VARCHAR(50)   NULL,
    payer_source_concept_id       INTEGER       NULL,
    plan_concept_id               INTEGER       NULL,
    plan_source_value             VARCHAR(50)   NULL,
    plan_source_concept_id        INTEGER       NULL,
    sponsor_concept_id            INTEGER       NULL,
    sponsor_source_value          VARCHAR(50)   NULL,
    sponsor_source_concept_id     INTEGER       NULL,
    family_source_value           VARCHAR(50)   NULL,
    stop_reason_concept_id        INTEGER       NULL,
    stop_reason_source_value      VARCHAR(50)   NULL,
    stop_reason_source_concept_id INTEGER       NULL,
    PRIMARY KEY (payer_plan_period_id)
);

-- 21. COST
CREATE TABLE IF NOT EXISTS cost (
    cost_id                       INTEGER       NOT NULL,
    cost_event_id                 INTEGER       NOT NULL,
    cost_domain_id                VARCHAR(20)   NOT NULL,
    cost_type_concept_id          INTEGER       NOT NULL,
    currency_concept_id           INTEGER       NULL,
    total_charge                  FLOAT         NULL,
    total_cost                    FLOAT         NULL,
    total_paid                    FLOAT         NULL,
    paid_by_payer                 FLOAT         NULL,
    paid_by_patient               FLOAT         NULL,
    paid_patient_copay            FLOAT         NULL,
    paid_patient_coinsurance      FLOAT         NULL,
    paid_patient_deductible       FLOAT         NULL,
    paid_by_primary               FLOAT         NULL,
    paid_ingredient_cost          FLOAT         NULL,
    paid_dispensing_fee           FLOAT         NULL,
    payer_plan_period_id          INTEGER       NULL,
    amount_allowed                FLOAT         NULL,
    revenue_code_concept_id       INTEGER       NULL,
    revenue_code_source_value     VARCHAR(50)   NULL,
    drg_concept_id                INTEGER       NULL,
    drg_source_value              VARCHAR(3)    NULL,
    PRIMARY KEY (cost_id)
);

-- ── Clinical Event Tables

-- 11. MEASUREMENT
CREATE TABLE IF NOT EXISTS measurement (
    measurement_id                INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    measurement_concept_id        INTEGER       NOT NULL,
    measurement_date              DATE          NOT NULL,
    measurement_datetime          DATETIME      NULL,
    measurement_time              VARCHAR(10)   NULL,
    measurement_type_concept_id   INTEGER       NOT NULL,
    operator_concept_id           INTEGER       NULL,
    value_as_number               FLOAT         NULL,
    value_as_concept_id           INTEGER       NULL,
    unit_concept_id               INTEGER       NULL,
    range_low                     FLOAT         NULL,
    range_high                    FLOAT         NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    measurement_source_value      VARCHAR(50)   NULL,
    measurement_source_concept_id INTEGER       NULL,
    unit_source_value             VARCHAR(50)   NULL,
    unit_source_concept_id        INTEGER       NULL,
    value_source_value            VARCHAR(50)   NULL,
    measurement_event_id          BIGINT        NULL,
    meas_event_field_concept_id   INTEGER       NULL,
    PRIMARY KEY (measurement_id)
);

-- 12. PROCEDURE_OCCURRENCE
CREATE TABLE IF NOT EXISTS procedure_occurrence (
    procedure_occurrence_id       INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    procedure_concept_id          INTEGER       NOT NULL,
    procedure_date                DATE          NOT NULL,
    procedure_datetime            DATETIME      NULL,
    procedure_end_date            DATE          NULL,
    procedure_end_datetime        DATETIME      NULL,
    procedure_type_concept_id     INTEGER       NOT NULL,
    modifier_concept_id           INTEGER       NULL,
    quantity                      INTEGER       NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    procedure_source_value        VARCHAR(50)   NULL,
    procedure_source_concept_id   INTEGER       NULL,
    modifier_source_value         VARCHAR(50)   NULL,
    PRIMARY KEY (procedure_occurrence_id)
);

-- 13. OBSERVATION  (clinical facts: smoker, survey responses, etc.)
CREATE TABLE IF NOT EXISTS observation (
    observation_id                INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    observation_concept_id        INTEGER       NOT NULL,
    observation_date              DATE          NOT NULL,
    observation_datetime          DATETIME      NULL,
    observation_type_concept_id   INTEGER       NOT NULL,
    value_as_number               FLOAT         NULL,
    value_as_string               VARCHAR(60)   NULL,
    value_as_concept_id           INTEGER       NULL,
    qualifier_concept_id          INTEGER       NULL,
    unit_concept_id               INTEGER       NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    observation_source_value      VARCHAR(50)   NULL,
    observation_source_concept_id INTEGER       NULL,
    unit_source_value             VARCHAR(50)   NULL,
    qualifier_source_value        VARCHAR(50)   NULL,
    value_source_value            VARCHAR(50)   NULL,
    observation_event_id          BIGINT        NULL,
    obs_event_field_concept_id    INTEGER       NULL,
    PRIMARY KEY (observation_id)
);

-- 14. DEVICE_EXPOSURE
CREATE TABLE IF NOT EXISTS device_exposure (
    device_exposure_id              INTEGER       NOT NULL,
    person_id                       INTEGER       NOT NULL,
    device_concept_id               INTEGER       NOT NULL,
    device_exposure_start_date      DATE          NOT NULL,
    device_exposure_start_datetime  DATETIME      NULL,
    device_exposure_end_date        DATE          NULL,
    device_exposure_end_datetime    DATETIME      NULL,
    device_type_concept_id          INTEGER       NOT NULL,
    unique_device_id                VARCHAR(255)  NULL,
    production_id                   VARCHAR(255)  NULL,
    quantity                        INTEGER       NULL,
    provider_id                     INTEGER       NULL,
    visit_occurrence_id             INTEGER       NULL,
    visit_detail_id                 INTEGER       NULL,
    device_source_value             VARCHAR(50)   NULL,
    device_source_concept_id        INTEGER       NULL,
    unit_concept_id                 INTEGER       NULL,
    unit_source_value               VARCHAR(50)   NULL,
    unit_source_concept_id          INTEGER       NULL,
    PRIMARY KEY (device_exposure_id)
);

-- 15. DEATH
CREATE TABLE IF NOT EXISTS death (
    person_id                     INTEGER       NOT NULL,
    death_date                    DATE          NOT NULL,
    death_datetime                DATETIME      NULL,
    death_type_concept_id         INTEGER       NULL,
    cause_concept_id              INTEGER       NULL,
    cause_source_value            VARCHAR(50)   NULL,
    cause_source_concept_id       INTEGER       NULL,
    PRIMARY KEY (person_id)
);

-- ── Note Tables ──────────────────────────────────────────────────────────────────

-- 16. NOTE
CREATE TABLE IF NOT EXISTS note (
    note_id                       INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    note_date                     DATE          NOT NULL,
    note_datetime                 DATETIME      NULL,
    note_type_concept_id          INTEGER       NOT NULL,
    note_class_concept_id         INTEGER       NOT NULL,
    note_title                    VARCHAR(250)  NULL,
    note_text                     TEXT          NOT NULL,
    encoding_concept_id           INTEGER       NOT NULL,
    language_concept_id           INTEGER       NOT NULL,
    provider_id                   INTEGER       NULL,
    visit_occurrence_id           INTEGER       NULL,
    visit_detail_id               INTEGER       NULL,
    note_source_value             VARCHAR(50)   NULL,
    note_event_id                 BIGINT        NULL,
    note_event_field_concept_id   INTEGER       NULL,
    PRIMARY KEY (note_id)
);

-- 17. NOTE_NLP
CREATE TABLE IF NOT EXISTS note_nlp (
    note_nlp_id                   INTEGER       NOT NULL,
    note_id                       INTEGER       NOT NULL,
    section_concept_id            INTEGER       NULL,
    snippet                       VARCHAR(250)  NULL,
    "offset"                      VARCHAR(50)   NULL,
    lexical_variant               VARCHAR(250)  NOT NULL,
    note_nlp_concept_id           INTEGER       NULL,
    note_nlp_source_concept_id    INTEGER       NULL,
    nlp_system                    VARCHAR(250)  NULL,
    nlp_date                      DATE          NOT NULL,
    nlp_datetime                  DATETIME      NULL,
    term_exists                   VARCHAR(1)    NULL,
    term_temporal                 VARCHAR(50)   NULL,
    term_modifiers                VARCHAR(2000) NULL
);

-- 18. SPECIMEN
CREATE TABLE IF NOT EXISTS specimen (
    specimen_id                   INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    specimen_concept_id           INTEGER       NOT NULL,
    specimen_type_concept_id      INTEGER       NOT NULL,
    specimen_date                 DATE          NOT NULL,
    specimen_datetime             DATETIME      NULL,
    quantity                      FLOAT         NULL,
    unit_concept_id               INTEGER       NULL,
    anatomic_site_concept_id      INTEGER       NULL,
    disease_status_concept_id     INTEGER       NULL,
    specimen_source_id            VARCHAR(50)   NULL,
    specimen_source_value         VARCHAR(50)   NULL,
    unit_source_value             VARCHAR(50)   NULL,
    anatomic_site_source_value    VARCHAR(50)   NULL,
    disease_status_source_value   VARCHAR(50)   NULL,
    PRIMARY KEY (specimen_id)
);

-- 19. FACT_RELATIONSHIP  (no PK per spec)
CREATE TABLE IF NOT EXISTS fact_relationship (
    domain_concept_id_1           INTEGER       NOT NULL,
    fact_id_1                     INTEGER       NOT NULL,
    domain_concept_id_2           INTEGER       NOT NULL,
    fact_id_2                     INTEGER       NOT NULL,
    relationship_concept_id       INTEGER       NOT NULL
);

-- ── ETL / Map Tables

-- 18. SOURCE_TO_CONCEPT_MAP
CREATE TABLE IF NOT EXISTS source_to_concept_map (
    source_code                   VARCHAR(50)   NOT NULL,
    source_concept_id             INTEGER       NOT NULL,
    source_vocabulary_id          VARCHAR(20)   NOT NULL,
    source_code_description       VARCHAR(255)  NULL,
    target_concept_id             INTEGER       NOT NULL,
    target_vocabulary_id          VARCHAR(20)   NOT NULL,
    valid_start_date              DATE          NOT NULL,
    valid_end_date                DATE          NOT NULL,
    invalid_reason                VARCHAR(1)    NULL,
    PRIMARY KEY (source_code, source_concept_id, source_vocabulary_id,
                 target_concept_id, target_vocabulary_id, valid_end_date)
);

-- ── Derived / Era Tables ─────────────────────────────────────────────────────────

-- 22. DRUG_ERA
CREATE TABLE IF NOT EXISTS drug_era (
    drug_era_id                   INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    drug_concept_id               INTEGER       NOT NULL,
    drug_era_start_date           DATE          NOT NULL,
    drug_era_end_date             DATE          NOT NULL,
    drug_exposure_count           INTEGER       NULL,
    gap_days                      INTEGER       NULL,
    PRIMARY KEY (drug_era_id)
);

-- 23. DOSE_ERA
CREATE TABLE IF NOT EXISTS dose_era (
    dose_era_id                   INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    drug_concept_id               INTEGER       NOT NULL,
    unit_concept_id               INTEGER       NOT NULL,
    dose_value                    FLOAT         NOT NULL,
    dose_era_start_date           DATE          NOT NULL,
    dose_era_end_date             DATE          NOT NULL,
    PRIMARY KEY (dose_era_id)
);

-- 24. CONDITION_ERA
CREATE TABLE IF NOT EXISTS condition_era (
    condition_era_id              INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    condition_concept_id          INTEGER       NOT NULL,
    condition_era_start_date      DATE          NOT NULL,
    condition_era_end_date        DATE          NOT NULL,
    condition_occurrence_count    INTEGER       NULL,
    PRIMARY KEY (condition_era_id)
);

-- ── Episode Tables (new in CDM 5.4) ─────────────────────────────────────────────

-- 25. EPISODE
CREATE TABLE IF NOT EXISTS episode (
    episode_id                    INTEGER       NOT NULL,
    person_id                     INTEGER       NOT NULL,
    episode_concept_id            INTEGER       NOT NULL,
    episode_start_date            DATE          NOT NULL,
    episode_start_datetime        DATETIME      NULL,
    episode_end_date              DATE          NULL,
    episode_end_datetime          DATETIME      NULL,
    episode_parent_id             INTEGER       NULL,
    episode_number                INTEGER       NULL,
    episode_object_concept_id     INTEGER       NOT NULL,
    episode_type_concept_id       INTEGER       NOT NULL,
    episode_source_value          VARCHAR(50)   NULL,
    episode_source_concept_id     INTEGER       NULL,
    PRIMARY KEY (episode_id)
);

-- 26. EPISODE_EVENT  (no PK per spec)
CREATE TABLE IF NOT EXISTS episode_event (
    episode_id                    INTEGER       NOT NULL,
    event_id                      INTEGER       NOT NULL,
    episode_event_field_concept_id INTEGER      NOT NULL
);

-- ── Metadata / Cohort ──────────────────────────────────────────────────────────

-- 27. METADATA
CREATE TABLE IF NOT EXISTS metadata (
    metadata_id                   INTEGER       NOT NULL,
    metadata_concept_id           INTEGER       NOT NULL,
    metadata_type_concept_id      INTEGER       NOT NULL,
    name                          VARCHAR(250)  NOT NULL,
    value_as_string               VARCHAR(250)  NULL,
    value_as_concept_id           INTEGER       NULL,
    value_as_number               FLOAT         NULL,
    metadata_date                 DATE          NULL,
    metadata_datetime             DATETIME      NULL,
    PRIMARY KEY (metadata_id)
);

-- 28. COHORT  (no PK per spec; all four columns form the natural key)
CREATE TABLE IF NOT EXISTS cohort (
    cohort_definition_id          INTEGER       NOT NULL,
    subject_id                    INTEGER       NOT NULL,
    cohort_start_date             DATE          NOT NULL,
    cohort_end_date               DATE          NOT NULL
);

-- ── Indexes
-- observation_period
CREATE INDEX IF NOT EXISTS idx_obs_period_person      ON observation_period    ( person_id );
-- visit_occurrence
CREATE INDEX IF NOT EXISTS idx_visit_person           ON visit_occurrence      ( person_id );
CREATE INDEX IF NOT EXISTS idx_visit_concept          ON visit_occurrence      ( visit_concept_id );
-- condition_occurrence
CREATE INDEX IF NOT EXISTS idx_condition_person       ON condition_occurrence  ( person_id );
CREATE INDEX IF NOT EXISTS idx_condition_concept      ON condition_occurrence  ( condition_concept_id );
-- drug_exposure
CREATE INDEX IF NOT EXISTS idx_drug_person            ON drug_exposure         ( person_id );
CREATE INDEX IF NOT EXISTS idx_drug_concept           ON drug_exposure         ( drug_concept_id );
-- measurement
CREATE INDEX IF NOT EXISTS idx_meas_person            ON measurement           ( person_id );
CREATE INDEX IF NOT EXISTS idx_meas_concept           ON measurement           ( measurement_concept_id );
CREATE INDEX IF NOT EXISTS idx_meas_date              ON measurement           ( measurement_date );
-- procedure_occurrence
CREATE INDEX IF NOT EXISTS idx_proc_person            ON procedure_occurrence  ( person_id );
CREATE INDEX IF NOT EXISTS idx_proc_concept           ON procedure_occurrence  ( procedure_concept_id );
-- observation (clinical)
CREATE INDEX IF NOT EXISTS idx_obs_person             ON observation           ( person_id );
CREATE INDEX IF NOT EXISTS idx_obs_concept            ON observation           ( observation_concept_id );
-- device_exposure
CREATE INDEX IF NOT EXISTS idx_device_person          ON device_exposure       ( person_id );
CREATE INDEX IF NOT EXISTS idx_device_concept         ON device_exposure       ( device_concept_id );
-- note
CREATE INDEX IF NOT EXISTS idx_note_person            ON note                  ( person_id );
CREATE INDEX IF NOT EXISTS idx_note_nlp_note          ON note_nlp              ( note_id );
-- source_to_concept_map
CREATE INDEX IF NOT EXISTS idx_s2c_source             ON source_to_concept_map ( source_vocabulary_id, source_code );
CREATE INDEX IF NOT EXISTS idx_s2c_target             ON source_to_concept_map ( target_vocabulary_id, target_concept_id );
-- drug_era
CREATE INDEX IF NOT EXISTS idx_drug_era_person        ON drug_era              ( person_id );
CREATE INDEX IF NOT EXISTS idx_drug_era_concept       ON drug_era              ( drug_concept_id );
-- condition_era
CREATE INDEX IF NOT EXISTS idx_cond_era_person        ON condition_era         ( person_id );
CREATE INDEX IF NOT EXISTS idx_cond_era_concept       ON condition_era         ( condition_concept_id );
-- visit_detail
CREATE INDEX IF NOT EXISTS idx_visit_detail_person    ON visit_detail          ( person_id );
CREATE INDEX IF NOT EXISTS idx_visit_detail_visit     ON visit_detail          ( visit_occurrence_id );
-- specimen
CREATE INDEX IF NOT EXISTS idx_specimen_person        ON specimen              ( person_id );
-- fact_relationship
CREATE INDEX IF NOT EXISTS idx_fact_rel_1             ON fact_relationship     ( domain_concept_id_1, fact_id_1 );
CREATE INDEX IF NOT EXISTS idx_fact_rel_2             ON fact_relationship     ( domain_concept_id_2, fact_id_2 );
-- payer_plan_period
CREATE INDEX IF NOT EXISTS idx_payer_person           ON payer_plan_period     ( person_id );
-- cost
CREATE INDEX IF NOT EXISTS idx_cost_event             ON cost                  ( cost_event_id, cost_domain_id );
-- dose_era
CREATE INDEX IF NOT EXISTS idx_dose_era_person        ON dose_era              ( person_id );
CREATE INDEX IF NOT EXISTS idx_dose_era_concept       ON dose_era              ( drug_concept_id );
-- episode
CREATE INDEX IF NOT EXISTS idx_episode_person         ON episode               ( person_id );
CREATE INDEX IF NOT EXISTS idx_episode_concept        ON episode               ( episode_concept_id );
-- episode_event
CREATE INDEX IF NOT EXISTS idx_episode_event          ON episode_event         ( episode_id );
-- metadata
CREATE INDEX IF NOT EXISTS idx_metadata_concept       ON metadata              ( metadata_concept_id );
-- cohort
CREATE INDEX IF NOT EXISTS idx_cohort_subject         ON cohort                ( subject_id );
CREATE INDEX IF NOT EXISTS idx_cohort_def             ON cohort                ( cohort_definition_id );
    """.replace( "DATETIME", adapter.datetime_type ) ;
    exec_multi_sql( conn, adapter, sql ) ;

# ── Athena vocabulary schema generator

def generate_schema_sql( adapter, csv_files ):
    """Schema SQL: CREATE TABLE IF NOT EXISTS + CREATE UNIQUE INDEX IF NOT EXISTS."""
    lines = [] ;
    lines.append( "-- OMOP Vocabulary Schema" ) ;
    lines.append( "-- Generated by OMOP_Database_Create.py" ) ;
    lines.append( f"-- Database : {DB_FILE}" ) ;
    lines.append( "" ) ;
    if adapter.use_pragma:
        lines.append( "PRAGMA journal_mode = WAL;" ) ;
        lines.append( "PRAGMA synchronous  = NORMAL;" ) ;
        lines.append( "" ) ;

    for csv_path in sorted( csv_files ):
        table    = table_name( csv_path ) ;
        headers  = get_headers( csv_path ) ;
        cols     = ",\n    ".join( f'"{col}"  TEXT' for col in headers ) ;
        u_cols   = unique_cols( table, headers ) ;
        u_colsql = ", ".join( f'"{c}"' for c in u_cols ) ;

        lines.append( f"-- {table}  ({len( headers )} columns)" ) ;
        lines.append( f'CREATE TABLE IF NOT EXISTS "{table}" (' ) ;
        lines.append( f"    {cols}" ) ;
        lines.append( ");" ) ;
        lines.append( f'CREATE UNIQUE INDEX IF NOT EXISTS "uix_{table}" ON "{table}" ( {u_colsql} );' ) ;
        lines.append( "" ) ;

    return "\n".join( lines ) ;

# ── Data import ────────────────────────────────────────────────────────────────

def _import_copy( conn, csv_path ):
    """
    PostgreSQL fast path: stream the CSV directly via COPY FROM STDIN.
    Returns ( csv_lines, db_rows, 0 ).  bad_rows is always 0 because a
    malformed row aborts the whole COPY rather than being counted silently.
    QUOTE E'\\x01' uses ASCII SOH (never in medical text) to effectively
    disable PostgreSQL quote processing -- same goal as csv.QUOTE_NONE.
    """
    table = table_name( csv_path ) ;
    with open( csv_path, "rb" ) as fh:
        csv_lines = sum( 1 for _ in fh ) - 1 ;   # fast byte scan, exclude header
    copy_sql = (
        f'COPY "{table}" FROM STDIN WITH ( '
        f"FORMAT csv, DELIMITER E'\\t', QUOTE E'\\x01', NULL '' )"
    ) ;
    cur = conn.cursor() ;
    with open( csv_path, "r", encoding="utf-8" ) as fh:
        next( fh ) ;  # skip header
        cur.copy_expert( copy_sql, fh ) ;
    conn.commit() ;
    cur.execute( f'SELECT COUNT(*) FROM "{table}"' ) ;
    db_rows = cur.fetchone()[ 0 ] ;
    return csv_lines, db_rows, 0 ;

def _import_batch( conn, adapter, csv_path ):
    """
    SQLite path (and PG fallback): parameterised INSERT in batches of BATCH_SIZE.
    Returns ( csv_lines, db_rows, bad_rows ).
    """
    table    = table_name( csv_path ) ;
    headers  = get_headers( csv_path ) ;
    n_cols   = len( headers ) ;
    ph       = ", ".join( [ adapter.placeholder ] * n_cols ) ;
    sql_ins  = f'{adapter.insert_ignore} "{table}" VALUES ( {ph} ){adapter.conflict_suffix}' ;

    csv_lines = 0 ;
    bad_rows  = 0 ;
    batch     = [] ;

    with open( csv_path, "r", encoding="utf-8", newline="" ) as fh:
        reader = csv.reader( fh, delimiter="\t", quoting=csv.QUOTE_NONE, strict=False ) ;
        next( reader ) ;  # skip header
        cur = conn.cursor() ;
        for row in reader:
            csv_lines += 1 ;
            if len( row ) == n_cols:
                batch.append( row ) ;
                if len( batch ) >= BATCH_SIZE:
                    cur.executemany( sql_ins, batch ) ;
                    batch = [] ;
            else:
                bad_rows += 1 ;
        if batch:
            cur.executemany( sql_ins, batch ) ;
    conn.commit() ;
    db_rows = query_one( conn, f'SELECT COUNT(*) FROM "{table}"' ) ;
    return csv_lines, db_rows, bad_rows ;

def import_table( conn, adapter, csv_path ):
    """Dispatch to the appropriate bulk-load strategy for the adapter."""
    if adapter.use_copy:
        return _import_copy( conn, csv_path ) ;
    return _import_batch( conn, adapter, csv_path ) ;

# ── Build queries ──────────────────────────────────────────────────────────────

def run_build_queries( conn, adapter, cdm_version_str, athena_date ):
    """Populate vocabulary and cdm_source from loaded Athena data."""
    av = athena_version( athena_date ) ;
    ad = athena_date.isoformat() ;          # YYYY-MM-DD for source_release_date

    vocab_sql = f"""{adapter.insert_ignore} vocabulary (
    vocabulary_id, vocabulary_name, vocabulary_reference,
    vocabulary_version, vocabulary_concept_id
)
SELECT
    concept_code,
    MIN( concept_name ),
    'Athena Download',
    '{av}',
    CAST( MIN( concept_id ) AS INTEGER )
FROM concept c
WHERE vocabulary_id = 'Vocabulary'
  AND NOT EXISTS (
      SELECT 1 FROM vocabulary v WHERE v.vocabulary_id = c.concept_code
  )
GROUP BY concept_code
{adapter.conflict_suffix}""" ;

    cdm_sql = f"""
INSERT INTO cdm_source (
    cdm_source_name, cdm_source_abbreviation, cdm_holder,
    source_description, source_documentation_reference, cdm_etl_reference,
    source_release_date, cdm_release_date, cdm_version, vocabulary_version
)
SELECT
    'OMOP Instance 01',
    'OMOP_01',
    'Michael',
    'Standardized research database built from Athena vocabularies.',
    'https://github.com/OHDSI/Vocabulary-v5.0/wiki/General-Structure,-Download-and-Use#availability-license-download',
    'https://athena.ohdsi.org/',
    '{ad}',
    {adapter.current_date},
    '{cdm_version_str}',
    '{av}'
WHERE NOT EXISTS (
    SELECT 1 FROM cdm_source WHERE cdm_source_name = 'OMOP Instance 01'
)
""" ;

    cur = conn.cursor() ;
    cur.execute( vocab_sql.strip() ) ;
    v_rows = cur.rowcount ;
    conn.commit() ;

    cur.execute( cdm_sql.strip() ) ;
    c_rows = cur.rowcount ;
    conn.commit() ;

    print( f"  vocabulary  : {v_rows:>6,} row(s) inserted" ) ;
    print( f"  cdm_source  : {c_rows:>6,} row(s) inserted" ) ;

# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser( description="OMOP Database Importer" ) ;
    parser.add_argument( "--version",     "-V", metavar="VER",      help="CDM version, e.g. 5.4" ) ;
    parser.add_argument( "--date",        "-d", metavar="DATE",     help="Athena download date (ISO-8601 suggested, e.g. 2024-04-14)" ) ;
    parser.add_argument( "--db",          "-b", metavar="BACKEND",  default="sqlite",
                         help="Backend: sqlite | sqlite3 | pg | postgres | pgsql | postgresql  (default: sqlite)" ) ;
    parser.add_argument( "--pg-host",     metavar="HOST",           default="localhost", help="PostgreSQL host" ) ;
    parser.add_argument( "--pg-port",     metavar="PORT",           default=5432, type=int, help="PostgreSQL port" ) ;
    parser.add_argument( "--pg-dbname",   metavar="DBNAME",         default="omop",      help="PostgreSQL database name" ) ;
    parser.add_argument( "--pg-user",     metavar="USER",           default=None,        help="PostgreSQL user" ) ;
    parser.add_argument( "--pg-password", metavar="PASSWORD",       default=None,        help="PostgreSQL password" ) ;
    parser.add_argument( "tables",        nargs="*",                help="Specific tables to import (default: all)" ) ;
    args = parser.parse_args() ;

    # ── Resolve adapter ─────────────────────────────────────────────────────────
    db_key = args.db.lower() ;
    if db_key in SQLITE_ALIASES:
        adapter = SQLITE_ADAPTER ;
    elif db_key in PG_ALIASES:
        adapter = POSTGRES_ADAPTER ;
    else:
        print( f"Unknown backend '{args.db}'.  Choose: sqlite | sqlite3 | pg | postgres | pgsql | postgresql" ) ;
        sys.exit( 1 ) ;

    target_tables = set( t.upper() for t in args.tables ) ;

    all_csv = sorted( glob.glob( "*.csv" ) ) ;
    if not all_csv:
        print( "No *.csv files found in current directory." ) ;
        sys.exit( 1 ) ;

    # ── Prompts ────────────────────────────────────────────────────────────────
    print( f"OMOP Database Importer  [{adapter.name.upper()}]" ) ;
    print( "=" * 50 ) ;

    if args.version:
        cdm_version_str = normalize_version( args.version ) ;
    else:
        while True:
            v_in = input( "  CDM version   (e.g. 5.4) : " ).strip() ;
            if v_in:
                cdm_version_str = normalize_version( v_in ) ;
                break ;
            print( "    Version is required." ) ;

    if args.date:
        athena_date = parse_date( args.date ) ;
    else:
        while True:
            d_in = input( "  Athena date   (ISO-8601 YYYY-MM-DD suggested) : " ).strip() ;
            try:
                athena_date = parse_date( d_in ) ;
                break ;
            except ValueError as e:
                print( f"    {e}" ) ;

    av = athena_version( athena_date ) ;
    print( f"\n  Backend            : {adapter.name.upper()}" ) ;
    print( f"  CDM version        : {cdm_version_str}" ) ;
    print( f"  Athena date        : {athena_date.isoformat()}" ) ;
    print( f"  Vocabulary version : {av}" ) ;
    print() ;

    # ── Filter tables ──────────────────────────────────────────────────────────
    csv_files = [ f for f in all_csv if not target_tables or table_name( f ).upper() in target_tables ] ;
    if not csv_files:
        print( f"No matching CSV files for: {', '.join( sorted( target_tables ) )}" ) ;
        sys.exit( 1 ) ;

    # ── Open DB ────────────────────────────────────────────────────────────────
    conn = open_connection( adapter, args ) ;

    # ── Apply CDM schema + Athena vocabulary tables ────────────────────────────
    create_cdm_schema( conn, adapter ) ;
    schema_sql = generate_schema_sql( adapter, all_csv ) ;
    exec_multi_sql( conn, adapter, schema_sql ) ;
    print( "CDM schema applied." ) ;

    # ── Import ─────────────────────────────────────────────────────────────────
    print( f"\n{'Table':<28}  {'CSV Lines':>12}  {'DB Rows':>10}  Status" ) ;
    print( "-" * 72 ) ;
    total_csv  = 0 ;
    total_db   = 0 ;
    zero_error = False ;

    for csv_path in csv_files:
        table = table_name( csv_path ) ;
        print( f"  {table:<26}  loading...", end="", flush=True ) ;
        csv_lines, db_rows, bad = import_table( conn, adapter, csv_path ) ;
        total_csv += csv_lines ;
        total_db  += db_rows ;

        if db_rows == 0:
            status     = "ERROR: 0 rows" ;
            zero_error = True ;
        elif db_rows == csv_lines:
            status = "\u2713 MATCH" ;
        else:
            diff   = db_rows - csv_lines ;
            status = f"\u26a0 MISMATCH  ({diff:+,})" ;

        bad_note = f"  ({bad} bad cols)" if bad else "" ;
        print( f"\r  {table:<26}  {csv_lines:>12,}  {db_rows:>10,}  {status}{bad_note}" ) ;

    print( "-" * 72 ) ;
    overall = "\u2713 MATCH" if total_db == total_csv else f"\u26a0 MISMATCH ({total_db - total_csv:+,})" ;
    print( f"  {'TOTAL':<26}  {total_csv:>12,}  {total_db:>10,}  {overall}" ) ;

    if zero_error:
        print( "\nERROR: One or more tables imported 0 rows.  Aborting build queries." ) ;
        conn.close() ;
        sys.exit( 1 ) ;

    # ── Build queries ──────────────────────────────────────────────────────────
    print( "\nRunning build queries..." ) ;
    run_build_queries( conn, adapter, cdm_version_str, athena_date ) ;

    conn.close() ;
    db_label = DB_FILE if adapter.name == "sqlite" else f"{args.pg_dbname}@{args.pg_host}:{args.pg_port}" ;
    print( f"\nDone : {db_label}" ) ;

if __name__ == "__main__":
    main() ;
