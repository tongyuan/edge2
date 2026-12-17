# SI-1.1.0 Structural Development alert cutover

The revised schema 034 candidate uses the existing Structural Development release record. Apply the accepted 032 → 033 → 034 sequence and retain the previously rehearsed webhook spool, rollback and CEL acceptance gates. This correction adds no migration.

Once the revised app and CEL publisher are healthy at the same pinned image and the webhook spool and CEL backlog are drained, run the following as the designated release operator during the separately authorized deployment window:

```bash
set -euo pipefail
: "${EDGE2_APP_IMAGE:?Set the verified digest-qualified app and publisher image}"
docker run --rm --platform linux/amd64 --network none --entrypoint cat "$EDGE2_APP_IMAGE" \
  /app/scripts/authorize_structural_development_si_1_1.sql |
  docker compose exec -T edge2-db psql -X -v ON_ERROR_STOP=1 -U edge2 -d edge2
```

Record the UTC timestamp returned by the script. A repeated run reports the same cutoff. The script requires schema 034 and the existing SI-1.0.0 authorization. It only updates the release record and preserves preferences, evidence, and all prior eligibility decisions. A notification requires a confirmed HH, HL, LH or LL tied to a forward webhook, with occurrence and first-known timestamps at or after the cutoff, and a published CEL capture. A published capture can still carry a partial historical lineage. The canonical provenance is retained.

Before and after activation, compare the existing ineligible Structural Development records against the outbox and require zero new rows for those identities. Verify the release row, unchanged preferences, published frontier, and independent notification identities when a genuine qualifying event occurs. The managed publisher retries persisted deliveries within the existing attempt limit.

If a mandatory check fails, stop the rollout. Disable the Structural Development release record in a separately authorized rollback to prevent future SI-1.1.0 projections, keeping operator preferences and already persisted notifications intact. Use the existing schema 034 fix-forward or restore procedure and preserve the current CEL tail and webhook spool. An already delivered notification cannot be recalled.
