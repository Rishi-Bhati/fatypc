#!/usr/bin/env bash
# Started by the systemd unit (see install.sh). Needs PUBLIC_URL, the https URL your tunnel serves.
cd "$(dirname "$0")"
: "${PUBLIC_URL:?set PUBLIC_URL, for example https://mcp.example.com}"
exec "$PWD/.venv/bin/python" server.py
