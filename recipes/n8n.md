# n8n

A Webhook node that receives Marrow's POST and an Edit Fields node that
pulls the day, the steps and a timestamp out of it. Chain whatever you like
after it (a database node, Google Sheets, a message).

Import this workflow (three-dot menu, Import from File, or paste it):

```json
{
  "name": "Marrow Apple Health in",
  "nodes": [
    {
      "parameters": {
        "httpMethod": "POST",
        "path": "marrow-health",
        "authentication": "none",
        "responseMode": "onReceived",
        "options": {}
      },
      "name": "Webhook",
      "type": "n8n-nodes-base.webhook",
      "typeVersion": 2,
      "position": [0, 0],
      "webhookId": "3f0b6f0e-5c0a-4d4e-9d7a-0a1b2c3d4e5f"
    },
    {
      "parameters": {
        "assignments": {
          "assignments": [
            { "id": "a1", "name": "day", "type": "string",
              "value": "={{ ($json.body.rows?.filter(r => r.metric === 'step_count').map(r => ({date:r.date,qty:r.value})) ?? $json.body.data?.metrics?.find(m => m.name === 'step_count')?.data ?? []).filter(r => r.date && Number.isFinite(r.qty)).sort((a,b) => a.date.localeCompare(b.date)).at(-1)?.date ?? null }}" },
            { "id": "a2", "name": "steps", "type": "number",
              "value": "={{ ($json.body.rows?.filter(r => r.metric === 'step_count').map(r => ({date:r.date,qty:r.value})) ?? $json.body.data?.metrics?.find(m => m.name === 'step_count')?.data ?? []).filter(r => r.date && Number.isFinite(r.qty)).sort((a,b) => a.date.localeCompare(b.date)).at(-1)?.qty ?? null }}" },
            { "id": "a3", "name": "received_at", "type": "string",
              "value": "={{ $now.toISO() }}" }
          ]
        },
        "includeOtherFields": false,
        "options": {}
      },
      "name": "Edit Fields",
      "type": "n8n-nodes-base.set",
      "typeVersion": 3.4,
      "position": [240, 0]
    }
  ],
  "connections": {
    "Webhook": { "main": [[ { "node": "Edit Fields", "type": "main", "index": 0 } ]] }
  },
  "settings": { "executionOrder": "v1" }
}
```

Steps:

1. Open the Webhook node, set Authentication to Header Auth and create a
   Header Auth credential (name `Authorization`, value `Bearer <secret>`).
   Credentials never travel in workflow JSON, so this step is by hand. Add
   the same header in the Marrow automation.
2. Listen for test event, then Run now in Marrow within two minutes.
3. Publish the workflow and paste the Production URL
   (`https://<n8n-host>/webhook/marrow-health`, not `/webhook-test/`) into
   Marrow. Production runs show under Executions, not in the editor.
4. Pick daily health metrics in JSON, with steps selected. Rows and Nested
   both work. The fields use the same latest dated step reading. Without
   one both fields are null. Filter those items out before saving anything.
5. To process every record, use Split Out on body.rows for Rows or on
   body.data.metrics and then data for Nested. Use metric and date as the
   destination key so a repeat updates the same day.

The payload sits at `$json.body`. Sources: the n8n Webhook node docs and
the Webhook and Set node sources (Webhook up to 2.2, Set up to 3.5),
verified 2026-10-22.
