# curl examples

These examples target an approved Conductor control/admin identity. Keep
credentials out of shell history and process listings by reading them from a
protected environment variable or credential helper.

```bash
export CONDUCTOR_CONTROL_URL="https://conductor.hecvncomex.com/api"
read -rsp "Conductor password: " CONDUCTOR_PASSWORD; echo

# Start the extract workflow with correlation metadata.
curl -fsS --http1.1 -u "$CONDUCTOR_USERNAME:$CONDUCTOR_PASSWORD" \
  -H 'Content-Type: application/json' \
  --data-binary @../requests/sql_extract.json \
  "$CONDUCTOR_CONTROL_URL/workflow/comex_sql_extract_async?version=1&correlationId=req-2026-001"

# Poll status by workflow id (never include tasks in routine polls).
curl -fsS --http1.1 -u "$CONDUCTOR_USERNAME:$CONDUCTOR_PASSWORD" \
  "$CONDUCTOR_CONTROL_URL/workflow/<workflow-id>?includeTasks=false"
```

The worker gateway (`https://worker.hecvncomex.com/api`) is deliberately limited
to polling/updating worker tasks. Do not send workflow starts or metadata
requests there.
