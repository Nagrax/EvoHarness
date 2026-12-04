import subprocess
from pathlib import Path


def test_authenticated_storage_and_api_routing_in_browser_vm(tmp_path):
    html = (Path(__file__).parents[1] / "frontend/index.html").read_text(encoding="utf-8")
    code = html[html.index("const workspacePrefix="):html.index("async function fetchJson(")]
    harness = r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
function storage(){const m=new Map([['evo.api','legacy-secret'],['evo.sessions','legacy-titles']]);return {getItem:k=>m.get(k)||null,setItem:(k,v)=>m.set(k,v),removeItem:k=>m.delete(k),key:i=>[...m.keys()][i],get length(){return m.size}}}
const raw=storage();const requests=[];
const context={URL,Headers,localStorage:raw,sessionStorage:storage(),location:{href:'https://test.invalid/workspace/',origin:'https://test.invalid',replace(){},reload(){}},fetch:async(url,init)=>{requests.push({url:String(url),headers:init.headers});return {status:200}}};
vm.createContext(context);
vm.runInContext(SOURCE,context);
(async()=>{
assert.equal(vm.runInContext("localStore.getItem('evo.api')",context),null);
vm.runInContext("managedWorkspace={tenant:'workspace',subject:'a'};localStore.setItem('evo.api','private-a');localStore.setItem('evo.sessions','titles-a')",context);
vm.runInContext("managedWorkspace={tenant:'workspace',subject:'b'}",context);
assert.equal(vm.runInContext("localStore.getItem('evo.api')",context),null);
vm.runInContext("localStore.setItem('evo.api','private-b');localStore.setItem('evo.note.2026-12-04','saved note');localStore.clearCurrent()",context);
assert.equal(vm.runInContext("localStore.getItem('evo.api')",context),null);
assert.equal(vm.runInContext("localStore.getItem('evo.note.2026-12-04')",context),'saved note');
vm.runInContext("managedWorkspace={tenant:'workspace',subject:'a'}",context);
assert.equal(vm.runInContext("localStore.getItem('evo.api')",context),'private-a');
assert.equal(raw.getItem('evo.api'),'legacy-secret');
await vm.runInContext("apiFetch('/api/history?session_id=same')",context);
assert.equal(requests[0].url,'https://test.invalid/workspace/api/access/chat/history?session_id=same');
assert.equal(requests[0].headers.get('X-Workspace-Subject'),'a');
assert.equal(requests[0].headers.get('Authorization'),null);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    import json
    script = tmp_path / "storage.cjs"
    script.write_text(harness.replace("SOURCE", json.dumps(code)), encoding="utf-8")
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
