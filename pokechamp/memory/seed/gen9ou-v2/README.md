# gen9ou P0 (memory contract v2)

This is the audited parent store for the bounded evolution pilot. It is a
source bundle, not a mutable live store. Publish it into a content-addressed
snapshot repository before starting a lineage.

- L1/L2 are outside the store and remain immutable.
- L3 is pinned to the Pokémon Showdown commit recorded in `audit.json`.
- Only L4 (`episodes.jsonl`, `guides.json`) and L5 (`skills.json`) may differ in
  child snapshots.
- The five v1 result-only episodes and all three symmetric-key guides are
  quarantined. P0 therefore starts with no injectable L4 records.
- The legacy seed's packed-team provenance is unrecoverable, so none of its L4
  records enter P0. The five remaining active records were re-audited only
  against synthetic public-state fixtures and have no packed-team dependency.
- The active L5 policies include corrected Sucker Punch, Rapid Spin, and Tera
  triggers and their gate audit. `audit.json` pins each complete skill record,
  then resolves every evidence ID to a hash-pinned public source state,
  negative trigger states, and three exact parse/legal/helpful/hard-harm
  redecision responses.

The original `seed/gen9ou` directory is retained only to reproduce v1 frozen
experiments. It must not be used as P0 for a v2 lineage.
