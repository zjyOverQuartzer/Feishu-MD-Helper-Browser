"""Conservative DOM adapter; all document edits go through paste events."""
from __future__ import annotations

import base64
from collections import Counter
import hashlib
import re
import time

from playwright.sync_api import Error as PlaywrightError


class EditorError(Exception):
    pass


class UncertainResult(EditorError):
    pass


BODY_SELECTOR = (
    "#docx .page-block-children, "
    ".ccm-scope.docx-in-wiki .page-block.root-block > .editor-kit-container > .page-block-children"
)
ROOT_SELECTORS = ("[data-fmh-editor]", BODY_SELECTOR, "#docx", "[class*='docx-editor']", "[class*='wiki-content']")
MAX_EXACT_IMAGE_PIXELS = 16 * 1024 * 1024


def compact_text(value):
    return re.sub(r"[\s\u200b-\u200f\u202a-\u202e\u2060\ufeff]+", "", value or "")


def selection_matches_snapshot(snapshot, selection):
    text = compact_text(snapshot.get("text", ""))
    prefix = compact_text(selection.get("prefix", ""))
    selected = compact_text(selection.get("text", ""))
    return text.startswith(prefix + selected)


def _join_overlapping_text(previous, current):
    if not previous:
        return current
    if not current or current in previous:
        return previous
    for size in range(min(len(previous), len(current)), 0, -1):
        if previous.endswith(current[:size]):
            if size < min(12, len(previous), len(current)):
                break
            return previous + current[size:]
    raise UncertainResult("长文档页面片段无法可靠衔接，请检查文档后再继续。")


def _join_with_image_anchor(combined, previous, current):
    """Join windows separated by images when they share a stable image block."""
    old_text, new_text = compact_text(previous["text"]), compact_text(current["text"])
    old_images = {x.get("record_id"):x for x in previous["images"] if x.get("record_id")}
    for picture in reversed(current["images"]):
        old = old_images.get(picture.get("record_id"))
        if not old:
            continue
        old_prefix, new_prefix = compact_text(old.get("prefix")), compact_text(picture.get("prefix"))
        if not old_text.startswith(old_prefix) or not new_text.startswith(new_prefix):
            continue
        old_after, new_after = old_text[len(old_prefix):], new_text[len(new_prefix):]
        if not old_prefix.endswith(new_prefix):
            continue
        if new_after.startswith(old_after):
            return combined + new_after[len(old_after):]
        if old_after.startswith(new_after):
            return combined
    raise UncertainResult("长文档页面片段无法可靠衔接，请检查文档后再继续。")


class RichEditor:
    def __init__(self, page, *, allow_data_images=False):
        self.page = page
        self.allow_data_images = allow_data_images
        self.guard_active = False
        self.frame = None
        self.root = None
        candidates = []
        for frame in page.frames:
            # A newly created Feishu document may not create its first Slate
            # editable until the empty-body prompt receives a click.
            try:
                body = frame.locator(BODY_SELECTOR)
                if body.count() == 1 and not body.locator('[contenteditable="true"]').count():
                    hint = frame.get_by_text('输入“/”快速插入内容', exact=False)
                    if hint.count() == 1 and hint.is_visible():
                        hint.click(timeout=3000)
            except PlaywrightError:
                pass
            for selector in ROOT_SELECTORS:
                try:
                    previous_count = len(candidates)
                    if selector == "#docx":
                        container = frame.locator("#docx")
                        if container.count() == 1 and (container.locator(".page-block-children").count() or
                                                       "garr-container-docx" in (container.get_attribute("class") or "")):
                            # This outer shell can contain editable toolbar or
                            # caption controls before the document body loads.
                            # Wait for the dedicated body instead of binding to
                            # a non-scrolling container for the whole task.
                            continue
                    locator = frame.locator(selector)
                    for i in range(min(locator.count(), 4)):
                        item = locator.nth(i)
                        if item.is_visible() and item.locator('[contenteditable="true"]').count() or (
                                item.is_visible() and item.get_attribute("contenteditable") == "true"):
                            candidates.append((frame, item))
                    if len(candidates) > previous_count:
                        break
                except PlaywrightError:
                    continue
        if len(candidates) != 1:
            raise EditorError("无法唯一识别飞书文档正文，请确认文档已加载且具有编辑权限。")
        self.frame, self.root = candidates[0]

    def snapshot(self, *, near_viewport=False):
        try:
            return self.root.evaluate("""(root, nearViewport) => {
              // Use the same logical text stream as selection, excluding
              // editor chrome and image-block labels from position checks.
              let scroll=root.parentElement;
              while(scroll && !(scroll.clientHeight>200 && scroll.scrollHeight>scroll.clientHeight+30)) scroll=scroll.parentElement;
              const viewport=nearViewport && scroll ? scroll.getBoundingClientRect() : null;
              const margin=scroll ? scroll.clientHeight*0.6 : 0;
              const nodes=[], walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT,{
                acceptNode:n=>{const p=n.parentElement;
                  if(!p || p.closest('script,style,[aria-hidden="true"],[contenteditable="false"],[data-block-type="image"]'))
                    return NodeFilter.FILTER_REJECT;
                  if(viewport) {
                    // A partially mounted list block can span the margin even
                    // when an old text node inside it is far outside the view.
                    // Use the text's own geometry so that stale fragments do
                    // not get spliced into a later virtualized window.
                    const range=document.createRange(); range.selectNodeContents(n);
                    const rect=range.getBoundingClientRect();
                    if((rect.width<=0 && rect.height<=0) || rect.bottom<viewport.top-margin || rect.top>viewport.bottom+margin)
                      return NodeFilter.FILTER_REJECT;
                  }
                  return NodeFilter.FILTER_ACCEPT;}
              });
              let n; while((n=walk.nextNode())) nodes.push(n);
              const imgs = [...root.querySelectorAll('img')].filter(img => {
                const r = img.getBoundingClientRect();
                if(r.width<=2 || r.height<=2 || img.closest('[aria-hidden="true"]')) return false;
                return !viewport || !(r.bottom<viewport.top-margin || r.top>viewport.bottom+margin);
              }).map(img => {
                const prefix=nodes.filter(n=>n.compareDocumentPosition(img) & Node.DOCUMENT_POSITION_FOLLOWING)
                  .map(n=>n.data).join('');
                const block=img.closest('[data-block-type="image"][data-record-id]');
                const previous=block?.previousElementSibling;
                return {src:img.currentSrc || img.getAttribute('src') || '', prefix,
                  block_id:img.closest('[data-block-id]')?.getAttribute('data-block-id') || '',
                  record_id:img.closest('[data-record-id]')?.getAttribute('data-record-id') || '',
                  previous_image_record_id:previous?.matches('[data-block-type="image"][data-record-id]')
                    ? previous.getAttribute('data-record-id') : '',
                  success:img.classList.contains('success'),
                  loaded:!!img.complete && img.naturalWidth > 0, width:img.naturalWidth, height:img.naturalHeight}; });
              const imageBlocks=[...root.querySelectorAll('[data-block-type="image"][data-record-id]')]
                .map(e=>e.getAttribute('data-record-id'));
              return {text:nodes.map(n=>n.data).join(''), images:imgs, image_blocks:imageBlocks};
            }""", near_viewport)
        except PlaywrightError as exc:
            raise EditorError("读取文档页面失败，请确认文档仍然打开。") from exc

    def start_guard(self):
        self.root.evaluate("""root => {
          const events=['keydown','pointerdown','paste','cut','drop'];
          const guard={changed:false,ignore:false,events};
          guard.handler=e=>{ if(e.isTrusted && !guard.ignore) guard.changed=true; };
          for (const event of events) document.addEventListener(event,guard.handler,true);
          window.__fmhGuard=guard;
        }""")
        self.guard_active = True

    def guard_changed(self):
        return self.root.evaluate("""() => !window.__fmhGuard || window.__fmhGuard.changed""")

    def reset_guard(self):
        self.root.evaluate("""() => { if(window.__fmhGuard) window.__fmhGuard.changed=false; }""")

    def stop_guard(self):
        try:
            self.root.evaluate("""() => { const g=window.__fmhGuard; if(!g)return;
              for (const e of g.events) document.removeEventListener(e,g.handler,true); delete window.__fmhGuard; }""")
        except PlaywrightError:
            pass
        self.guard_active = False

    def assert_blank(self):
        snap = self.snapshot()
        # The logical text view excludes noneditable controls and image labels;
        # blank checks must additionally consider all visible text and blocks.
        visible = self.root.evaluate("root => root.innerText || ''")
        if compact_text(visible) or snap["images"] or snap["image_blocks"]:
            raise EditorError("导入模式只接受空白文档；当前正文不为空，未写入任何内容。")
        return snap

    def _scroll(self, wanted=None):
        return self.root.evaluate("""(root, wanted) => {
          let element=root.parentElement;
          while(element && !(element.clientHeight>200 && element.scrollHeight>element.clientHeight+30))
            element=element.parentElement;
          if(!element) return null;
          if(wanted!==null) element.scrollTop=wanted;
          return {top:element.scrollTop, height:element.scrollHeight, client:element.clientHeight};
        }""", wanted)

    def scan_document_text(self, *, cancelled=None):
        """Read overlapping rendered windows; never mutate document contents."""
        initial = self._scroll()
        if not initial:
            return compact_text(self.snapshot()["text"])
        combined, wanted, bottom_hits, previous = "", 0, 0, None
        try:
            for _ in range(500):
                if cancelled and cancelled():
                    raise EditorError("已安全停止文档检查。")
                self._scroll(wanted)
                self.page.wait_for_timeout(250)
                metrics = self._scroll()
                if not metrics:
                    raise UncertainResult("文档滚动区域发生变化，请检查文档。")
                current = self.snapshot(near_viewport=True)
                try:
                    combined = _join_overlapping_text(combined, compact_text(current["text"]))
                except UncertainResult:
                    if previous is None:
                        raise
                    combined = _join_with_image_anchor(combined, previous, current)
                previous = current
                limit = max(0, metrics["height"] - metrics["client"])
                bottom_hits = bottom_hits + 1 if metrics["top"] >= limit - 2 else 0
                if bottom_hits >= 2:
                    return combined
                wanted = metrics["top"] + max(200, metrics["client"] * 0.6)
            raise UncertainResult("文档过长或持续加载，无法完整核对。")
        finally:
            self._scroll(initial["top"])
            self.page.wait_for_timeout(250)

    def image_windows(self, *, cancelled=None):
        """Visit rendered image windows without editing the document."""
        initial = self._scroll()
        if not initial:
            yield self.snapshot(near_viewport=True)
            return
        wanted, bottom_hits = 0, 0
        try:
            for _ in range(500):
                if cancelled and cancelled():
                    raise EditorError("已安全停止图片检查。")
                self._scroll(wanted)
                self.page.wait_for_timeout(250)
                metrics = self._scroll()
                if not metrics:
                    raise UncertainResult("文档滚动区域发生变化，请检查文档。")
                yield self.snapshot(near_viewport=True)
                limit = max(0, metrics["height"] - metrics["client"])
                bottom_hits = bottom_hits + 1 if metrics["top"] >= limit - 2 else 0
                if bottom_hits >= 2:
                    return
                wanted = metrics["top"] + max(200, metrics["client"] * 0.6)
            raise UncertainResult("文档过长或持续加载，无法完整检查图片。")
        finally:
            self._scroll(initial["top"])
            self.page.wait_for_timeout(250)

    def _select_text(self, value):
        if not value:
            return {"status": "missing"}
        script = """(root, needle) => {
          const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
            acceptNode: n => {
              const p=n.parentElement;
              if (!p || p.closest('script,style,[aria-hidden="true"]')) return NodeFilter.FILTER_REJECT;
              if (p.closest('[contenteditable="false"]')) return NodeFilter.FILTER_REJECT;
              if (p.closest('[data-block-type="image"]')) return NodeFilter.FILTER_REJECT;
              return NodeFilter.FILTER_ACCEPT;
            }
          });
          const nodes=[]; let n, text='';
          while ((n=walk.nextNode())) { nodes.push({node:n,start:text.length,end:text.length+n.data.length}); text+=n.data; }
          const first=text.indexOf(needle);
          if (first<0) return {status:'missing'};
          if (text.indexOf(needle,first+1)>=0) return {status:'ambiguous'};
          const last=first+needle.length;
          const a=nodes.find(x=>x.start<=first && first<x.end);
          const b=nodes.find(x=>x.start<last && last<=x.end);
          if (!a || !b) return {status:'missing'};
          const hostA=a.node.parentElement.closest('[contenteditable="true"]');
          const hostB=b.node.parentElement.closest('[contenteditable="true"]');
          if (!hostA || hostA!==hostB || !root.contains(hostA) && hostA!==root) return {status:'unsupported'};
          const blockA=a.node.parentElement.closest('[data-block-id]');
          const blockB=b.node.parentElement.closest('[data-block-id]');
          if (blockA && blockB && blockA!==blockB) return {status:'unsupported'};
          const range=document.createRange();
          range.setStart(a.node,first-a.start); range.setEnd(b.node,last-b.start);
          const rect=range.getBoundingClientRect();
          let scroll=root.parentElement;
          while(scroll && !(scroll.clientHeight>200 && scroll.scrollHeight>scroll.clientHeight+30)) scroll=scroll.parentElement;
          const view=scroll ? scroll.getBoundingClientRect() : {top:0,bottom:window.innerHeight};
          if(rect.height>0 && (rect.bottom<=view.top || rect.top>=view.bottom)) {
            a.node.parentElement.scrollIntoView({block:'center'}); return {status:'rescan'};
          }
          hostA.focus(); const sel=window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
          window.__fmhRange=range.cloneRange(); window.__fmhHost=hostA; window.__fmhImageSelection=null;
          return {status:'selected',text:range.toString(),prefix:text.slice(0,first)};
        }"""
        for _ in range(4):
            result = self.root.evaluate(script, value)
            if result.get("status") != "rescan":
                return result
            self.page.wait_for_timeout(350)
        return {"status": "unsupported"}

    def _find_text_across_document(self, value, *, cancelled=None):
        """Find an exact token in rendered windows, starting at the current view."""
        result = self._select_text(value)
        if result.get("status") != "missing":
            return result
        initial = self._scroll()
        if not initial:
            return result
        start, wanted, bottom_hits, wrapped = initial["top"], initial["top"], 0, False
        for _ in range(500):
            if cancelled and cancelled():
                raise EditorError("已安全停止图片定位。")
            self._scroll(wanted)
            self.page.wait_for_timeout(250)
            result = self._select_text(value)
            if result.get("status") != "missing":
                return result
            metrics = self._scroll()
            if not metrics:
                break
            limit = max(0, metrics["height"] - metrics["client"])
            bottom_hits = bottom_hits + 1 if metrics["top"] >= limit - 2 else 0
            if bottom_hits >= 2:
                if wrapped or start < 1:
                    break
                wrapped, wanted, bottom_hits = True, 0, 0
                continue
            if wrapped and metrics["top"] >= start:
                break
            wanted = metrics["top"] + max(200, metrics["client"] * 0.6)
        return {"status": "missing"}

    def reveal_image_record(self, record_id, *, cancelled=None):
        """Bring a previously confirmed image into a virtualized view."""
        def found():
            return self.root.evaluate("""(root, id) => {
              const block=[...root.querySelectorAll('[data-record-id]')]
                .find(e=>e.getAttribute('data-record-id')===id && e.querySelector('img'));
              if(!block) return false;
              const rect=block.getBoundingClientRect();
              let scroll=root.parentElement;
              while(scroll && !(scroll.clientHeight>200 && scroll.scrollHeight>scroll.clientHeight+30)) scroll=scroll.parentElement;
              const view=scroll ? scroll.getBoundingClientRect() : {top:0,bottom:window.innerHeight};
              if(rect.height>0 && (rect.bottom<=view.top || rect.top>=view.bottom))
                block.scrollIntoView({block:'center'});
              return true;
            }""", record_id)

        if found():
            self.page.wait_for_timeout(250)
            return True
        initial = self._scroll()
        if not initial:
            return False
        start, wanted, bottom_hits, wrapped = initial["top"], initial["top"], 0, False
        for _ in range(500):
            if cancelled and cancelled():
                raise EditorError("已安全停止图片复核。")
            self._scroll(wanted)
            self.page.wait_for_timeout(250)
            if found():
                self.page.wait_for_timeout(250)
                return True
            metrics = self._scroll()
            if not metrics:
                break
            limit = max(0, metrics["height"] - metrics["client"])
            bottom_hits = bottom_hits + 1 if metrics["top"] >= limit - 2 else 0
            if bottom_hits >= 2:
                if wrapped or start < 1:
                    break
                wrapped, wanted, bottom_hits = True, 0, 0
                continue
            if wrapped and metrics["top"] >= start:
                break
            wanted = metrics["top"] + max(200, metrics["client"] * 0.6)
        return False

    def image_similarity(self, reference_png):
        """Compare thumbnails, original bytes and bounded decoded pixels."""
        import io
        from PIL import Image
        with Image.open(io.BytesIO(reference_png)) as im:
            width, height = im.size
            thumb = im.convert("RGB").resize((64, 64), Image.Resampling.BICUBIC).tobytes()
            pixel_hash = (hashlib.sha256(im.convert("RGBA").tobytes()).hexdigest()
                          if width * height <= MAX_EXACT_IMAGE_PIXELS else "")
        return self.root.evaluate("""async (root, data) => {
          const reference=Uint8Array.from(atob(data.thumb),c=>c.charCodeAt(0)), found=[];
          for(const img of root.querySelectorAll('img')) {
            const block=img.closest('[data-record-id]');
            if(!block || !img.complete || !img.naturalWidth || !img.naturalHeight) continue;
            const ratio=img.naturalWidth/img.naturalHeight;
            if(Math.abs(ratio-data.width/data.height)/(data.width/data.height)>0.01) continue;
            try {
              const canvas=document.createElement('canvas');canvas.width=64;canvas.height=64;
              const ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(img,0,0,64,64);
              const pixels=ctx.getImageData(0,0,64,64).data;let diff=0;
              for(let i=0;i<4096;i++) for(let c=0;c<3;c++) diff+=Math.abs(pixels[i*4+c]-reference[i*3+c]);
              let exactBytes=false;
              const src=img.currentSrc || img.getAttribute('src') || '';
              if(src.startsWith('data:') || src.startsWith('blob:')) {
                try {
                  const bytes=await (await fetch(src)).arrayBuffer();
                  const digest=await crypto.subtle.digest('SHA-256',bytes);
                  const hash=[...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
                  exactBytes=hash===data.sha256;
                } catch(_) { /* A decoded-pixel comparison may still be available. */ }
              }
              let exactPixels=exactBytes;
              if(!exactPixels && data.pixel_hash && img.naturalWidth===data.width && img.naturalHeight===data.height) {
                try {
                  const full=document.createElement('canvas');full.width=data.width;full.height=data.height;
                  const context=full.getContext('2d',{willReadFrequently:true});context.drawImage(img,0,0);
                  const pixels=context.getImageData(0,0,data.width,data.height).data;
                  const digest=await crypto.subtle.digest('SHA-256',pixels);
                  const hash=[...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
                  exactPixels=hash===data.pixel_hash;
                } catch(_) { /* A blocked pixel read leaves the recovery unconfirmed. */ }
              }
              found.push({record_id:block.getAttribute('data-record-id'),mae:diff/(4096*3),
                exact_bytes:exactBytes,exact_pixels:exactPixels});
            } catch(_) { /* Cross-origin images cannot be checked safely. */ }
          }
          return found;
        }""", {"thumb":base64.b64encode(thumb).decode("ascii"), "width":width, "height":height,
              "sha256":hashlib.sha256(reference_png).hexdigest(), "pixel_hash":pixel_hash})

    def select_marker(self, marker, *, cancelled=None):
        result = self._find_text_across_document(marker, cancelled=cancelled)
        if result["status"] != "selected":
            raise EditorError(f"无法唯一定位图片标记（{result['status']}）。")
        return result

    def select_unique_syntax(self, syntax):
        result = self._select_text(syntax)
        return result if result.get("status") == "selected" else None

    def capture_manual_selection(self):
        result = self.root.evaluate("""root => {
          function textBefore(prefix) {
            const walk=document.createTreeWalker(root,NodeFilter.SHOW_TEXT,{
              acceptNode:n=>{const p=n.parentElement;
                return !p || p.closest('script,style,[aria-hidden="true"],[contenteditable="false"],[data-block-type="image"]')
                  ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;}
            });
            let n, text='';
            while((n=walk.nextNode())) {
              if (!prefix.isPointInRange(n,0)) continue;
              if (prefix.isPointInRange(n,n.length)) text+=n.data;
              else if (prefix.endContainer===n) text+=n.data.slice(0,prefix.endOffset);
            }
            return text;
          }
          const activeBlocks=[...root.querySelectorAll('[data-block-type="image"][data-record-id]')]
            .filter(e => e.querySelector('.image-block.active'));
          if (activeBlocks.length===1) {
            const block=activeBlocks[0], host=document.querySelector('textarea.docx-selection-hidden-textarea');
            const recordId=block.getAttribute('data-record-id');
            if (!host || !recordId) return {status:'unsupported'};
            const prefix=document.createRange(); prefix.selectNodeContents(root); prefix.setEndBefore(block);
            window.__fmhImageSelection={recordId,host}; window.__fmhHost=host; window.__fmhRange=null;
            return {status:'selected-image',text:'',prefix:textBefore(prefix),selected_image_id:recordId};
          }
          if (activeBlocks.length>1) return {status:'ambiguous'};
          const selection=window.getSelection();
          if (!selection || !selection.rangeCount || selection.isCollapsed) return {status:'empty'};
          const range=selection.getRangeAt(0);
          if (!root.contains(range.commonAncestorContainer)) return {status:'outside'};
          const element=range.startContainer.nodeType===Node.ELEMENT_NODE ? range.startContainer : range.startContainer.parentElement;
          const host=element.closest('[contenteditable="true"]') || (root.isContentEditable ? root : null);
          if (!host || !(host===root || root.contains(host))) return {status:'unsupported'};
          const prefix=document.createRange(); prefix.selectNodeContents(root);
          prefix.setEnd(range.startContainer,range.startOffset);
          window.__fmhRange=range.cloneRange(); window.__fmhHost=host; window.__fmhImageSelection=null;
          return {status:'selected',text:range.toString(),prefix:textBefore(prefix)};
        }""")
        if result.get("status") not in ("selected", "selected-image"):
            raise EditorError("未检测到唯一的图片块或正文选区，请在飞书中选中失效图片或其引用文字后重试。")
        return result

    def select_blank_position(self):
        self.assert_blank()
        result = self.root.evaluate("""root => {
          const editable=root.matches('[contenteditable="true"]') ? root : root.querySelector('[contenteditable="true"]');
          if (!editable) return false;
          editable.focus(); const range=document.createRange(); range.selectNodeContents(editable); range.collapse(true);
          const sel=window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
          window.__fmhRange=range.cloneRange(); window.__fmhHost=editable; window.__fmhImageSelection=null; return true;
        }""")
        if not result:
            raise EditorError("没有找到可编辑的正文，请先点击飞书文档正文。")

    def _restore_selection(self):
        result = self.root.evaluate("""root => {
          const image=window.__fmhImageSelection;
          if (image) {
            const active=[...root.querySelectorAll('[data-block-type="image"][data-record-id]')]
              .filter(e=>e.getAttribute('data-record-id')===image.recordId && e.querySelector('.image-block.active'));
            if(active.length!==1 || !image.host?.isConnected) return false;
            window.__fmhHost=image.host; return true;
          }
          const r=window.__fmhRange, host=window.__fmhHost;
          if (!r || !host || !host.isConnected || !(root===host || root.contains(host))) return false;
          host.focus(); const sel=window.getSelection(); sel.removeAllRanges(); sel.addRange(r); return true;
        }""")
        if not result:
            raise EditorError("图片位置已失效，请重新定位。")

    def paste_html_synthetic(self, rich_html, plain_text):
        self._restore_selection()
        return self.root.evaluate("""(root, data) => {
          const transfer=new DataTransfer(); transfer.setData('text/html',data.html); transfer.setData('text/plain',data.plain);
          const event=new ClipboardEvent('paste',{clipboardData:transfer,bubbles:true,cancelable:true});
          window.__fmhHost.dispatchEvent(event); return {handled:event.defaultPrevented};
        }""", {"html": rich_html, "plain": plain_text})

    def paste_image_synthetic(self, image):
        self._restore_selection()
        return self.root.evaluate("""(root, data) => {
          const bytes=Uint8Array.from(atob(data.base64), c=>c.charCodeAt(0));
          const file=new File([bytes],data.name,{type:data.mime});
          const transfer=new DataTransfer(); transfer.items.add(file);
          const event=new ClipboardEvent('paste',{clipboardData:transfer,bubbles:true,cancelable:true});
          window.__fmhHost.dispatchEvent(event); return {handled:event.defaultPrevented};
        }""", {"base64": base64.b64encode(image.data).decode("ascii"), "name": image.name,
                 "mime": {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp", "BMP": "image/bmp"}[image.format]})

    def paste_native(self, clipboard, *, rich_html=None, plain_text=None, image=None):
        self._restore_selection()
        def paste():
            self.root.evaluate("""() => {if(window.__fmhGuard) window.__fmhGuard.ignore=true;}""")
            try:
                self.page.keyboard.press("Control+V")
                self.page.wait_for_timeout(250)
            finally:
                self.root.evaluate("""() => {if(window.__fmhGuard) window.__fmhGuard.ignore=false;}""")
        if image is not None:
            clipboard.paste_image(image.data, paste)
        else:
            clipboard.paste_html(rich_html, plain_text, paste)

    def wait_import(self, plan, *, timeout_ms=10000, cancelled=None):
        deadline = time.monotonic() + timeout_ms / 1000
        expected = compact_text(plan.plain_text)
        while time.monotonic() < deadline:
            snap = self.snapshot()
            actual = compact_text(snap["text"])
            if all(snap["text"].count(i.marker) == 1 for i in plan.images) and actual == expected:
                return snap
            self.page.wait_for_timeout(150)
        actual = self.scan_document_text(cancelled=cancelled)
        if actual == expected and all(actual.count(i.marker) == 1 for i in plan.images):
            return {"text": actual}
        raise UncertainResult("正文粘贴结果无法完整核对，请先检查飞书文档，避免重复导入。")

    def wait_image(self, before, selection, *, timeout_ms=40000):
        deadline = time.monotonic() + timeout_ms / 1000
        before_text = compact_text(before["text"])
        selected = compact_text(selection.get("text", ""))
        prefix = compact_text(selection.get("prefix", ""))
        if not selection_matches_snapshot(before, selection):
            raise UncertainResult("无法确认所选位置与当前文档一致，请重新定位。")
        expected = prefix + before_text[len(prefix) + len(selected):]
        selected_image_id = selection.get("selected_image_id")
        before_blocks = before.get("image_blocks", [])
        if selected_image_id and before_blocks.count(selected_image_id) != 1:
            raise UncertainResult("无法唯一确认所选图片块，请检查文档。")
        identity = lambda x: x.get("record_id") or x.get("block_id") or x["src"]
        prior = Counter(identity(x) for x in before["images"])
        diagnostic = {}
        while time.monotonic() < deadline:
            snap = self.snapshot()
            current = Counter(identity(x) for x in snap["images"])
            changed = current != prior
            if selected_image_id:
                after_blocks = snap.get("image_blocks", [])
                index = before_blocks.index(selected_image_id)
                if len(after_blocks) == len(before_blocks):
                    replacement = after_blocks[index]
                    same_neighbors = (after_blocks[:index] == before_blocks[:index] and
                                      after_blocks[index + 1:] == before_blocks[index + 1:])
                    loaded = [x for x in snap["images"] if x.get("record_id") == replacement and x["loaded"]
                              and compact_text(x.get("prefix", "")) == prefix
                              and (x["src"].startswith("https://") or
                                   (x["src"].startswith(("data:image/", "blob:")) and (x.get("success") or self.allow_data_images)))]
                    if (same_neighbors and replacement not in before_blocks and len(loaded) == 1
                            and compact_text(snap["text"]) == expected):
                        return snap, loaded[0]
                self.page.wait_for_timeout(200)
                continue
            loaded = [x for x in snap["images"] if x["loaded"] and current[identity(x)] > prior[identity(x)]
                      and (x["src"].startswith("https://") or
                           (x["src"].startswith(("data:image/", "blob:")) and (x.get("success") or self.allow_data_images)))]
            actual_text = compact_text(snap["text"])
            located = []
            diagnostic = {"old_images":len(before["images"]), "current_images":len(snap["images"]),
                          "new_loaded_images":len(loaded), "text_unchanged":actual_text==expected,
                          "checks":[]}
            for item in loaded:
                actual_prefix = compact_text(item.get("prefix", ""))
                if not actual_text.startswith(actual_prefix):
                    continue
                actual_suffix = actual_text[len(actual_prefix):]
                # Virtualized documents can add/remove distant rendered blocks
                # during paste. Keep a strict match when possible; otherwise
                # require unchanged nearby text on both sides of the new image.
                prefix_tail = prefix[-32:]
                suffix_head = expected[len(prefix):][:32]
                nearby = actual_prefix.endswith(prefix_tail) and actual_suffix.startswith(suffix_head)
                previous_id = selection.get("previous_record_id")
                before_ids = [x.get("record_id") for x in before["images"] if x.get("record_id")]
                after_ids = [x.get("record_id") for x in snap["images"] if x.get("record_id")]
                adjacent = (previous_id in before_ids and previous_id in after_ids
                            and item.get("record_id") in after_ids
                            and after_ids.index(previous_id) + 1 == after_ids.index(item["record_id"]))
                diagnostic["checks"].append({"prefix_matches":actual_prefix.endswith(prefix_tail),
                                             "suffix_matches":actual_suffix.startswith(suffix_head),
                                             "previous_image_adjacent":adjacent,
                                             "scheme":item["src"].split(":",1)[0]})
                selected_remains = bool(selected and actual_suffix.startswith(selected)
                                        and not suffix_head.startswith(selected))
                if (actual_text == expected and actual_prefix == prefix or
                        (nearby or adjacent and actual_suffix.startswith(suffix_head)) and not selected_remains):
                    located.append(item)
            if changed and len(located) == 1:
                return snap, located[0]
            self.page.wait_for_timeout(200)
        error = UncertainResult("图片是否已成功插入无法确认，请检查飞书文档后再继续。")
        error.diagnostic = diagnostic
        raise error
