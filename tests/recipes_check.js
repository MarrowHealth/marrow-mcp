// Execute only the bundled examples in a synthetic sheet.
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path")
const assert = require("node:assert/strict")
const read = name => fs.readFileSync(path.join(__dirname, "../recipes", name + ".md"), "utf8").split(String.fromCharCode(96).repeat(3))[1].split("\n").slice(1).join("\n")
const fields = JSON.parse(read("n8n")).nodes[1].parameters.assignments.assignments
const flat = {rows:[{metric:"body_mass",date:"2026-12-01",value:70,units:"kg"},
                    {metric:"step_count",date:"2026-12-02",value:1234,units:"count"}]}
const nested = {data:{metrics:flat.rows.map(r => ({name:r.metric,units:r.units,data:[{date:r.date,qty:r.value}]}))}}
function evaluate(body) {
  return fields.slice(0,2).map(f => vm.runInNewContext(f.value.slice(3,-2), {$json:{body}}, {timeout:100}))
}
assert.deepEqual(evaluate(flat), ["2026-12-02",1234])
assert.deepEqual(evaluate(nested), ["2026-12-02",1234])
assert.deepEqual(evaluate({rows:[]}), [null,null])
const rows = []
let formula = false
const tab = {
  getLastRow:()=>rows.length, appendRow:r=>rows.push(r),
  getRange:(i,_,n)=>({getValues:()=>rows.slice(i-1,i-1+n),
    getFormulas:()=>rows.map(()=>[formula ? "=A1" : ""]),
    setValues:rs=>rows.splice(i-1,n,...rs)})
}
const ctx = vm.createContext({
  SpreadsheetApp:{getActiveSpreadsheet:()=>({getSheetByName:()=>tab}),flush:()=>{}},
  LockService:{getScriptLock:()=>({waitLock:()=>{},releaseLock:()=>{}})},
  ContentService:{MimeType:{JSON:"json"},createTextOutput:text=>({setMimeType:()=>JSON.parse(text)})}
})
vm.runInContext(read("apps-script").replace("change-me-to-a-long-random-string","synthetic"),ctx,{timeout:150})
function send(body) {
  ctx.data = JSON.stringify(body)
  return vm.runInContext("doPost({parameter:{key:SECRET},postData:{contents:data}})",ctx,{timeout:150})
}
for (const payload of [nested,flat,nested]) assert.equal(send(payload).rows,2)
assert.equal(rows.length,3)
flat.rows[1].value = 0
assert.equal(send(flat).ok,true)
assert.equal(rows[2][4],0)
assert.equal(send({data:{workouts:[{}]}}).ok,false)
assert.equal(send({rows:[]}).ok,false)
assert.equal(send({marrow_test:true}).probe,true)
formula = true
assert.equal(send(flat).ok,false)
assert.equal(rows.length,3)
console.log("PASS n8n and Apps Script")
