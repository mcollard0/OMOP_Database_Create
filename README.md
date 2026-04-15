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
