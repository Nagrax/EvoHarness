"""The connector header has one application tab; work views remain available."""
from html.parser import HTMLParser
from pathlib import Path
import subprocess


def test_connector_header_removes_only_workbench_tab():
    class Page(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tabs = []
            self.ids = {}
            self.in_header = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if attrs.get('id') == 'appFrameBar':
                self.in_header = True
            if attrs.get('id') == 'mobileDock':
                self.in_header = False
            if 'id' in attrs:
                self.ids[attrs['id']] = attrs
            if self.in_header and tag == 'button' and attrs.get('role') == 'tab':
                self.tabs.append(attrs.get('data-view'))

    page = Page()
    page.feed((Path(__file__).resolve().parents[1] / 'frontend/index.html').read_text(encoding='utf-8'))
    assert page.tabs == ['apps']
    assert 'hidden' in page.ids['pnHome']
    assert {'homeView', 'workView', 'approvalView'} <= page.ids.keys()


def test_connector_details_show_only_verified_states_without_fake_actions():
    frontend = Path(__file__).resolve().parents[1] / 'frontend/index.html'
    script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(process.argv[1],'utf8');
const source=html.slice(html.indexOf('function openConnManage('),html.indexOf('/* ═══════════ 组织视图'));
const appended=[];
const ctx={window:{__connCatalog:[{id:'feishu',name:'飞书',state:'configured_unverified',connected:false}]},
 document:{createElement(){return {addEventListener(){},remove(){}}},body:{appendChild(x){appended.push(x)}}},
 APP_LOGO:{},APP_SUMMARY:{feishu:'群消息与会议'},esc:String,$(){return null}};
vm.createContext(ctx);vm.runInContext(source,ctx);ctx.openConnManage('feishu');
assert.match(appended[0].innerHTML,/未验证/);
assert.match(appended[0].innerHTML,/内容类型/);
assert.doesNotMatch(appended[0].innerHTML,/已接入|connAuthorize|connDisconnect|Composio|一键授权/);
ctx.window.__connCatalog[0].state='not_configured';ctx.openConnManage('feishu');
assert.match(appended[1].innerHTML,/未配置/);
'''
    result = subprocess.run(['node', '-e', script, str(frontend)], capture_output=True,
                            encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
