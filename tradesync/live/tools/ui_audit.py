# -*- coding: utf-8 -*-
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import NoAlertPresentException
import time, sys
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
# Resolved from this file, not hardcoded: it pointed at a second checkout
# that no longer exists.
from pathlib import Path
URL = (Path(__file__).resolve().parents[1] / "web" / "dashboard.html").as_uri()
o = Options(); o.add_argument("--headless=new")
d = webdriver.Chrome(options=o); d.set_window_size(1500,950)
try: d.get(URL)
except Exception: pass
for _ in range(3):
    try:
        a=d.switch_to.alert; a.send_keys("k"); a.accept(); time.sleep(.3)
    except NoAlertPresentException: break
time.sleep(2.5)

CHK = r"""
const out={body:0,off:[],blocked:[],squeezed:[]};
const vw=document.documentElement.clientWidth;
out.body=document.documentElement.scrollWidth-vw;
const scrolls=el=>{let p=el.parentElement;while(p&&p!==document.body){const c=getComputedStyle(p);
  if(/auto|scroll|hidden/.test(c.overflowX))return true;p=p.parentElement;}return false;};
const root = arguments[0] ? document.querySelector(arguments[0]) : document.body;
if(!root) return {missing:arguments[0]};
root.querySelectorAll('*').forEach(el=>{
  const r=el.getBoundingClientRect(); if(!r.width||!r.height) return;
  const cs=getComputedStyle(el);
  if(cs.position==='fixed'||cs.visibility==='hidden'||cs.display==='none') return;
  if(r.right>vw+2&&!scrolls(el)){
    let path=[],p=el;
    while(p&&p!==document.body&&path.length<5){path.unshift(p.tagName+(typeof p.className==='string'&&p.className?'.'+p.className.trim().split(/\s+/).slice(0,2).join('.'):'')+(p.id?'#'+p.id:''));p=p.parentElement;}
    const t=path.join(' > ');
    if(!out.off.some(o=>o.el===t))out.off.push({el:t,right:Math.round(r.right),vw,left:Math.round(r.left),w:Math.round(r.width)});}
});
root.querySelectorAll('button:not([disabled]),input,select,.subtab').forEach(el=>{
  const r=el.getBoundingClientRect(); if(r.width<2||r.height<2) return;
  const cs=getComputedStyle(el);
  if(cs.visibility==='hidden'||cs.display==='none'||cs.opacity==='0') return;
  if(r.top<0||r.bottom>window.innerHeight||r.left<0||r.right>vw) return;
  let anc=el.parentElement, clipped=false;
  while(anc&&anc!==document.body){ const ac=getComputedStyle(anc);
    if(/auto|scroll/.test(ac.overflowY)||/auto|scroll/.test(ac.overflowX)){
      const ar=anc.getBoundingClientRect();
      if(r.bottom>ar.bottom+1||r.top<ar.top-1||r.right>ar.right+1||r.left<ar.left-1){clipped=true;break;} }
    anc=anc.parentElement; }
  if(clipped) return;
  const top=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2); if(!top) return;
  if(!el.contains(top)&&top!==el&&!top.contains(el)){
    const w=top.tagName+(typeof top.className==='string'&&top.className?'.'+top.className.trim().split(/\s+/).slice(0,2).join('.'):'');
    const m=(el.id?'#'+el.id:el.tagName)+(typeof el.className==='string'&&el.className?'.'+el.className.trim().split(/\s+/).slice(0,1).join('.'):'');
    if(!out.blocked.some(b=>b.c===m&&b.b===w))out.blocked.push({c:m,b:w});
  }
});
// **TEXT SQUEEZED INTO A COLUMN OF WORDS.** A flex or grid child with no
// min-width that loses its width fight does not clip and does not overflow --
// it wraps at its MIN-CONTENT width, one word per line. Nothing else on this
// page reports it, so it is only ever found by eye.
root.querySelectorAll('*').forEach(el=>{
  if(el.children.length) return;
  const t=(el.textContent||'').trim(); if(t.length<24) return;
  // NOT `if(!r.width)`: the squeezed cell's width is literally 0 and the text
  // overflows it, so requiring a width skips the very thing being looked for.
  const r=el.getBoundingClientRect(); if(!r.height) return;
  const cs=getComputedStyle(el);
  if(cs.display==='none'||cs.visibility==='hidden') return;
  let lh=parseFloat(cs.lineHeight); if(!lh||isNaN(lh)) lh=parseFloat(cs.fontSize)*1.2;
  const lines=Math.round(r.height/lh); if(lines<3) return;
  const cpl=t.length/lines; if(cpl>=12) return;
  out.squeezed.push({el:(el.className&&typeof el.className==='string'?'.'+el.className.trim().split(/\s+/)[0]:el.tagName),
    w:Math.round(r.width), lines, cpl:Math.round(cpl), text:t.slice(0,40)});
});
return out;
"""
def check(label, root=None):
    r = d.execute_script(CHK, root)
    if r.get("missing"): print(f"  {label:<34} (absent)"); return
    m=[]
    if r["body"]>2: m.append(f"BODY SCROLLS SIDEWAYS {r['body']}px")
    for x in r["off"][:2]: m.append("overflows: " + x["el"] + " | left=" + str(x["left"]) + " w=" + str(x["w"]) + " right=" + str(x["right"]) + " vw=" + str(x["vw"]))
    for b in r["blocked"][:3]: m.append(f"UNCLICKABLE {b['c']} <- {b['b']}")
    for q in r.get("squeezed", [])[:3]:
        m.append("SQUEEZED " + q["el"] + " w=" + str(q["w"]) + " " + str(q["lines"])
                 + " lines x ~" + str(q["cpl"]) + " chars: " + q["text"])
    print(f"  {label:<34} {'OK' if not m else 'ISSUES'}")
    for x in m[:5]: print(f"      ! {x}")

def viewport(w,h,touch=False):
    d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
        {"width":w,"height":h,"deviceScaleFactor":1,"mobile":touch})
    # A PHONE HAS NO HOVER. Emulating the size without the input kind tests a
    # configuration that does not exist, and the hover rules stay live.
    d.execute_cdp_cmd("Emulation.setEmulatedMedia", {"features":[
        {"name":"hover","value":"none" if touch else "hover"},
        {"name":"pointer","value":"coarse" if touch else "fine"}]})
for w,h,n in [(1500,950,'1500'),(390,844,'390')]:
    viewport(w,h, w<700)
    # A FRESH LOAD PER VIEWPORT. Charts size their canvas once; carrying a
    # 1500px canvas into a 390px viewport is a test artefact, not a fault.
    try: d.get(URL)
    except Exception: pass
    for _ in range(3):
        try:
            a=d.switch_to.alert; a.send_keys("k"); a.accept(); time.sleep(.3)
        except NoAlertPresentException: break
    time.sleep(2.2)
    print(f"--- sub-tabs @ {n} ---")
    d.execute_script("document.querySelector('.tabbar .tab[data-tab=\"factory\"]').click()"); time.sleep(.7)
    for sub in ['now','hedge','journey','economics','log']:
        d.execute_script(f"const b=document.querySelector('#factory-subtabs .subtab[data-sub=\"{sub}\"]');if(b)b.click();")
        time.sleep(.5); check(f"{n} factory/{sub}", f"#fsub-{sub}")
    d.execute_script("document.querySelector('.tabbar .tab[data-tab=\"guardrails\"]').click()"); time.sleep(.7)
    for sub in ['alerts','news','channel']:
        d.execute_script(f"const b=document.querySelector('#guardrails-subtabs .subtab[data-sub=\"{sub}\"]');if(b)b.click();")
        time.sleep(.5); check(f"{n} guardrails/{sub}", f"#gsub-{sub}")

    print(f"--- dialogs @ {n} ---")
    for dlg in ['dlg-account','dlg-firm','dlg-buy','dlg-cash','dlg-policy','dlg-factory-policy',
                'dlg-factory-edit','dlg-hedge','dlg-news','dlg-payout','dlg-trade','dlg-bind',
                'dlg-reset','dlg-resume','dlg-rehearse','dlg-halt-report','dlg-delete','dlg-ask']:
        try:
            d.execute_script(f"const e=document.getElementById('{dlg}'); if(e&&e.showModal) e.showModal();")
            time.sleep(.35); check(f"{n} {dlg}", f"#{dlg}")
            d.execute_script(f"const e=document.getElementById('{dlg}'); if(e&&e.close) e.close();")
            time.sleep(.15)
        except Exception as e:
            print(f"  {n} {dlg:<28} could not open: {str(e).splitlines()[0][:60]}")
d.quit()
