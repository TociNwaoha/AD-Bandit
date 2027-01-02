#!/usr/bin/env bash
# Writes the settings of the public page. Needs deploy/setup.sh to have been run. Holds no secrets.
# Run it again to change the address, the name or the contact email.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

[[ -e private/app.env ]] || { echo "Run deploy/setup.sh first."; exit 1; }
address=${1:-}
[[ -n $address ]] || read -rp "Web address, for example ads.example.com: " address
operator=${2:-}
[[ -n $operator ]] || read -rp "Business name for the privacy policy: " operator
contact=${3:-}
[[ -n $contact ]] || read -rp "Public contact email: " contact
if [[ ! $address =~ ^[a-z0-9-]+(\.[a-z0-9-]+)+$ || ! $contact =~ ^[^@[:space:]]+@[^@[:space:]]+\.[a-zA-Z]+$ ||
  ! $operator =~ ^[[:alnum:]][[:alnum:]\ .,\&-]*$ ]]; then
  echo "One of these does not look right. Nothing was saved; please run it again."
  exit 1
fi

# These override private/app.env for the public page only.
cat > private/public.env <<END
ADBANDIT_ENVIRONMENT=production
ADBANDIT_AUTH_DEV_SECRET=
ADBANDIT_ENABLE_SIMULATED_NETWORK=false
ADBANDIT_PUBLIC_URL=https://$address
ADBANDIT_WEB_APP_URL=https://$address
ADBANDIT_OPERATOR_NAME=$operator
ADBANDIT_CONTACT_EMAIL=$contact
END
# Makes every later "docker compose" command here include the public page.
touch .env
grep -qx 'COMPOSE_PROFILES=public' .env || echo 'COMPOSE_PROFILES=public' >> .env

cat <<END
Saved. Next:
1. Start it: docker compose up -d --build
2. Point the web server for https://$address at 127.0.0.1:8711 (see deploy/nginx.example.conf).
3. Open your account, keeping what the private page already connected:
   docker compose run --rm web adbandit-admin claim-local <your email>
4. Add https://$address/v1/oauth/google/callback at Google and https://$address/v1/oauth/meta/callback
   at Meta as redirect addresses.
END
