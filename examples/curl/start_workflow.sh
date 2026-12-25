#!/usr/bin/env bash
# Start a workflow through the approved Conductor control API.
# Inputs: CONDUCTOR_CONTROL_URL, CONDUCTOR_USERNAME, CONDUCTOR_PASSWORD, WORKFLOW, PAYLOAD_FILE.
set -euo pipefail

: "${CONDUCTOR_CONTROL_URL:?set CONDUCTOR_CONTROL_URL}"
: "${CONDUCTOR_USERNAME:?set CONDUCTOR_USERNAME}"
: "${CONDUCTOR_PASSWORD:?set CONDUCTOR_PASSWORD}"
: "${WORKFLOW:?set WORKFLOW}"
PAYLOAD_FILE="${1:-../requests/sql_extract.json}"
REQUEST_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("request_id",""))' "${PAYLOAD_FILE}")"

curl -fsS --http1.1 \
  --user "${CONDUCTOR_USERNAME}:${CONDUCTOR_PASSWORD}" \
  -H 'Content-Type: application/json' \
  --data-binary "@${PAYLOAD_FILE}" \
  "${CONDUCTOR_CONTROL_URL}/workflow/${WORKFLOW}?version=1&correlationId=${REQUEST_ID}"
