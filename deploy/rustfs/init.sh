#!/bin/sh
# One-shot, idempotent: bucket, versioning and a read-only key for tile server and consumers.
set -eu
until rc alias set s3 http://rustfs:9000 "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY" >/dev/null 2>&1 \
      && rc ls s3 >/dev/null 2>&1; do
  echo "waiting for rustfs"; sleep 2
done
rc bucket create "s3/$BUCKET"
rc bucket version enable "s3/$BUCKET"      # --force reruns overwrite keys; old versions are kept
cat > /tmp/readonly.json <<POLICY
{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
 "Action":["s3:GetObject","s3:ListBucket","s3:GetBucketLocation"],
 "Resource":["arn:aws:s3:::$BUCKET","arn:aws:s3:::$BUCKET/*"]}]}
POLICY
rc admin user add s3 "$READ_ACCESS_KEY" "$READ_SECRET_KEY"
rc admin policy create s3 envwatch-read /tmp/readonly.json
rc admin policy attach s3 envwatch-read --user "$READ_ACCESS_KEY"
echo "rustfs ready"
