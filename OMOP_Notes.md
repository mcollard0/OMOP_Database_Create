
# OMOP Notes

Observational Medical Outcomes Partnership - Common Data Model. An open source standard for the structure and content of other standards. (Child standards seemed insulting.) Managed by Observational Health Data Sciences and Informatics. (OHDSI - Pronounced Odyssey.)

Available after registration at [Athena](https://athena.ohdsi.org/):  

Download of CPT definitions requires registration with [NIH](https://uts.nlm.nih.gov/uts/login). 

Core standards:

| Code | Description | Organization |
|------|-------------|--------------|
| SNOMED | Systematic Nomenclature of Medicine - Clinical Terms | IHTSDO |
| LOINC | Logical Observation Identifiers Names and Codes *(Pronounced like OINK!)* | Regenstrief Institute |
| RxNorm | RxNorm | National Library of Medicine |
| RxNorm Extension | Drugs not covered by RxNorm | OHDSI |
| ICD10 | International Classification of Diseases, Tenth Rev. | |
| ICD10 CM | International Classification of Diseases, Tenth Rev., Clinical Modification | National Center for Health Statistics |
| ICD10 PCS | International Classification of Diseases, Tenth Rev., Procedure Coding System | Centers for Medicare and Medicaid Services |
| ICD9CM | International Classification of Diseases, 9th Rev., Clinical Modification volumes 1&2 | National Centers for Health Statistics |
| ICD9Proc | International Classification of Diseases, 9th Rev., Procedures | National Centers for Health Statistics |
| HCPCS | Healthcare Common Procedure Coding System | Centers for Medicare and Medicaid Services |
| CPT4 | Current Procedural Terminology version 4 | American Medical Association |
| NDC | National Drug Code | FDA |
| ATC | WHO Anatomical Therapeutic Chemical Classification | WHO |
| CVX | CDC Vaccine Administered CVX (administration) | NCIRD |
| MedDRA | Medical Dictionary for Regulatory Activities | MSSO |
| UCUM | Unified Code for Units of Measure | Regenstrief Institute |
| SPL | Structured Product Labeling | FDA |

Use tools like [WhiteRabbit](https://github.com/OHDSI/WhiteRabbit) to scan your raw data and Rabbit-In-A-Hat to design the mapping (ETL) into the OMOP format.

"Bitten by a goose..."

| Vocabulary | Concept Code/Name | Domain | Class |
|------------|-------------------|--------|-------|
| SNOMED | 226965007 / Goose | Observation | Substance |
