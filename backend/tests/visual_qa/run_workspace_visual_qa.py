"""Repeatable authenticated Chromium visual QA for Serva workspace pages."""
from __future__ import annotations
import json, os, sys, time
from pathlib import Path
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / 'tests' / 'visual_qa' / 'artifacts'
ARTIFACTS.mkdir(parents=True, exist_ok=True)
# Use Flask's test client only to establish a real authenticated app session,
# then transfer that session cookie to Chromium and browse live routes.
sys.path.insert(0, str(ROOT))
os.environ.setdefault('FLASK_ENV', 'testing')
from app import app
from models.user import User
from models.business import Business
with app.app_context():
    user = User.query.first()
    business = Business.query.first()
    if not user or not business:
        raise SystemExit('Visual QA blocked: no first user/business fixture in configured database')
    uid, bid = user.id, business.id
client = app.test_client()
with client.session_transaction() as sess:
    sess['user_id'] = uid
cookie_values = client.get_cookie('session')
if not cookie_values:
    raise SystemExit('Could not establish Flask session cookie from test client')
base = os.getenv('SERVA_QA_BASE_URL', 'http://127.0.0.1:5011').rstrip('/')
paths = {
    'overview': f'/business/{bid}', 'orders': f'/business/{bid}/orders',
    'customers': f'/business/{bid}/customers', 'inbox': f'/business/{bid}/inbox',
    'ai': f'/business/{bid}/ai', 'allergens': f'/business/{bid}/allergens',
    'settings': f'/business/{bid}/settings',
}
viewports = {'desktop': {'width': 1440, 'height': 1000}, 'tablet': {'width': 768, 'height': 1024}, 'mobile': {'width': 390, 'height': 844}}
report = {'base_url': base, 'business_id': bid, 'routes': {}, 'captures': [], 'browser_errors': [], 'failed_requests': [], 'layout_checks': []}
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, executable_path='/home/kamsi/.cache/ms-playwright/chromium-1255/chrome-linux64/chrome', args=['--no-sandbox'])
    for name, path in paths.items():
        route_report = {'path': path, 'viewports': {}}
        for size, vp in viewports.items():
            context = browser.new_context(viewport=vp, device_scale_factor=1)
            context.add_cookies([{'name':'session','value':cookie_values.value,'url':base}])
            page = context.new_page()
            page.on('pageerror', lambda e, route=name, v=size: report['browser_errors'].append({'route':route,'viewport':v,'error':str(e)}))
            page.on('console', lambda m, route=name, v=size: report['browser_errors'].append({'route':route,'viewport':v,'console':m.text}) if m.type=='error' else None)
            page.on('requestfailed', lambda req, route=name, v=size: report['failed_requests'].append({'route':route,'viewport':v,'url':req.url,'error':req.failure}))
            response = page.goto(base+path, wait_until='networkidle', timeout=30000)
            page.screenshot(path=str(ARTIFACTS/f'{name}-{size}.png'), full_page=True, animations='disabled')
            metrics = page.evaluate('''() => {
              const side=document.querySelector('.restaurant-sidebar');
              const main=document.querySelector('.restaurant-admin-main');
              const rect=e=>e?{x:Math.round(e.getBoundingClientRect().x),y:Math.round(e.getBoundingClientRect().y),width:Math.round(e.getBoundingClientRect().width),height:Math.round(e.getBoundingClientRect().height)}:null;
              const overflowEls=[...document.querySelectorAll('body *')].filter(e=>{const r=e.getBoundingClientRect();const scrollParent=e.closest('.restaurant-sidebar-nav, [style*=\"overflow-x:auto\"]');return r.width>0 && (r.right>innerWidth+2 || r.left < -2) && getComputedStyle(e).position!=='fixed' && !scrollParent;}).slice(0,25).map(e=>({tag:e.tagName,cls:String(e.className).slice(0,100),left:Math.round(e.getBoundingClientRect().left),right:Math.round(e.getBoundingClientRect().right),width:Math.round(e.getBoundingClientRect().width)}));
              return {title:document.title,bodyWidth:document.body.scrollWidth,viewportWidth:innerWidth,horizontalOverflow:document.documentElement.scrollWidth>innerWidth+2,sidebar:rect(side),main:rect(main),navLinks:document.querySelectorAll('.restaurant-sidebar a, .workspace-sidebar a, [class*="sidebar"] nav a').length,overflowEls,loadedStyles:[...document.styleSheets].map(s=>s.href).filter(Boolean).filter(h=>h.includes('serva-'))};
            }''')
            route_report['viewports'][size]={'status':response.status if response else None,'url':page.url,'metrics':metrics}
            report['captures'].append(f'{name}-{size}.png')
            report['layout_checks'].append({'route':name,'viewport':size,'horizontal_overflow':metrics['horizontalOverflow'],'overflow_elements':metrics['overflowEls']})
            context.close()
        report['routes'][name]=route_report
    browser.close()
(ARTIFACTS/'report.json').write_text(json.dumps(report,indent=2))
summary={'route_count':len(paths),'viewport_count':len(viewports),'screenshots':len(report['captures']),'statuses':{n:{v:d['status'] for v,d in r['viewports'].items()} for n,r in report['routes'].items()},'overflow_pages':[x for x in report['layout_checks'] if x['horizontal_overflow']],'browser_error_count':len(report['browser_errors']),'failed_request_count':len(report['failed_requests']),'report':str(ARTIFACTS/'report.json'),'artifacts':str(ARTIFACTS)}
print(json.dumps(summary,indent=2))
if any(status != 200 for r in report['routes'].values() for status in [v['status'] for v in r['viewports'].values()]): sys.exit(2)
