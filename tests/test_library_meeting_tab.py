"""EH-04: the library's Meeting tab must reflect the real meeting API.

The audit found the library filter overflowing its real data capability: "与我共享"
was a fixed empty string with no share query behind it, and "会议" was a fixed
"还没有接入" message even though /api/meetings existed and worked.

Two different situations must not be collapsed:

- sharing has **no** backend model at all (``user_docs`` explicitly says user
  pages have no sharing grant yet) — a hardcoded empty state there is honest;
- meetings **have** a real endpoint that returns ok:true with a list — showing
  "not connected" is a lie the user cannot distinguish from a broken feature.

These tests pin the second case: the page must render what the API says, and must
distinguish "no meetings in this window" from "the meeting API refused".
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FRONTEND = REPO / "frontend" / "index.html"


def test_meeting_tab_does_not_hardcode_a_not_connected_message():
    html = FRONTEND.read_text(encoding="utf-8")
    # The old lie: a fixed sentence claiming meetings were never integrated.
    assert "会议记录还没有接入。接入后这里会按时间列出每场会议。" not in html, (
        "the meeting tab still hardcodes 'not connected' while /api/meetings works"
    )


def test_meeting_tab_calls_the_real_endpoint():
    html = FRONTEND.read_text(encoding="utf-8")
    # Find the meetings branch of renderLibrary and assert it fetches the API.
    marker = "knMode==='meetings'"
    idx = html.find(marker)
    assert idx >= 0, "meeting branch not found"
    branch = html[idx:idx + 1400]
    assert "/api/meetings" in branch, (
        "the meeting branch must read /api/meetings, not a fixed message"
    )


def test_meeting_branch_runs_and_renders_api_rows():
    """Execute the branch with a stubbed API and check it renders the meetings."""
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const start=html.indexOf('async function renderLibrary(');
const end=html.indexOf('function renderKnRecent(');
assert(start>=0 && end>start, 'renderLibrary not found');
const source=html.slice(start,end);

const calls=[];
const box={innerHTML:'',textContent:''};
const ctx={
  libraryRenderSequence:0, knMode:'meetings', knApplyView:null, libCurrentFolder:'',
  managedWorkspace:null,
  orgId:()=>'org-a',
  $:(sel)=> sel==='#knBody'?box: (sel==='#knSpace'?{options:{length:1},value:'space-1',dataset:{org:'org-a'}}:{innerHTML:''}),
  document:{querySelector(){return null}},
  fetchJson:async(path)=>{calls.push(path);
    if(path.startsWith('/api/meetings')) return {ok:true,data:{days:7,meetings:[
      {meeting_id:1,topic:'周会',start_time:'1764556800'}]}};
    if(path.startsWith('/api/work/org')) return {ok:true,data:{spaces:[{space_id:'space-1',title:'S'}]}};
    return {ok:true,data:{items:[],total:0}};},
  loadDocsTree:async()=>({items:[],total:0}),
  renderKnRecent:()=>{}, renderSearchTab:()=>{},
  esc:(s)=>String(s), esc2:(s)=>String(s), skList:()=>'',
  Option:function(a,b){this.text=a;this.value=b;},
};
vm.createContext(ctx);vm.runInContext(source,ctx);
ctx.renderLibrary().then(()=>{
  assert(calls.some(p=>p.startsWith('/api/meetings')),'must call /api/meetings');
  assert(box.innerHTML.includes('周会'),'must render the meeting topic: '+box.innerHTML);
  assert(!box.innerHTML.includes('还没有接入'),'must not claim not connected');
  console.log('OK');
}).catch(e=>{console.error('FAIL',e.message);process.exit(1)});
'''
    result = subprocess.run(["node", "-e", script, str(FRONTEND)],
                            capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, (result.stdout or "") + (result.stderr or "")


def test_sharing_still_has_no_backend_and_says_nothing_misleading():
    """Sharing has no model — the empty state must not promise a feature."""
    from evoharness.work import user_docs
    source = Path(user_docs.__file__).read_text(encoding="utf-8")
    assert "no sharing grant yet" in source, (
        "if a sharing model is added, update the shared tab and this test together"
    )
    html = FRONTEND.read_text(encoding="utf-8")
    # The current sentence is accurate (there is nothing shared); it must not
    # claim the feature exists.
    assert "还没有与你共享的文档" in html
