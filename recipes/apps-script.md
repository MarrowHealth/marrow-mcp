# Google Sheets through Apps Script

Choose Health metrics, Daily and JSON. Rows and Nested both work. This
recipe updates a metric and day on replay. Use a separate tab for each
person. Back up an existing tab before switching versions. Resolve any
duplicate metric and date pairs before retrying.
Open the spreadsheet, Extensions, Apps Script, replace `Code.gs` with:

```javascript
const SHEET_NAME = 'Marrow'
const SECRET = 'change-me-to-a-long-random-string'

function doPost(e) {
  const reply = obj => ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON)
  const reject = error => reply({ok:false, error})
  if (!SECRET || SECRET.startsWith('change-me-') || e.parameter.key !== SECRET) return reject('forbidden')
  let body
  try { body = JSON.parse(e.postData.contents) } catch (_) { return reject('Expected JSON') }
  if (body?.marrow_test === true) return reply({ok:true, probe:true})
  const bad = 'Select daily health metrics and JSON'
  const points = new Map()
  const now = new Date()
  function add(metric, units, date, qty, extra) {
    if (typeof metric !== 'string' || !/^[a-z0-9_]+$/.test(metric) ||
        typeof units !== 'string' || units.startsWith('=') ||
        typeof date !== 'string' || !/^\d{4}-\d\d-\d\d$/.test(date) ||
        !(Number.isFinite(qty) || (qty == null && Object.keys(extra).length))) throw Error(bad)
    const key = metric + '|' + date
    const row = [now, metric, units, date, qty ?? '', Object.keys(extra).length ? JSON.stringify(extra) : '']
    if (points.has(key) && JSON.stringify(points.get(key)) !== JSON.stringify(row)) throw Error(bad)
    points.set(key, row)
  }
  try {
    if (Array.isArray(body?.rows) && (!body.kind || body.kind === 'metrics')) {
      for (const {metric, units, date, value, ...extra} of body.rows) add(metric, units, date, value, extra)
    } else if (Array.isArray(body?.data?.metrics)) {
      for (const m of body.data.metrics) {
        if (!Array.isArray(m.data)) return reject(bad)
        for (const {date, qty, ...extra} of m.data) {
          if (m.source) extra.source = m.source
          add(m.name, m.units, date, qty, extra)
        }
      }
    } else return reject(bad)
  } catch (_) { return reject(bad) }
  if (!points.size) return reject(bad)
  const lock = LockService.getScriptLock()
  lock.waitLock(20000)
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet()
    const sheet = ss.getSheetByName(SHEET_NAME) || ss.insertSheet(SHEET_NAME)
    const header = ['received_at', 'metric', 'units', 'date', 'qty', 'extra']
    if (!sheet.getLastRow()) sheet.appendRow(header)
    const range = sheet.getRange(1, 1, sheet.getLastRow(), 6)
    const rows = range.getValues()
    const formulas = range.getFormulas()
    if (JSON.stringify(rows[0]) !== JSON.stringify(header)) return reject('Check the Marrow header')
    const matches = new Map()
    for (const [i, row] of rows.entries()) {
      const day = row[3] instanceof Date ? Utilities.formatDate(row[3], ss.getSpreadsheetTimeZone(), 'yyyy-MM-dd') : row[3]
      const key = row[1] + '|' + day
      if (!points.has(key)) continue
      if (matches.has(key) || formulas[i].some(Boolean)) return reject('Check duplicates or formulas')
      matches.set(key, i + 1)
    }
    const fresh = []
    for (const [key, row] of points) {
      if (matches.has(key)) sheet.getRange(matches.get(key), 1, 1, 6).setValues([row])
      else fresh.push(row)
    }
    if (fresh.length) sheet.getRange(rows.length + 1, 1, fresh.length, 6).setValues(fresh)
    SpreadsheetApp.flush()
    return reply({ok:true, rows:points.size})
  } finally { lock.releaseLock() }
}
```

Deploy:

1. Save. Deploy, New deployment, the gear next to Select type, Web app.
2. Execute as: Me. Who has access: Anyone. Deploy, approve the permission
   prompt once. Anyone can only call `doPost`, never read the sheet.
3. Copy the Web app URL (it ends in `/exec`). Paste it into Marrow as
   `https://script.google.com/macros/s/<id>/exec?key=<SECRET>`.
4. After every code edit: Deploy, Manage deployments, the pencil, Version:
   New version, Deploy. `/exec` keeps serving the old version until you do.

Notes: `doPost` never sees request headers, so Marrow's `Authorization`
header is invisible here, hence the `?key=` query secret. `/exec` answers a
POST with a redirect. Check the sheet and the JSON response on the first run.
A successful HTTP response alone cannot verify delivery. A response with
ok set to false means the request was rejected. Samples, workouts and
meals require separate receivers.

Source: the Apps Script web apps guide, verified 2026-10-22.
