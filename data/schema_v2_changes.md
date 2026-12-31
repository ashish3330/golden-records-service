# Northstar CareOS member export v2 (synthetic)

Synthetic data only. v1 is deprecated at 2026-12-20 23:59 CT.

| v1 field | v2 field |
|---|---|
| mbr_id | member_id |
| first_name / last_name | name.given / name.family |
| sex | gender |
| birth_year | birth_year |
| preferred_language | language |
| phone | contact.phone |
| care_manager | assigned_cm |
| risk_tier | risk.tier |
| open_gaps | gaps (array of {measure, status}) |
| last_contact_at / last_contact_outcome | last_touch.at / last_touch.outcome |
| outreach_opt_out | consent.outreach ("granted" / "revoked") |
| deceased_date | deceased_on |
| (none) | source_updated_at (ISO-8601, UTC) |
| (none) | schema_version ("2") |

Notes: a page has the same pagination envelope as v1. Only gaps with status "open" count as open.