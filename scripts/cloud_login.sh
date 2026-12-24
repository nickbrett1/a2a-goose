#!/bin/bash
set -e

# Determine the directory where this script is located
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The project root directory is one level up from the scripts directory
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# Change to the project root directory so that relative paths work correctly
cd "$PROJECT_ROOT"

# Doppler login first: it is the critical path for goose (and the wrangler /
# google-cloud sections below depend on it). Tailscale is optional SSH access
# and its interactive 'tailscale up' prompt must not block the rest.

# Doppler login/setup
if command -v doppler &> /dev/null; then
  if doppler whoami &> /dev/null 2>&1; then
    echo "✅ Already logged in to Doppler."
  else
    echo "INFO: Logging into Doppler (browser flow)..."
    echo "      If a browser does not open, copy the URL and auth code printed above into"
    echo "      your browser to complete the login, then return here."
    if doppler login --no-check-version --yes; then
      echo "✅ Doppler login successful."
      if doppler setup --no-interactive --project a2a-goose --config dev; then
        echo "✅ Doppler project a2a-goose/dev configured."
      else
        echo "WARN: doppler setup failed for a2a-goose/dev - the project may not"
        echo "      exist yet. Create it at https://dashboard.doppler.com, then run:"
        echo "      doppler setup --no-interactive --project a2a-goose --config dev"
      fi
    else
      echo "❌ Doppler login did not complete. Re-run this script (or 'doppler login'),"
      echo "   or authenticate with a service token:  export DOPPLER_TOKEN=dp.st.<token>"
    fi
  fi
else
  echo "⚠️  Doppler CLI not found. Skipping Doppler login - run 'goose' after the"
  echo "    devcontainer post-create setup finishes, or install the CLI manually."
fi

# Tailscale login
if command -v tailscale &> /dev/null; then
  if ! pgrep -x tailscaled > /dev/null; then
    echo "INFO: Starting Tailscale daemon..."
    sudo tailscaled --state=/var/lib/tailscale/tailscaled.state > /dev/null 2>&1 &
    sleep 2
  fi
  if ! sudo tailscale status &> /dev/null; then
    echo "INFO: Logging into Tailscale..."
    # Mint a short-lived tagged+ephemeral key with the tailnet OAuth client
    # (TS_OAUTH_CLIENT_ID / TS_OAUTH_CLIENT_SECRET live in Doppler common/dev),
    # so devcontainers join as tag:dev with key expiry already off.
    TS_OAUTH_CLIENT_ID="${TS_OAUTH_CLIENT_ID:-$(doppler secrets get TS_OAUTH_CLIENT_ID --plain -p common -c dev 2>/dev/null || true)}"
    TS_OAUTH_CLIENT_SECRET="${TS_OAUTH_CLIENT_SECRET:-$(doppler secrets get TS_OAUTH_CLIENT_SECRET --plain -p common -c dev 2>/dev/null || true)}"
    TS_AUTHKEY=""
    if [ -n "$TS_OAUTH_CLIENT_ID" ] && [ -n "$TS_OAUTH_CLIENT_SECRET" ]; then
      # OAuth clients cannot use basic auth on the REST API (404); exchange the
      # id/secret for a short-lived bearer token first (form-encoded).
      TS_TOKEN=$(curl -sS -m 20 -X POST https://api.tailscale.com/api/v2/oauth/token \
        -d "client_id=$TS_OAUTH_CLIENT_ID" \
        -d "client_secret=$TS_OAUTH_CLIENT_SECRET" \
        -d "grant_type=client_credentials" \
        | python3 -c 'import sys,json;print(json.load(sys.stdin).get("access_token",""))' 2>/dev/null || true)
      if [ -n "$TS_TOKEN" ]; then
        TS_AUTHKEY=$(curl -sS -m 20 -X POST https://api.tailscale.com/api/v2/tailnet/-/keys \
          -H "Authorization: Bearer $TS_TOKEN" -H 'Content-Type: application/json' \
          -d '{"capabilities":{"devices":{"create":{"reusable":false,"ephemeral":true,"preauthorized":true,"tags":["tag:dev"]}}}}' \
          | python3 -c 'import sys,json;print(json.load(sys.stdin).get("key",""))' 2>/dev/null || true)
      fi
    fi
    if [ -n "$TS_AUTHKEY" ]; then
      echo "INFO: tailscale login with OAuth-minted key (tag:dev, ephemeral)"
      sudo tailscale up --hostname=a2a-goose --auth-key="$TS_AUTHKEY"
    else
      echo "WARN: no OAuth key (TS_OAUTH_CLIENT_* in Doppler common/dev) - interactive login"
      sudo tailscale up --hostname=a2a-goose
    fi
  else
    echo "✅ Already logged in to Tailscale."
  fi
fi








echo "Cloud login script finished."
