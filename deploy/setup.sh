#!/usr/bin/env bash
# Writes Ad Bandit's private settings on a server. Asks for the two secrets without showing them.
# Run it once. To change a secret later, edit private/app.env and run: docker compose up -d
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

if [[ -e private/app.env ]]; then
  echo "private/app.env already exists, so nothing was changed."
  exit 0
fi

# The two IDs are not secret, so they can also be given as environment variables.
google_id=${ADBANDIT_GOOGLE_CLIENT_ID:-}
[[ -n $google_id ]] || read -rp "Google client ID: " google_id
read -rsp "Google client secret (nothing shows while you paste): " google_secret; echo
meta_id=${ADBANDIT_META_APP_ID:-}
[[ -n $meta_id ]] || read -rp "Meta app ID: " meta_id
read -rsp "Meta app secret (nothing shows while you paste): " meta_secret; echo
for value in "$google_id" "$google_secret" "$meta_id" "$meta_secret"; do
  if [[ ! $value =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "One of these is empty or has unexpected characters. Nothing was saved; please run it again."
    exit 1
  fi
done

password=$(openssl rand -hex 24)
mkdir -p private
cat > private/database.env <<END
POSTGRES_USER=adbandit_owner
POSTGRES_DB=adbandit
POSTGRES_PASSWORD=$password
END
# localhost:8000 is where the owner's own computer reaches this server through SSH.
cat > private/app.env <<END
ADBANDIT_DATABASE_URL=postgresql+psycopg://adbandit_owner:$password@database:5432/adbandit
ADBANDIT_TOKEN_KEYS=$(openssl rand -base64 32 | tr '+/' '-_')
ADBANDIT_AUTH_DEV_SECRET=$(openssl rand -hex 32)
ADBANDIT_PUBLIC_URL=http://localhost:8000
ADBANDIT_WEB_APP_URL=http://localhost:8000
ADBANDIT_GOOGLE_CLIENT_ID=$google_id
ADBANDIT_GOOGLE_CLIENT_SECRET=$google_secret
ADBANDIT_META_APP_ID=$meta_id
ADBANDIT_META_APP_SECRET=$meta_secret
END
echo "Saved. Start Ad Bandit with: docker compose up -d --build"
