"""Optional visible-browser diagnostic for checking the user's test document."""
import json
import os
import sys

from .browser import BrowserError, BrowserSession, inspect_structure


def main():
    session = BrowserSession()
    try:
        session.open()
        target = os.getenv("FMH_PROBE_URL", "")
        if target:
            from .browser import is_document_url
            if not is_document_url(target):
                raise BrowserError("诊断文档地址不是飞书文档。")
            session.context.pages[0].goto(target, wait_until="domcontentloaded", timeout=30000)
        print("READY", flush=True)
        for line in sys.stdin:
            command = line.strip().lower()
            if command == "inspect":
                try:
                    import importlib
                    from . import browser
                    page = session.target()
                    importlib.reload(browser)
                    print(json.dumps({"kind": "docx" if "/docx/" in page.url else "wiki",
                                      "structure": browser.inspect_structure(page)}, ensure_ascii=False), flush=True)
                except BrowserError as exc:
                    print(str(exc), flush=True)
            elif command == "quit":
                break
            elif command == "inspect-images":
                try:
                    page = session.target()
                    result = page.evaluate("""() => {
                      const root=document.querySelector('#docx .page-block-children');
                      if(!root) return {found:false};
                      const blocks=[...root.querySelectorAll('[data-block-type]')];
                      const counts={}; for(const block of blocks) {
                        const t=block.getAttribute('data-block-type'); counts[t]=(counts[t]||0)+1;
                      }
                      const images=blocks.filter(b=>b.getAttribute('data-block-type')==='image');
                      return {found:true,types:counts, images:images.slice(0,80).map((b,index)=>{
                        const r=b.getBoundingClientRect();
                        return {index, classes:String(b.className||'').slice(0,120),
                          width:Math.round(r.width),height:Math.round(r.height),
                          inner:[...b.querySelectorAll('*')].slice(0,50).map(e=>({tag:e.tagName,
                            classes:String(e.className||'').slice(0,120),role:e.getAttribute('role'),
                            editable:e.getAttribute('contenteditable'),
                            image:e.tagName==='IMG'?{loaded:e.complete&&e.naturalWidth>0,
                              complete:e.complete, naturalWidth:e.naturalWidth,
                              srcScheme:(e.currentSrc||e.getAttribute('src')||'').split(':',1)[0]}:undefined}))};
                      })};
                    }""")
                    print("IMAGE_STRUCTURE " + json.dumps(result, ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "diagnose-uncertain":
                try:
                    import hashlib
                    import io
                    import json as _json
                    from PIL import Image
                    from .browser import data_root
                    from .editor import RichEditor, compact_text
                    from .journal import document_identity
                    from .planner import build_plan
                    page = session.target()
                    url = document_identity(page.url)
                    records = [_json.loads(p.read_text(encoding="utf-8")) for p in (data_root()/"tasks").glob("*.json")]
                    record = next(r for r in records if r.get("document")==url and r.get("mode")=="import"
                                  and any(i["status"]=="UNKNOWN" for i in r["images"]))
                    item = next(i for i in record["images"] if i["status"]=="UNKNOWN")
                    with Image.open(item["local_path"]) as im:
                        pixels = hashlib.sha256(im.convert("RGBA").tobytes()).hexdigest()
                        size = list(im.size)
                        thumbnail = __import__('base64').b64encode(im.convert('RGB').resize((64,64), Image.Resampling.BICUBIC).tobytes()).decode('ascii')
                    info = page.evaluate("""async expected => {
                      const root=document.querySelector('#docx .page-block-children');
                      const blocks=[...root.querySelectorAll('[data-block-type="image"]')];
                      const images=[];
                      for(const block of blocks) {
                        const img=block.querySelector('img');
                        if(!img) continue;
                        let equal=false, error='', mae=null;
                        try {
                          const canvas=document.createElement('canvas');canvas.width=img.naturalWidth;canvas.height=img.naturalHeight;
                          const ctx=canvas.getContext('2d',{willReadFrequently:true});ctx.drawImage(img,0,0);
                          const digest=await crypto.subtle.digest('SHA-256',ctx.getImageData(0,0,canvas.width,canvas.height).data);
                          const hex=[...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('');
                          equal=hex===expected.hash;
                          const thumb=document.createElement('canvas');thumb.width=64;thumb.height=64;
                          const tc=thumb.getContext('2d',{willReadFrequently:true});tc.drawImage(img,0,0,64,64);
                          const observed=tc.getImageData(0,0,64,64).data;
                          const reference=Uint8Array.from(atob(expected.thumb),c=>c.charCodeAt(0));
                          let diff=0;for(let i=0;i<4096;i++) for(let c=0;c<3;c++) diff+=Math.abs(observed[i*4+c]-reference[i*3+c]);
                          mae=diff/(4096*3);
                        }catch(e){error=e.name;}
                        images.push({recordId:block.getAttribute('data-record-id'), width:img.naturalWidth,height:img.naturalHeight,
                          loaded:img.complete&&img.naturalWidth>0, success:img.classList.contains('success'),
                          scheme:(img.currentSrc||img.getAttribute('src')||'').split(':',1)[0],pixelMatch:equal,thumbnailMae:mae,error});
                      }
                      return images;
                    }""", {"hash": pixels, "thumb": thumbnail})
                    snapshot=RichEditor(page).snapshot()
                    source_text=compact_text(build_plan(record['source_path'],nonce=record['nonce']).plain_text)
                    expected_prefix, expected_suffix=source_text.split(item['marker'],1)
                    for previous in record['images'][:item['index']]:
                        expected_prefix=expected_prefix.replace(previous['marker'],'')
                    for picture in info:
                        matched=next((x for x in snapshot['images'] if x['record_id']==picture['recordId']),None)
                        if matched:
                            prefix=compact_text(matched['prefix']); text=compact_text(snapshot['text'])
                            picture['prefixMatches']=prefix.endswith(expected_prefix[-32:])
                            picture['suffixMatches']=text[len(prefix):].startswith(expected_suffix[:32]) if text.startswith(prefix) else False
                    print("UNCERTAIN_DIAGNOSTIC " + _json.dumps({"index":item["index"]+1,"expectedSize":size,"images":info}, ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "test-uncertain-recovery":
                try:
                    import importlib
                    import json as _json
                    from pathlib import Path
                    from . import editor, engine
                    from .browser import data_root
                    from .journal import Journal, document_identity
                    from .planner import build_plan
                    importlib.reload(editor)
                    importlib.reload(engine)
                    page=session.target()
                    url=document_identity(page.url)
                    records=[_json.loads(p.read_text(encoding="utf-8")) for p in (data_root()/"tasks").glob("*.json")]
                    record=next(r for r in records if r.get("document")==url and r.get("mode")=="import"
                                and any(i["status"]=="UNKNOWN" for i in r["images"]))
                    class DryJournal:
                        def write(self, _record):
                            pass
                    dry=DryJournal()
                    runner=engine.TaskRunner(page,dry,progress=lambda msg,_:print(msg,flush=True))
                    rich=editor.RichEditor(page)
                    rich.start_guard()
                    try:
                        item=next(i for i in record['images'] if i['status']=='UNKNOWN')
                        plan=build_plan(record['source_path'],nonce=record['nonce'])
                        ok=runner._recover_unknown(rich,record,plan,item)
                    finally:
                        rich.stop_guard()
                    print("RECOVERY_DRY " + _json.dumps({"ok":ok,"status":item['status'],"method":item.get('recovery')},ensure_ascii=False),flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "selection":
                try:
                    page = session.target()
                    info = page.evaluate("""() => {
                      const s=window.getSelection(), active=document.activeElement;
                      const r=s && s.rangeCount ? s.getRangeAt(0) : null;
                      const el=r ? (r.startContainer.nodeType===Node.ELEMENT_NODE ? r.startContainer : r.startContainer.parentElement) : null;
                      return {collapsed:!s || s.isCollapsed, textLength:s?.toString().length || 0,
                        activeTag:active?.tagName, activeClass:String(active?.className || '').slice(0,160),
                        startTag:el?.tagName || '', startClass:String(el?.className || '').slice(0,160),
                        imageBlocks:[...document.querySelectorAll('[data-block-type="image"]')].map(e=>({
                          classes:String(e.className||'').slice(0,160), html:e.outerHTML.slice(0,1200)}))};
                    }""")
                    print(json.dumps(info, ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "test-selected-image":
                try:
                    import base64
                    import io
                    from PIL import Image
                    page = session.target()
                    buffer = io.BytesIO()
                    Image.new("RGB", (24, 24), "green").save(buffer, "PNG")
                    result = page.evaluate("""encoded => {
                      const selected=[...document.querySelectorAll('[data-block-type="image"] .image-block.active')];
                      if(selected.length!==1 || document.activeElement?.tagName!=='TEXTAREA')
                        throw Error('Select exactly one image block first');
                      const ids=()=>[...document.querySelectorAll('[data-block-type="image"]')].map(e=>e.getAttribute('data-record-id'));
                      const before=ids(), transfer=new DataTransfer();
                      transfer.items.add(new File([Uint8Array.from(atob(encoded),c=>c.charCodeAt(0))], 'probe-green.png', {type:'image/png'}));
                      const event=new ClipboardEvent('paste',{clipboardData:transfer,bubbles:true,cancelable:true});
                      document.activeElement.dispatchEvent(event);
                      return {before,handled:event.defaultPrevented};
                    }""", base64.b64encode(buffer.getvalue()).decode("ascii"))
                    page.wait_for_timeout(4000)
                    result['after'] = page.locator('[data-block-type="image"]').evaluate_all("nodes => nodes.map(e => e.getAttribute('data-record-id'))")
                    print("SELECTED_PASTE " + json.dumps(result, ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "test-engine-selected":
                try:
                    import importlib
                    from pathlib import Path
                    from uuid import uuid4
                    from . import editor, engine
                    from .journal import open_journal
                    importlib.reload(editor)
                    importlib.reload(engine)
                    page = session.target()
                    root = Path(__file__).resolve().parent.parent / "data" / "live-probe"
                    root.mkdir(parents=True, exist_ok=True)
                    source = root / f"selected-{uuid4().hex[:8]}.md"
                    source.write_text("![待替换](../../examples/images/红色示例.png)", encoding="utf-8")
                    store, _, _, _ = open_journal(root / "tasks", source, "repair", page.url)
                    result = engine.TaskRunner(page, store, manual=lambda _: True,
                        progress=lambda msg, _: print(msg, flush=True)).run()
                    print("SELECTED_ENGINE_RESULT " + json.dumps([{"status": i["status"], "error": i["error"]} for i in result["images"]], ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command in ("test-long-setup", "test-long-engine", "verify-long"):
                try:
                    import importlib
                    from pathlib import Path
                    from uuid import uuid4
                    from . import editor, engine
                    from .journal import Journal, document_identity, open_journal
                    importlib.reload(editor)
                    importlib.reload(engine)
                    page = session.target()
                    expected_test_doc = os.getenv("FMH_TEST_DOC", "")
                    if not expected_test_doc or document_identity(page.url) != document_identity(expected_test_doc):
                        raise RuntimeError("只允许在显式指定的测试文档中运行此诊断。")
                    root = Path(__file__).resolve().parent.parent / "data" / "live-probe"
                    root.mkdir(parents=True, exist_ok=True)
                    if command == "test-long-setup":
                        source = root / f"long-{uuid4().hex[:8]}.md"
                        source.write_text("\n\n".join(
                            f"长文档测试段落 {i:02d}，用于验证滚动加载与图片顺序。" +
                            ("\n\n![示例图](../../examples/images/蓝色示例.png)" if i in (2, 12, 24, 36) else "")
                            for i in range(42)), encoding="utf-8")
                        store, record, plan, _ = open_journal(root / "tasks", source, "import", page.url)
                        rich = editor.RichEditor(page)
                        rich.root.evaluate("""root => {
                          const host=[...root.querySelectorAll('[contenteditable="true"]')].at(-1);
                          if(!host) throw Error('No editable body');
                          host.focus(); const r=document.createRange(); r.selectNodeContents(host);r.collapse(false);
                          const s=window.getSelection();s.removeAllRanges();s.addRange(r);
                          window.__fmhRange=r.cloneRange();window.__fmhHost=host;window.__fmhImageSelection=null;
                        }""")
                        result=rich.paste_html_synthetic(plan.rich_html, plan.plain_text)
                        page.wait_for_timeout(3500)
                        text=rich.scan_document_text()
                        if not result.get("handled") or not all(text.count(i.marker)==1 for i in plan.images):
                            raise RuntimeError("长文档示例粘贴结果无法确认，未开始图片处理。")
                        record["body_state"]="DONE"
                        with store.locked():
                            store.write(record)
                        print(f"LONG_SETUP markers={len(plan.images)}", flush=True)
                    else:
                        candidates=[]
                        for path in (root / "tasks").glob("*.json"):
                            journal=Journal(path)
                            record=journal.read()
                            if Path(record.get("source_path", "")).name.startswith("long-") and record.get("document")==document_identity(page.url):
                                candidates.append(path)
                        if not candidates:
                            raise RuntimeError("未找到当前测试文档的长文档任务。")
                        store=Journal(max(candidates,key=lambda p:p.stat().st_mtime_ns))
                        record=store.read()
                        if command == "test-long-engine" and record["body_state"] == "PENDING":
                            text=editor.RichEditor(page).scan_document_text()
                            if not all(text.count(i["marker"])==1 for i in record["images"]):
                                raise RuntimeError("无法核对长文档示例标记，未开始图片处理。")
                            record["body_state"]="DONE"
                            with store.locked():
                                store.write(record)
                        runner=engine.TaskRunner(page, store, progress=lambda msg, _: print(msg, flush=True))
                        result=runner.verify() if command == "verify-long" else runner.run()
                        print("LONG_RESULT " + json.dumps([i["status"] for i in result["images"]], ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command in ("test-html", "test-image"):
                try:
                    import importlib
                    import io
                    from PIL import Image
                    from . import editor as editor_module
                    from .images import ImageData
                    importlib.reload(editor_module)
                    page = session.target()
                    if command == "test-html" and not page.locator('#docx .page-block-children [contenteditable="true"]').count():
                        empty_hint = page.get_by_text('输入“/”快速插入内容', exact=False)
                        if empty_hint.count():
                            empty_hint.first.click(timeout=3000)
                    editor = editor_module.RichEditor(page)
                    if command == "test-html":
                        editor.select_blank_position()
                        result = editor.paste_html_synthetic("<p>助手测试 A</p><p>FMH_PROBE_IMAGE</p><p>助手测试 B</p>",
                                                             "助手测试 A\nFMH_PROBE_IMAGE\n助手测试 B")
                    else:
                        editor.select_marker("FMH_PROBE_IMAGE")
                        buffer = io.BytesIO()
                        Image.new("RGB", (24, 24), "blue").save(buffer, "PNG")
                        asset = ImageData(buffer.getvalue(), "probe.png", "PNG", "probe")
                        result = editor.paste_image_synthetic(asset)
                    page.wait_for_timeout(4000)
                    snap = editor.snapshot()
                    print(json.dumps({"paste": result, "body_text": snap["text"],
                                      "images": [{"loaded": x["loaded"], "width": x["width"],
                                                  "scheme": x["src"].split(":", 1)[0]} for x in snap["images"]]},
                                     ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "test-engine":
                try:
                    import io
                    from pathlib import Path
                    from uuid import uuid4
                    from PIL import Image
                    from .editor import RichEditor
                    from .engine import TaskRunner
                    from .journal import open_journal
                    page = session.target()
                    editor = RichEditor(page)
                    editor.root.evaluate("""root => {
                      const host=[...root.querySelectorAll('[contenteditable="true"]')].at(-1);
                      if(!host) throw Error('No editable body');
                      host.focus();const r=document.createRange();r.selectNodeContents(host);r.collapse(false);
                      const s=window.getSelection();s.removeAllRanges();s.addRange(r);
                      window.__fmhRange=r.cloneRange();window.__fmhHost=host;
                    }""")
                    editor.paste_html_synthetic("<p>![助手测试](probe.png)</p>", "![助手测试](probe.png)")
                    page.wait_for_timeout(1500)
                    root = Path(__file__).resolve().parent.parent / "data" / "live-probe"
                    root.mkdir(parents=True, exist_ok=True)
                    source = root / f"probe-{uuid4().hex[:8]}.md"
                    source.write_text("![助手测试](probe.png)", encoding="utf-8")
                    Image.new("RGB", (24, 24), "red").save(root / "probe.png")
                    store, _, _, _ = open_journal(root / "tasks", source, "repair", page.url)
                    result = TaskRunner(page, store, paste_mode="synthetic", progress=lambda msg, _: print(msg, flush=True)).run()
                    print("ENGINE_RESULT " + json.dumps([{"status": i["status"], "error": i["error"]} for i in result["images"]], ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
            elif command == "verify-engine":
                try:
                    from pathlib import Path
                    from .engine import TaskRunner
                    from .journal import Journal
                    tasks = list((Path(__file__).resolve().parent.parent / "data" / "live-probe" / "tasks").glob("*.json"))
                    if not tasks:
                        raise RuntimeError("未找到测试任务。")
                    latest = max(tasks, key=lambda p: p.stat().st_mtime_ns)
                    result = TaskRunner(session.target(), Journal(latest)).verify()
                    print("VERIFY_RESULT " + json.dumps([{"status": i["status"], "error": i["error"]} for i in result["images"]], ensure_ascii=False), flush=True)
                except Exception as exc:
                    print(f"TEST_ERROR {type(exc).__name__}: {exc}", flush=True)
    finally:
        session.close()


if __name__ == "__main__":
    main()
