"""Editor saves use object scope, independently from the library filter."""
from test_linger_alignment import run_node


def test_all_spaces_view_keeps_the_open_documents_business_scope():
    run_node(r'''
$('#knSpace').value='';
begin({doc_id:'a',title:'Bound page',content:'Body',revision:1,org_id:'org-a',space_id:'space-owned'});
input('updated');assert.equal(await ctx.docEditorFlush(),true);
assert.equal(calls[0].payload.org_id,'org-a');
assert.equal(calls[0].payload.space_id,'space-owned');
assert.equal(calls[0].payload.expected_revision,1);
''')


def test_empty_object_scope_does_not_become_the_selected_filter_scope():
    run_node(r'''
$('#knSpace').value='space-filter';
begin({doc_id:'a',title:'Unscoped page',content:'Body',revision:1,org_id:'',space_id:''});
input('updated');assert.equal(await ctx.docEditorFlush(),true);
assert.equal(calls[0].payload.org_id,'');assert.equal(calls[0].payload.space_id,'');
''')


def test_new_page_uses_the_current_creation_scope():
    run_node(r'''
$('#knSpace').value='space-create';
begin({title:'New page',content:'Body'});
input('new content');assert.equal(await ctx.docEditorFlush(),true);
assert.equal(calls[0].payload.org_id,'org-a');
assert.equal(calls[0].payload.space_id,'space-create');
assert.equal(calls[0].payload.doc_id,'');
assert.equal(calls[0].payload.expected_revision,undefined);
''')
