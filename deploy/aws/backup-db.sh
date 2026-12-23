#!/bin/bash
# Nightly database backup to S3 (kept 30 days by the bucket's lifecycle rule)
set -euo pipefail
cd /opt/crp
STAMP=$(date -u +%Y-%m-%dT%H%M%SZ)
docker compose exec -T db pg_dump -U crp -d crp -Fc \
  | aws s3 cp - "s3://crp-backups-597078796282/db/crp-$STAMP.dump" --region us-east-2 --only-show-errors
echo "Backed up crp-$STAMP.dump"
