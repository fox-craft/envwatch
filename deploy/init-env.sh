#!/bin/sh
# Writes deploy/.env with random secrets. Never overwrites an existing one.
set -eu
cd "$(dirname "$0")"
[ -e .env ] && { echo ".env already exists, left as it is"; exit 0; }
secret() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32; }
umask 077
sed -e "s/^ENVWATCH_DB_PASSWORD=.*/ENVWATCH_DB_PASSWORD=$(secret)/" \
    -e "s/^S3_SECRET_KEY=.*/S3_SECRET_KEY=$(secret)/" \
    -e "s/^S3_READ_SECRET_KEY=.*/S3_READ_SECRET_KEY=$(secret)/" .env.example > .env
echo "wrote $PWD/.env"
