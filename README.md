# OMOP SQLite Importer

Imports an [Athena](https://athena.ohdsi.org/) OMOP CDM vocabulary download into a
self-contained SQLite database, with full OMOP CDM 5.4 clinical schema included.

No external Python dependencies — stdlib only (`csv`, `sqlite3`, `argparse`, `glob`).

---

## Quick start

```bash
python3 generate_omop_import.py --version 5.4 --date 2024-04-14
```

Or run interactively (prompts for version and date):

```bash
python3 generate_omop_import.py
```

To reimport specific tables only:

```bash
python3 generate_omop_import.py --version 5.4 --date 2024-04-14 CONCEPT CONCEPT_SYNONYM
```

---

## Getting the vocabulary files

→ [Which ones do I want?](#vocabularies)

1. Go to [athena.ohdsi.org](https://athena.ohdsi.org/) and log in.
2. Select the vocabularies you need and download the bundle.
3. Extract the zip — you will get a set of tab-delimited `.csv` files and the CPT4 utility.
4. Place `generate_omop_import.py` in the same directory as the `.csv` files, then run.

### CPT4 (to get CPT code descriptions - optional)

CPT4 codes require a [UMLS account](https://uts.nlm.nih.gov/uts.html#profile).
It takes a couple days to get an UMLS API key. 
Run the CPT4 utility **before** the importer — it appends rows to `CONCEPT.csv`.

```bash
# Linux
./cpt.sh YOUR_UMLS_API_KEY

# Windows
cpt.bat YOUR_UMLS_API_KEY
```

Java must be installed and allowed to make HTTP requests.
Do not shut down the machine until the process completes — an interrupted run can corrupt `CONCEPT.csv`.

---

## What the importer does

Schema reference: [OMOP CDM v5.4 specification](https://ohdsi.github.io/CommonDataModel/cdm54.html)

1. **Prompts** for CDM version (e.g. `5.4`) and Athena download date (any common format; ISO-8601 suggested).
2. **Creates the CDM schema** — 20 tables inline, no external SQL file required.
   - *Core*: `person`, `observation_period`, `visit_occurrence`
   - *Clinical events*: `condition_occurrence`, `drug_exposure`, `measurement`,
     `procedure_occurrence`, `observation`, `device_exposure`, `death`
   - *Supporting*: `location`, `care_site`, `provider`
   - *Notes*: `note`, `note_nlp`
   - *ETL*: `source_to_concept_map`
   - *Vocabulary / meta*: `vocabulary`, `cdm_source`
   - *Derived eras*: `drug_era`, `condition_era`
   Each clinical-event table gets `person_id` and concept-id indexes; `measurement` also
   gets a date index. `source_to_concept_map` gets source and target composite indexes.
3. **Creates Athena vocabulary tables** from CSV headers, each with a composite unique index
   matching OMOP's natural keys (see table below).
4. **Imports** all `*.csv` files via `csv.QUOTE_NONE` — bypasses SQLite CLI quote parsing,
   which silently drops rows containing bare `"` characters in medical text.
   Uses `INSERT OR IGNORE` so duplicate-key rows are skipped without aborting the batch.
5. **Verifies** row counts: `✓ MATCH` / `⚠ MISMATCH` / `ERROR: 0 rows` (exits on zero).
6. **Runs build queries** to populate `vocabulary` (from `CONCEPT` rows where
   `vocabulary_id = 'Vocabulary'`) and `cdm_source` (with the version and date you supplied).

### Output

`OMOP.db` — a WAL-mode SQLite database (~10 GB for a full Athena bundle).

---

## Vocabulary tables and unique indexes

| Table                | Rows (approx) | Unique key |
|----------------------|---------------|------------|
| `CONCEPT`            | 6.4 M         | `concept_id` |
| `CONCEPT_ANCESTOR`   | 75.5 M        | `(ancestor_concept_id, descendant_concept_id)` |
| `CONCEPT_CLASS`      | 433           | `concept_class_id` |
| `CONCEPT_CPT4`       | 18 K          | `concept_id` |
| `CONCEPT_RELATIONSHIP` | 39.4 M      | `(concept_id_1, concept_id_2, relationship_id)` |
| `CONCEPT_SYNONYM`    | 2.7 M         | `(concept_id, concept_synonym_name, language_concept_id)` |
| `DOMAIN`             | 50            | `domain_id` |
| `DRUG_STRENGTH`      | 3.0 M         | `(drug_concept_id, ingredient_concept_id)` |
| `RELATIONSHIP`       | 722           | `relationship_id` |
| `VOCABULARY`         | 59 +          | `vocabulary_id` |

---

## Arguments

| Flag | Short | Description |
|------|-------|-------------|
| `--version` | `-V` | CDM version, e.g. `5.4` or `v5.4` |
| `--date`    | `-d` | Athena download date — any common format with `-` or `/`; ISO-8601 suggested (`2024-04-14`) |
| `TABLE ...` |      | Optional list of specific tables to (re)import; defaults to all |

---

## Re-running / updates

All tables use `CREATE TABLE IF NOT EXISTS` and `INSERT OR IGNORE`, so re-running against
an existing database is safe — duplicate rows are skipped and existing data is not touched.
To do a full fresh import, delete `OMOP.db` first.

---

## Files

| File | Description |
|------|-------------|
| `generate_omop_import.py` | Main importer — the only file needed |
| `CONCEPT.csv` … `VOCABULARY.csv` | Athena download (gitignored) |
| `OMOP.db` | Generated SQLite database (gitignored) |
| `cpt.bat` / `cpt.sh` / `cpt4.jar` | CPT4 utility from Athena (gitignored) |

---

## Vocabularies

Full list of OHDSI Athena vocabularies, ordered approximately from most-common to least-common use in OMOP CDM databases.
Source: [athena.ohdsi.org/vocabulary/list](https://athena.ohdsi.org/vocabulary/list) · [OHDSI Vocabulary wiki](https://github.com/OHDSI/Vocabulary-v5.0/wiki/Standardized-Vocabularies)

**Key:**
- 🔑 = EULA required — accept a license agreement inside Athena before downloading
- 🗝️ = License required — you must hold an external license from the vocabulary owner; Athena team verifies before granting access
- ❌ = Currently Not Available — retired or abandoned; not recommended for use

### Core clinical standards

Used by nearly every OMOP CDM database.

| Code | Description |
|------|-------------|
| `SNOMED` | Systematic Nomenclature of Medicine – Clinical Terms (IHTSDO) 🔑 |
| `LOINC` | Logical Observation Identifiers Names and Codes (Regenstrief Institute) |
| `RxNorm` | RxNorm (NLM) |
| `RxNorm Extension` | RxNorm Extension — drugs not covered by RxNorm (OHDSI) |
| `ICD10CM` | International Classification of Diseases, Tenth Revision, Clinical Modification (NCHS) |
| `ICD10` | International Classification of Diseases, Tenth Revision (WHO) |
| `ICD10PCS` | ICD-10 Procedure Coding System (CMS) |
| `ICD9CM` | ICD-9 Clinical Modification, Volumes 1 & 2 (NCHS) |
| `ICD9Proc` | ICD-9 Clinical Modification, Volume 3 — Procedures (NCHS) |
| `HCPCS` | Healthcare Common Procedure Coding System (CMS) |
| `CPT4` | Current Procedural Terminology version 4 (AMA) 🗝️ |
| `NDC` | National Drug Code (FDA) |
| `ATC` | WHO Anatomic Therapeutic Chemical Classification |
| `CVX` | CDC Vaccine Administered CVX (NCIRD) |
| `MedDRA` | Medical Dictionary for Regulatory Activities (MSSO) 🗝️ |
| `UCUM` | Unified Code for Units of Measure (Regenstrief Institute) |
| `SPL` | Structured Product Labeling (FDA) |

### Commonly used supplemental

| Code | Description |
|------|-------------|
| `MeSH` | Medical Subject Headings (NLM) |
| `OMOP Extension` | OMOP Extension — concepts not in other vocabularies (OHDSI) |
| `OMOP Invest Drug` | OMOP Investigational Drugs (OHDSI) |
| `Read` | Read Codes, Clinical Terms Version 3 (NHS) |
| `dm+d` | Dictionary of Medicines and Devices (NHS) |
| `ICD10GM` | International Classification of Diseases, Tenth Revision, German Edition (BfArM) |
| `KCD7` | Korean Classification of Disease, Seventh Revision (HIRA) |
| `CIM10` | International Classification of Diseases, Tenth Revision, French Edition |
| `ICD10CN` | International Classification of Diseases, Tenth Revision, Chinese Edition |
| `EDI` | Korean Electronic Data Interchange code system (HIRA) |
| `CDISC` | Clinical Data Interchange Standards Consortium (CDISC) |
| `HemOnc` | Regimens in Oncology (HemOnc.org) 🔑 |
| `Cancer Modifier` | Diagnostic Modifiers of Cancer (OMOP) |
| `NAACCR` | North American Association of Central Cancer Registries |
| `OPCS4` | Classification of Interventions and Procedures v4 (NHS Digital) |
| `OMOP Genomic` | OMOP Genomic (OHDSI) |
| `Nebraska Lexicon` | Nebraska Lexicon |
| `EORTC QLQ` | European Organization for Research and Treatment of Cancer Quality of Life Questionnaires |
| `GGR` | Commented Drug Directory / Gecommentarieerd Geneesmiddelenrepertorium (BCFI) |
| `CIEL` | Columbia International eHealth Laboratory (Columbia University) |
| `CIViC` | Clinical Interpretation of Variants in Cancer (civicdb.org) |
| `ClinVar` | ClinVar (NCBI) |
| `COSMIC` | Catalogue of Somatic Mutations in Cancer (Sanger Institute) |
| `SNOMED Veterinary` | SNOMED Veterinary International (IHTSDO) 🔑 |

### Research / cohort-specific

| Code | Description |
|------|-------------|
| `UK Biobank` | UK Biobank |
| `PPI` | Participant-Provided Information (All of Us Research Program) |
| `PCORNet` | Patient-Centered Outcomes Research Network Codes |
| `VA Class` | VA National Drug File Class (US Department of Veterans Affairs) |
| `VA Product` | VA National Drug File Product (US Department of Veterans Affairs) |
| `CO-CONNECT` | COVID-Curated and Open aNalysis aNd rEsearCh plaTform (University of Nottingham) 🗝️ |
| `CO-CONNECT MIABIS` | CO-CONNECT MIABIS (IQVIA / University of Nottingham) 🗝️ |
| `CO-CONNECT TWINS` | CO-CONNECT TWINS (IQVIA / University of Nottingham) 🗝️ |

### Administrative / claims coding

| Code | Description |
|------|-------------|
| `APC` | Ambulatory Payment Classification (CMS) |
| `DRG` | Diagnosis-Related Groups (CMS) |
| `Revenue Code` | UB04/CMS1450 Revenue Codes (CMS) |
| `Korean Revenue Code` | Korean Revenue Code (KNHIS) |
| `NUCC` | National Uniform Claim Committee Health Care Provider Taxonomy |
| `ABMS` | Provider Specialty (American Board of Medical Specialties) |
| `Medicare Specialty` | Medicare Provider/Supplier Specialty Codes (CMS) |
| `CMS Place of Service` | Place of Service Codes for Professional Claims (CMS) |
| `SOPT` | Source of Payment Typology (PHDSC) |
| `UB04 Typ bill` | UB04 Type of Bill — Institutional (USHIK) |
| `UB04 Point of Origin` | UB04 Claim Source Inpatient Admission Code (CMS) |
| `UB04 Pt dis status` | UB04 Patient Discharge Status Code (CMS) |
| `UB04 Pri Typ of Adm` | UB04 Claim Inpatient Admission Type Code (CMS) |
| `Currency` | International Currency Symbol (ISO 4217) |
| `OSM` | OpenStreetMap (OSMF) |
| `US Census` | Census Regions of the United States (USCB) |

### OMOP internal / metadata

Used by the CDM itself for type concepts, demographics, and structural metadata.

| Code | Description |
|------|-------------|
| `Gender` | OMOP Gender |
| `Race` | Race and Ethnicity Code Set (USBC) |
| `Ethnicity` | OMOP Ethnicity |
| `Domain` | OMOP Domain |
| `Concept Class` | OMOP Concept Class |
| `Relationship` | OMOP Relationship |
| `CDM` | OMOP Common Data Model |
| `Vocabulary` | OMOP Vocabulary |
| `Type Concept` | OMOP Type Concept (unified replacement for the retired per-domain type vocabularies) |
| `Language` | OMOP Language |
| `Metadata` | OMOP Metadata |
| `Visit` | OMOP Visit |
| `Episode` | OMOP Episode |
| `Cohort` | OMOP Legacy HOI/DOI Cohort |
| `Condition Status` | OMOP Condition Status |
| `Plan` | OMOP Health Plan |
| `Sponsor` | OMOP Sponsor |
| `Plan Stop Reason` | OMOP Plan Stop Reason |
| `Cost` | OMOP Cost |
| `Observation Type` | OMOP Observation Type |
| `Meas Type` | OMOP Measurement Type |
| `Procedure Type` | OMOP Procedure Occurrence Type |
| `Visit Type` | OMOP Visit Type |
| `Note Type` | OMOP Note Type |
| `Obs Period Type` | OMOP Observation Period Type |

### License required — external license must be obtained first

Click the "License required" button in Athena; the vocabulary team will verify your license before granting access.

| Code | Description |
|------|-------------|
| `CAP` | CAP electronic Cancer Checklists (College of American Pathologists) 🗝️ |
| `CDT` | Current Dental Terminology (ADA) 🗝️ |
| `ISBT` | ICCBBA Information Standard for Blood and Transplant 128 — Product 🗝️ |
| `ISBT Attribute` | ICCBBA Information Standard for Blood and Transplant 128 — Product Attribute 🗝️ |
| `DA_France` | Disease Analyzer France (IQVIA) 🗝️ |
| `GRR` | Global Reference Repository (IQVIA) 🗝️ |
| `LPD_Australia` | Longitudinal Patient Data of Australia (IQVIA) 🗝️ |
| `SUS` | Brazilian Unified Health System Table of Procedures, Drugs, Orthoses, Prostheses and Special Materials (Brazil Ministry of Health) 🗝️ |

### Retired — superseded by `Type Concept`

These per-domain type vocabularies are retained for backward compatibility but replaced by the unified `Type Concept` vocabulary above.

| Code | Description |
|------|-------------|
| `Drug Type` | OMOP Drug Exposure Type ❌ |
| `Condition Type` | OMOP Condition Occurrence Type ❌ |
| `Device Type` | OMOP Device Type ❌ |
| `Death Type` | OMOP Death Type ❌ |
| `Cost Type` | OMOP Cost Type ❌ |
| `Cohort Type` | OMOP Cohort Type ❌ |
| `Episode Type` | OMOP Episode Type ❌ |

### Abandoned — not available for download

| Code | Description |
|------|-------------|
| `AMIS` | Medicinal Products Information System (DIMDI) ❌ |
| `AMT` | Australian Medicines Terminology (NEHTA) ❌ |
| `BDPM` | Public Database of Medications (Social-Santé) ❌ |
| `CCAM` | Common Classification of Medical Acts (CEAP) ❌ |
| `CGI` | Cancer Genome Interpreter (Pompeu Fabra University) ❌ |
| `CTD` | Comparative Toxicogenomic Database (NCSU) ❌ |
| `DPD` | Drug Product Database (Health Canada) ❌ |
| `EphMRA ATC` | Anatomical Classification of Pharmaceutical Products (EphMRA) ❌ |
| `ETC` | Enhanced Therapeutic Classification (FDB) ❌ 🗝️ |
| `GCN_SEQNO` | Clinical Formulation ID (FDB) ❌ |
| `GPI` | Medi-Span Generic Product Identifier (Wolters Kluwer Health) ❌ 🗝️ |
| `Gemscript` | Gemscript (Resip) ❌ 🗝️ |
| `Indication` | First DataBank Indications and Contraindications ❌ 🗝️ |
| `Multilex` | First DataBank Multilex ❌ 🗝️ |
