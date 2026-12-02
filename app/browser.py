"""User-visible, isolated Playwright browser session and target selection."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, sync_playwright


class BrowserError(Exception):
    pass


def data_root():
    return Path(os.getenv("LOCALAPPDATA") or Path.home()) / "Feishu-MD-Helper-Browser"


def is_document_url(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    permitted = host == "feishu.cn" or host.endswith(".feishu.cn") or host == "larksuite.com" or host.endswith(".larksuite.com")
    return parsed.scheme == "https" and permitted and (parsed.path.startswith("/docx/") or parsed.path.startswith("/wiki/"))


class BrowserSession:
    def __init__(self):
        self.playwright = None
        self.context = None
        self.browser_name = ""
        self._closed = False

    def open(self, browser_name="Microsoft Edge", *, initial_url=None):
        if self.context:
            raise BrowserError("浏览器已经打开，请先关闭后再切换。")
        channels = {"Microsoft Edge": "msedge", "Google Chrome": "chrome"}
        if browser_name not in channels:
            raise BrowserError("请选择 Microsoft Edge 或 Google Chrome。")
        if initial_url and not is_document_url(initial_url):
            raise BrowserError("目标地址不是飞书文档。")
        profile = data_root() / ("edge-profile" if browser_name == "Microsoft Edge" else "chrome-profile")
        profile.mkdir(parents=True, exist_ok=True)
        self.playwright = sync_playwright().start()
        try:
            self.context = self.playwright.chromium.launch_persistent_context(
                str(profile), channel=channels[browser_name], headless=False, no_viewport=True,
                chromium_sandbox=True)
            self._closed = False
            self.context.on("close", lambda: setattr(self, "_closed", True))
            self.browser_name = browser_name
            page = self.context.pages[0] if self.context.pages else self.context.new_page()
            try:
                page.goto(initial_url or "https://www.feishu.cn/drive/home/", wait_until="domcontentloaded", timeout=30000)
            except PlaywrightError:
                # Keep the visible browser available so the user can navigate manually.
                pass
            return page
        except Exception:
            self.close()
            raise

    def target(self):
        if not self.context:
            raise BrowserError("请先打开助手浏览器并登录飞书。")
        try:
            # A sync Playwright context dispatches tab/navigation events while a
            # call is being pumped; the worker may otherwise be idle in Queue.get.
            pages = self.context.pages
            if pages:
                pages[0].wait_for_timeout(150)
            pages = [p for p in self.context.pages if not p.is_closed() and is_document_url(p.url)]
        except PlaywrightError as exc:
            raise BrowserError("浏览器已经关闭，请重新打开。") from exc
        if not pages:
            raise BrowserError("请先在助手浏览器中打开一个可编辑的飞书文档。")
        if len(pages) != 1:
            raise BrowserError("检测到多个飞书文档标签页，请只保留需要处理的一个。")
        return pages[0]

    def poll(self):
        if self.context:
            try:
                self.context.wait_for_event("close", timeout=100)
            except PlaywrightError:
                pass
            if self._closed:
                self.close()
                return False
        return True

    def close(self):
        if self.context:
            try:
                self.context.close()
            except PlaywrightError:
                pass
        self.context = None
        if self.playwright:
            try:
                self.playwright.stop()
            except PlaywrightError:
                pass
        self.playwright = None
        self.browser_name = ""
        self._closed = False


def inspect_structure(page):
    """Return only layout metadata, not document text or account data."""
    result = []
    for frame in page.frames:
        try:
            result.append(frame.evaluate(r"""async () => {
              const nodes = [...document.querySelectorAll('[contenteditable="true"], [role="textbox"]')];
              const root=document.querySelector('#docx .page-block-children');
              let scroller=root?.parentElement;
              while(scroller && !(scroller.clientHeight>200 && scroller.scrollHeight>scroller.clientHeight+30)) scroller=scroller.parentElement;
              const scan=[];
              if(scroller && root) {
                const original=scroller.scrollTop;
                let wanted=0, bottomHits=0;
                for(let step=0;step<80;step++) {
                  scroller.scrollTop=wanted;
                  await new Promise(resolve=>setTimeout(resolve,250));
                  const text=root.innerText||'';
                  const blocks=[...root.querySelectorAll('[data-block-type][data-block-id]')];
                  scan.push({at:Math.round(scroller.scrollTop),height:scroller.scrollHeight,textLength:text.length,
                    blocks:blocks.length, first:blocks[0]?.getAttribute('data-block-id'), last:blocks.at(-1)?.getAttribute('data-block-id'),
                    ends:[...blocks.slice(0,3),...blocks.slice(-3)].map(e=>({id:e.getAttribute('data-block-id'),
                      type:e.getAttribute('data-block-type'),top:Math.round(e.getBoundingClientRect().top),
                      bottom:Math.round(e.getBoundingClientRect().bottom)})),
                    markers:[...text.matchAll(/FMH_[0-9a-f]{32}_(\d{5})_END/g)].map(m=>Number(m[1]))});
                  const limit=scroller.scrollHeight-scroller.clientHeight;
                  bottomHits = scroller.scrollTop>=limit-2 ? bottomHits+1 : 0;
                  if(bottomHits>=2) break;
                  wanted=scroller.scrollTop+Math.max(200,scroller.clientHeight*0.6);
                }
                scroller.scrollTop=original;
                await new Promise(resolve=>setTimeout(resolve,350));
              }
              return {
                editable: nodes.slice(0, 15).map(e => ({tag:e.tagName, role:e.getAttribute('role'),
                  classes:String(e.className || '').slice(0, 180), id:e.id,
                  insideDoc:!!e.closest('#docx, [class*="docx-editor"], [class*="wiki-content"]'),
                  rect:{width:Math.round(e.getBoundingClientRect().width),height:Math.round(e.getBoundingClientRect().height)}})),
                docx:!!document.querySelector('#docx'),
                scrollScan:scan,
                viewport:{height:innerHeight, scrollY:scrollY, docHeight:document.documentElement.scrollHeight},
                scrollables:[...document.querySelectorAll('*')].filter(e=>e.scrollHeight>e.clientHeight+30 && e.clientHeight>200)
                  .slice(0,12).map(e=>({tag:e.tagName,classes:String(e.className||'').slice(0,100),
                    client:e.clientHeight,scroll:e.scrollHeight,top:e.scrollTop})),
                markers:[...(document.querySelector('#docx .page-block-children')?.innerText||'').matchAll(/FMH_[0-9a-f]{32}_(\d{5})_END/g)].map(m=>Number(m[1])),
                blocks:document.querySelectorAll('[data-block-id]').length,
                blockInfo:[...document.querySelectorAll('[data-block-id]')].slice(0,20).map(e=>({
                  type:e.getAttribute('data-block-type'),classes:String(e.className || '').slice(0,120),
                  textLength:(e.innerText||'').length,images:e.querySelectorAll('img').length})),
                imageInfo:[...document.querySelectorAll('#docx .page-block-children img')].map(e=>({
                  scheme:(e.currentSrc || e.getAttribute('src') || '').split(':',1)[0],
                  loaded:e.complete && e.naturalWidth>0,width:e.naturalWidth,
                  blockId:e.closest('[data-block-id]')?.getAttribute('data-block-id')||'',
                  recordId:e.closest('[data-record-id]')?.getAttribute('data-record-id')||'',
                  prefixLength:(()=>{const r=document.createRange();r.selectNodeContents(e.closest('.page-block-children'));r.setEndBefore(e);return r.toString().replace(/[\s\u200b-\u200f\u202a-\u202e\u2060\ufeff]+/g,'').length})(),
                  classes:String(e.className||'').slice(0,120),parentType:e.closest('[data-block-type]')?.getAttribute('data-block-type') || '',
                  parentClass:String(e.parentElement?.className||'').slice(0,120)})),
                roots:[...document.querySelectorAll('.page-block.root-block, [data-slate-editor]')].slice(0,10).map(e=>({
                  tag:e.tagName, classes:String(e.className||'').slice(0,160), editable:e.getAttribute('contenteditable'),
                  type:e.closest('[data-block-type]')?.getAttribute('data-block-type') || '',
                  textLength:(e.innerText||'').length, children:[...e.children].slice(0,8).map(c=>({tag:c.tagName,classes:String(c.className||'').slice(0,100)}))})),
                bodies:[...document.querySelectorAll('.page-block-children')].slice(0,6).map(e=>({
                  tag:e.tagName,classes:String(e.className||''),textLength:(e.innerText||'').length,
                  textCodes:[...(e.innerText||'')].slice(0,20).map(c=>c.codePointAt(0)),
                  editables:e.querySelectorAll('[contenteditable="true"]').length,
                  images:e.querySelectorAll('img').length,
                  children:[...e.children].slice(0,10).map(c=>({tag:c.tagName,classes:String(c.className||'').slice(0,100),
                     type:c.getAttribute('data-block-type'),edit:c.getAttribute('contenteditable')}))})),
                active:document.activeElement?.tagName || '',
                activeEditable:document.activeElement?.getAttribute('contenteditable') || ''
              };
            }"""))
        except PlaywrightError:
            continue
    # Optional diagnostics: compare only counts and equality, never print body text.
    try:
        import importlib
        import json
        from . import editor as editor_module
        from .journal import document_identity
        from .planner import build_plan
        url = document_identity(page.url)
        for path in (data_root() / "tasks").glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("mode") != "import" or record.get("document") != url:
                continue
            importlib.reload(editor_module)
            plan = build_plan(record["source_path"], nonce=record["nonce"])
            expected = editor_module.compact_text(plan.plain_text)
            actual = editor_module.RichEditor(page).scan_document_text()
            common = 0
            for a, b in zip(expected, actual):
                if a != b:
                    break
                common += 1
            audit = {"expectedLength":len(expected), "observedLength":len(actual), "equal":expected==actual,
                     "commonPrefixLength":common,
                     "uniqueMarkers":sum(actual.count(i.marker)==1 for i in plan.images),
                     "expectedMarkers":len(plan.images)}
            if result:
                result[0] = {"importAudit":audit, **result[0]}
            break
    except Exception as exc:
        if result:
            result[0] = {"importAuditError":str(exc), **result[0]}
    return result
