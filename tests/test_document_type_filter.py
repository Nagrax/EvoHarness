"""Type filtering follows MIME facts and keeps folders navigable."""
from pathlib import Path
import subprocess


def test_document_filter_uses_mime_without_guessing_titles():
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const source=html.slice(html.indexOf('function knFileKind('),html.indexOf('async function loadDocsTree('));
const nodes={'#knFileType':{value:'markdown'},'#knSortBy':{value:'name'}};
const ctx={$:id=>nodes[id]};vm.createContext(ctx);vm.runInContext(source,ctx);
const input=[{doc_id:'md',title:'项目笔记',content_type:'text/markdown'},
 {doc_id:'misleading',title:'report.pdf',content_type:'text/markdown; charset=UTF-8'},
 {doc_id:'pdf',title:'report',content_type:'application/pdf'},
 {doc_id:'folder',title:'目录',kind:'folder'},
 {doc_id:'unknown',title:'maybe.md',content_type:'application/octet-stream'}];
const ids=()=>Array.from(ctx.knApplyView(input),x=>x.doc_id).sort();
assert.deepEqual(ids(),['folder','md','misleading']);
nodes['#knFileType'].value='pdf';assert.deepEqual(ids(),['folder','pdf']);
nodes['#knFileType'].value='others';assert.deepEqual(ids(),['folder','unknown']);
nodes['#knFileType'].value='';assert.equal(ids().length,input.length);
assert.equal(input.length,5,'filtering must not mutate the source');
'''
    result = subprocess.run(['node', '-e', script, str(frontend)], capture_output=True,
                            encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
