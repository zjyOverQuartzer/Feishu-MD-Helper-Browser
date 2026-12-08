from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

from PIL import Image
import pytest
from playwright.sync_api import sync_playwright

from app.editor import EditorError, RichEditor
from app.engine import Cancelled, TaskRunner
from app.journal import open_journal

MOCK_HTML = r"""<!doctype html><meta charset="utf-8">
<style>#editor {min-height:160px;border:1px solid #aaa} img {display:inline-block}</style>
<div id="docx"><div id="editor" data-fmh-editor contenteditable="true"></div></div>
<script>
const editor=document.querySelector('#editor');
editor.addEventListener('paste', e => {
  if(window.rejectPaste) return;
  e.preventDefault();
  const range=window.getSelection().getRangeAt(0).cloneRange();
  if(e.clipboardData.files.length){
    const file=e.clipboardData.files[0], reader=new FileReader();
    reader.onload=()=>{ const img=new Image(); img.src=reader.result;
      range.deleteContents();range.insertNode(img);
      if(window.corruptText) editor.append('额外改动'); };
    reader.readAsDataURL(file);
  }else{
    range.deleteContents();
    range.insertNode(range.createContextualFragment(e.clipboardData.getData('text/html') || e.clipboardData.getData('text/plain')));
  }
});
</script>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        data = MOCK_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def web():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        yield browser, f"http://127.0.0.1:{server.server_port}/docx/test"
        browser.close()
    server.shutdown()
    server.server_close()


@pytest.fixture
def page(web):
    browser, url = web
    page = browser.new_page()
    page.goto(url)
    yield page
    page.close()


def image(path, color):
    Image.new("RGB", (4, 4), color).save(path)


def task(tmp_path, page, body, mode="import"):
    source = tmp_path / "中文.md"
    source.write_text(body, encoding="utf-8")
    journal, _, _, _ = open_journal(tmp_path / "tasks", source, mode, page.url, allow_local_test=True)
    return journal


def run(page, journal, **kwargs):
    return TaskRunner(page, journal, paste_mode="synthetic", allow_local_test=True, **kwargs).run()


def test_import_interleaved_images_and_resume_without_duplicates(tmp_path, page):
    image(tmp_path / "a.png", "red")
    image(tmp_path / "b.png", "blue")
    journal = task(tmp_path, page, "文字 A\n\n![a](a.png)\n\n文字 B\n\n![b](b.png)\n\n文字 C")
    result = run(page, journal)
    assert [item["status"] for item in result["images"]] == ["DISPLAYED", "DISPLAYED"]
    order = page.locator("#editor").evaluate("e => [...e.children].map(x => ({text:x.innerText, img:x.querySelector('img') !== null}))")
    assert [x["text"] for x in order if x["text"] and x["text"].strip()] == ["文字 A", "文字 B", "文字 C"]
    assert page.locator("#editor img").count() == 2
    run(page, journal)
    assert page.locator("#editor img").count() == 2


def test_missing_image_does_not_stop_later_images(tmp_path, page):
    image(tmp_path / "b.png", "blue")
    journal = task(tmp_path, page, "A\n\n![a](missing.png)\n\nB\n\n![b](b.png)\n\nC")
    result = run(page, journal)
    assert [i["status"] for i in result["images"]] == ["FAILED", "DISPLAYED"]
    assert page.locator("#editor img").count() == 1
    image(tmp_path / "missing.png", "red")
    result = TaskRunner(page, journal, paste_mode="synthetic", allow_local_test=True).run(retry_failed_only=True)
    assert [i["status"] for i in result["images"]] == ["DISPLAYED", "DISPLAYED"]
    assert page.locator("#editor img").count() == 2


def test_repair_existing_doc_only_changes_unique_image_syntax(tmp_path, page):
    image(tmp_path / "a.png", "red")
    page.locator("#editor").evaluate("e => e.innerText='之前的文字\\n![a](a.png)\\n之后的文字'")
    journal = task(tmp_path, page, "之前的文字\n\n![a](a.png)\n\n之后的文字", mode="repair")
    result = run(page, journal)
    assert result["images"][0]["status"] == "DISPLAYED"
    assert page.locator("#editor").inner_text().replace("\n", "") == "之前的文字之后的文字"
    assert page.locator("#editor img").count() == 1


def test_existing_nonempty_document_is_not_imported(tmp_path, page):
    page.locator("#editor").evaluate("e => e.innerText='保留正文'")
    journal = task(tmp_path, page, "新内容")
    with pytest.raises(EditorError, match="空白"):
        run(page, journal)
    assert page.locator("#editor").inner_text() == "保留正文"


def test_paste_with_unknown_result_is_not_repeated(tmp_path, page):
    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "![a](a.png)")
    page.evaluate("window.rejectPaste=true")
    with pytest.raises(EditorError, match="模拟正文粘贴"):
        run(page, journal)
    assert journal.read()["body_state"] == "PASTING"
    page.evaluate("window.rejectPaste=false")
    with pytest.raises(EditorError, match="结果不明确"):
        run(page, journal)
    assert page.locator("#editor").inner_text() == ""


def test_same_image_occurrences_keep_distinct_positions(tmp_path, page):
    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "前\n\n![a](a.png)\n\n中\n\n![a](a.png)\n\n后")
    result = run(page, journal)
    assert [i["status"] for i in result["images"]] == ["DISPLAYED", "DISPLAYED"]
    assert result["images"][0]["sha256"] == result["images"][1]["sha256"]
    run(page, journal)
    assert page.locator("#editor img").count() == 2


def test_verify_without_navigation_does_not_claim_refreshed(tmp_path, page):
    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "![a](a.png)")
    run(page, journal)
    result = TaskRunner(page, journal, allow_local_test=True).verify()
    assert result["images"][0]["status"] == "DISPLAYED"
    assert "刷新" in result["images"][0]["error"]


def test_reloaded_blob_is_not_claimed_as_https_verification(tmp_path, page):
    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "![a](a.png)")
    run(page, journal)
    page.evaluate("""async () => {
      const img=document.querySelector('#editor img');
      img.parentElement.setAttribute('data-record-id','image-1');
      const blob=await (await fetch(img.src)).blob();
      await new Promise(resolve=>{img.onload=resolve;img.src=URL.createObjectURL(blob);});
    }""")
    record = journal.read()
    record["images"][0]["evidence"]["record_id"] = "image-1"
    record["images"][0]["evidence"]["navigation_id"] = "previous-navigation"
    journal.write(record)
    result = TaskRunner(page, journal, allow_local_test=True).verify(timeout_ms=500)
    assert result["images"][0]["status"] == "RELOADED"
    assert "无法" in result["images"][0]["error"]


def test_manual_selection_replaces_only_the_selected_duplicate_reference(tmp_path, page):
    image(tmp_path / "a.png", "red")
    page.locator("#editor").evaluate("e => e.innerText='先 ![a](a.png) 再 ![a](a.png) 后'")
    journal = task(tmp_path, page, "![a](a.png)", mode="repair")

    def choose_second(_):
        page.locator("#editor").evaluate("""e => {
          const text=e.firstChild, needle='![a](a.png)', start=text.data.lastIndexOf(needle);
          const r=document.createRange(); r.setStart(text,start); r.setEnd(text,start+needle.length);
          const s=window.getSelection(); s.removeAllRanges(); s.addRange(r);
        }""")
        return True

    result = run(page, journal, manual=choose_second)
    assert result["images"][0]["status"] == "DISPLAYED"
    assert page.locator("#editor").inner_text() == "先 ![a](a.png) 再  后"
    assert page.locator("#editor img").count() == 1


def test_manual_image_block_replacement_preserves_neighbor_blocks(tmp_path, page):
    import base64
    image(tmp_path / "a.png", "red")
    encoded = base64.b64encode((tmp_path / "a.png").read_bytes()).decode("ascii")
    page.evaluate("""encoded => {
      const root=document.querySelector('#editor');
      root.innerHTML='<p>前</p><div data-block-type="image" data-record-id="old">'+
        '<span>图片已失效</span><div class="image-block active"><img src="data:image/png;base64,'+encoded+'"></div></div><p>后</p>';
      const host=document.createElement('textarea'); host.className='docx-selection-hidden-textarea';
      document.body.append(host);
      host.addEventListener('paste', e => {
        e.preventDefault(); const reader=new FileReader();
        reader.onload=()=>{const block=root.querySelector('[data-record-id="old"]');
          block.setAttribute('data-record-id','new'); block.querySelector('img').src=reader.result;
          block.querySelector('span').remove(); block.querySelector('.image-block').classList.remove('active');};
        reader.readAsDataURL(e.clipboardData.files[0]);
      });
      host.focus();
    }""", encoded)
    journal = task(tmp_path, page, "![缺图](a.png)", mode="repair")
    result = run(page, journal, manual=lambda _: True)
    assert result["images"][0]["status"] == "DISPLAYED"
    assert page.locator("#editor img").count() == 1
    assert page.locator("#editor").inner_text().replace("\n", "") == "前后"
    assert page.locator('[data-record-id="new"]').count() == 1


def test_manual_stop_keeps_pending_and_can_continue(tmp_path, page):
    image(tmp_path / "a.png", "red")
    page.locator("#editor").evaluate("e => e.innerText='普通正文'")
    journal = task(tmp_path, page, "![a](a.png)", mode="repair")
    with pytest.raises(Cancelled, match="安全停止"):
        run(page, journal, manual=lambda _: "stop")
    assert journal.read()["images"][0]["status"] == "PENDING"
    assert page.locator("#editor").inner_text() == "普通正文"
    assert page.locator("#editor img").count() == 0


def test_manual_skip_marks_only_current_image_failed(tmp_path, page):
    image(tmp_path / "a.png", "red")
    page.locator("#editor").evaluate("e => e.innerText='普通正文'")
    journal = task(tmp_path, page, "![a](a.png)", mode="repair")
    result = run(page, journal, manual=lambda _: "skip")
    assert result["images"][0]["status"] == "FAILED"
    assert "跳过" in result["images"][0]["error"]
    assert page.locator("#editor").inner_text() == "普通正文"


def test_noneditable_toolbar_text_does_not_shift_image_positions(tmp_path, page):
    image(tmp_path / "a.png", "red")
    page.evaluate("""() => {
      const root=document.querySelector('#editor');
      root.addEventListener('paste', e => {
        if(e.clipboardData.files.length) return;
        const toolbar=document.createElement('span');
        toolbar.setAttribute('contenteditable','false'); toolbar.innerText='复制代码';
        root.prepend(toolbar);
      });
    }""")
    journal = task(tmp_path, page, "代码示例\n\n![a](a.png)\n\n结束")
    result = run(page, journal)
    assert result["images"][0]["status"] == "DISPLAYED"
    assert page.locator("#editor img").count() == 1
    run(page, journal)
    assert page.locator("#editor img").count() == 1


def test_virtualized_text_is_scanned_and_marker_found_after_scrolling(page):
    marker = "FMH_" + "a" * 32 + "_00017_END"
    rows = [f"段落编号{i:02d}abcdefghijk" for i in range(18)]
    rows[-1] = marker
    page.set_content("""<style>
      #scroll {height:280px;overflow:auto} #editor {height:1170px;position:relative}
      .row {position:absolute;height:50px;left:0;right:0}
      </style><div id="docx"><div id="scroll"><div id="editor" data-fmh-editor></div></div></div>""")
    page.evaluate("""items => {
      const root=document.querySelector('#editor'), scroller=document.querySelector('#scroll');
      function render(){
        const first=Math.max(0, Math.floor(scroller.scrollTop/65)-3);
        const last=Math.min(items.length, Math.ceil((scroller.scrollTop+scroller.clientHeight)/65)+3);
        root.innerHTML='';
        function add(i){
          const row=document.createElement('div'); row.className='row'; row.style.top=(i*65)+'px';
          row.setAttribute('data-block-id',String(i)); row.setAttribute('data-block-type','text');
          row.contentEditable='true'; row.textContent=items[i]; root.append(row);
        }
        for(let i=first;i<last;i++) add(i);
        if(last<items.length) add(items.length-1); // A distant focused block remains mounted.
      }
      scroller.addEventListener('scroll',render); render();
    }""", rows)
    editor = RichEditor(page, allow_data_images=True)
    assert editor.scan_document_text() == "".join(rows)
    selected = editor.select_marker(marker)
    assert selected["text"] == marker
    assert page.evaluate("window.getSelection().toString()") == marker


def test_viewport_snapshot_excludes_stale_text_inside_large_list_block(page):
    page.set_content("""<style>
      #scroll {height:300px;overflow:auto} #editor {height:900px;position:relative}
      .bullet {position:absolute;top:10px;height:100px} .visible {position:absolute;top:300px}
      </style><div id="docx"><div id="scroll"><div id="editor" data-fmh-editor>
        <div class="bullet" data-block-id="old" data-block-type="bullet" contenteditable="true">旧标题</div>
        <div class="visible" data-block-id="new" data-block-type="text" contenteditable="true">当前正文</div>
      </div></div></div>""")
    editor = RichEditor(page, allow_data_images=True)
    editor._scroll(250)
    page.wait_for_timeout(100)
    assert editor.snapshot(near_viewport=True)["text"].strip() == "当前正文"


def test_import_continues_images_across_virtualized_views(tmp_path, page):
    image(tmp_path / "a.png", "red")
    source = tmp_path / "virtual.md"
    source.write_text("\n\n".join(f"段落 {i}" + ("\n\n![a](a.png)" if i in (1, 5, 10, 16) else "")
                                  for i in range(18)), encoding="utf-8")
    journal, record, plan, _ = open_journal(tmp_path / "tasks", source, "import", page.url, allow_local_test=True)
    record["body_state"] = "DONE"
    journal.write(record)
    rows = []
    marker_index = 0
    for i in range(18):
        rows.append(f"段落{i}")
        if i in (1, 5, 10, 16):
            rows.append(plan.images[marker_index].marker)
            marker_index += 1
    page.set_content("""<style>
      #scroll {height:280px;overflow:auto} #editor {height:1430px;position:relative}
      .row {position:absolute;height:50px;left:0;right:0} img {width:12px;height:12px}
      </style><div id="docx"><div id="scroll"><div id="editor" data-fmh-editor></div></div></div>""")
    page.evaluate("""texts => {
      const root=document.querySelector('#editor'), scroller=document.querySelector('#scroll');
      window.items=texts.map((text,index)=>({text,index,image:''}));
      function render(){
        const first=Math.max(0, Math.floor(scroller.scrollTop/65)-3);
        const last=Math.min(window.items.length, Math.ceil((scroller.scrollTop+scroller.clientHeight)/65)+3);
        root.innerHTML='';
        for(let i=first;i<last;i++){
          const item=window.items[i], row=document.createElement('div');
          row.className='row'; row.style.top=(i*65)+'px'; row.setAttribute('data-block-id',String(i));
          row.setAttribute('data-record-id',(item.image?'img':'text')+i);
          if(item.image){ row.setAttribute('data-block-type','image');
            const img=document.createElement('img'); img.src=item.image; row.append(img);
          } else {row.contentEditable='true';row.textContent=item.text;}
          root.append(row);
        }
      }
      root.addEventListener('paste', e=>{
        if(!e.clipboardData.files.length)return;
        e.preventDefault(); const row=e.target.closest('[data-block-id]');
        const index=Number(row.getAttribute('data-block-id')), reader=new FileReader();
        reader.onload=()=>{window.items[index].image=reader.result;window.items[index].text='';render();};
        reader.readAsDataURL(e.clipboardData.files[0]);
      });
      scroller.addEventListener('scroll',render); render();
    }""", rows)
    result = run(page, journal)
    assert [i["status"] for i in result["images"]] == ["DISPLAYED"] * 4
    assert page.evaluate("window.items.filter(i=>i.image).length") == 4
    run(page, journal)
    assert page.evaluate("window.items.filter(i=>i.image).length") == 4


def test_uncertain_result_is_recovered_only_when_image_and_context_match(tmp_path, page):
    import base64
    image(tmp_path / "a.png", "red")
    image(tmp_path / "b.png", "blue")
    journal = task(tmp_path, page, "前\n\n![a](a.png)\n\n![b](b.png)\n\n后")
    result = run(page, journal)
    assert [i["status"] for i in result["images"]] == ["DISPLAYED", "DISPLAYED"]
    page.locator("#editor img").nth(0).evaluate("e=>e.parentElement.setAttribute('data-record-id','first')")
    page.locator("#editor img").nth(1).evaluate("e=>e.parentElement.setAttribute('data-record-id','second')")
    result["images"][0]["evidence"]["record_id"] = "first"
    result["images"][1]["status"] = "UNKNOWN"
    result["images"][1].pop("evidence", None)
    journal.write(result)
    red = "data:image/png;base64," + base64.b64encode((tmp_path / "a.png").read_bytes()).decode("ascii")
    blue = "data:image/png;base64," + base64.b64encode((tmp_path / "b.png").read_bytes()).decode("ascii")
    page.locator("#editor img").nth(1).evaluate("(e,src)=>e.src=src", red)
    with pytest.raises(EditorError, match="不明确"):
        run(page, journal)
    assert journal.read()["images"][1]["status"] == "UNKNOWN"
    page.locator("#editor img").nth(1).evaluate("(e,src)=>e.src=src", blue)
    page.wait_for_function("document.querySelectorAll('#editor img')[1].complete")
    result = run(page, journal)
    assert [i["status"] for i in result["images"]] == ["DISPLAYED", "DISPLAYED"]
    assert result["images"][1]["recovery"]["method"] == "text-position-thumbnail"
    assert page.locator("#editor img").count() == 2


def test_previous_image_and_following_text_anchor_survive_virtualized_prefix():
    from app.editor import UncertainResult
    class FakePage:
        def wait_for_timeout(self, _ms):
            pass
    class FakeEditor:
        page = FakePage()
        allow_data_images = True
        def snapshot(self):
            return {"text":"后续标记", "images":[
                {"record_id":"previous", "src":"https://example.org/previous", "loaded":True, "prefix":""},
                {"record_id":"new", "src":"data:image/png;base64,AA", "loaded":True, "prefix":""},
            ]}
    before = {"text":"较长的前文信息" * 5 + "定位标记" + "后续标记", "images":[
        {"record_id":"previous", "src":"https://example.org/previous", "loaded":True, "prefix":""}]}
    selection = {"prefix":"较长的前文信息" * 5, "text":"定位标记", "previous_record_id":"previous"}
    _, image_result = RichEditor.wait_image(FakeEditor(), before, selection, timeout_ms=50)
    assert image_result["record_id"] == "new"
    selection["previous_record_id"] = "unrelated"
    with pytest.raises(UncertainResult):
        RichEditor.wait_image(FakeEditor(), before, selection, timeout_ms=5)


def test_virtualized_text_can_join_across_a_shared_image_block():
    from app.editor import UncertainResult, _join_with_image_anchor
    before = {"text":"前文", "images":[{"record_id":"same", "prefix":"前文"}]}
    after = {"text":"后文", "images":[{"record_id":"same", "prefix":""}]}
    assert _join_with_image_anchor("前文", before, after) == "前文后文"
    after["images"][0]["record_id"] = "different"
    with pytest.raises(UncertainResult):
        _join_with_image_anchor("前文", before, after)


def test_recovery_uses_previous_image_when_prefix_is_not_rendered(tmp_path):
    import hashlib
    from types import SimpleNamespace
    image(tmp_path / "b.png", "blue")
    data = (tmp_path / "b.png").read_bytes()
    first = {"index":0,"marker":"M0","status":"DISPLAYED","evidence":{"record_id":"previous"}}
    second = {"index":1,"marker":"M1","status":"UNKNOWN","sha256":hashlib.sha256(data).hexdigest(),
              "source":"b.png","source_url":"","local_path":str(tmp_path / "b.png"),"remote":False}
    record = {"mode":"import", "images":[first,second]}
    class FakeEditor:
        frame = SimpleNamespace(evaluate=lambda _: "new-navigation")
        def scan_document_text(self, **_): return "较长前文后续"
        def reveal_image_record(self, *_args, **_kwargs): return True
        def image_similarity(self, _): return [{"record_id":"candidate","mae":0.1}]
        def snapshot(self):
            return {"text":"后续", "images":[
                {"record_id":"previous","prefix":"","loaded":True,"width":4,"height":4},
                {"record_id":"candidate","prefix":"","loaded":True,"width":4,"height":4},
            ]}
        def guard_changed(self): return False
    class FakeJournal:
        def write(self, _): pass
    runner = TaskRunner(None, FakeJournal())
    runner._assert_target = lambda _: None
    assert runner._recover_unknown(FakeEditor(), record, SimpleNamespace(plain_text="较长前文M0M1后续"), second)
    assert second["status"] == "DISPLAYED" and second["evidence"]["record_id"] == "candidate"


@pytest.mark.parametrize("candidate_ids,should_recover", [(["last"], True), (["last", "duplicate"], False)])
def test_recovery_scans_distant_last_image_and_rejects_ambiguity(tmp_path, candidate_ids, should_recover):
    import hashlib
    from types import SimpleNamespace

    image(tmp_path / "b.png", "blue")
    data = (tmp_path / "b.png").read_bytes()
    first = {"index":0,"marker":"M0","status":"DISPLAYED","evidence":{"record_id":"previous"}}
    second = {"index":1,"marker":"M1","status":"UNKNOWN","sha256":hashlib.sha256(data).hexdigest(),
              "source":"b.png","source_url":"","local_path":str(tmp_path / "b.png"),"remote":False}
    record = {"mode":"import", "images":[first,second]}

    class DistantEditor:
        frame = SimpleNamespace(evaluate=lambda _: "new-navigation")
        current = None
        def scan_document_text(self, **_): return "较长前文后续"
        def reveal_image_record(self, *_args, **_kwargs): return True
        def guard_changed(self): return False
        def snapshot(self):
            return {"text":"较长前文", "images":[{"record_id":"previous", "prefix":"", "loaded":True}]}
        def image_similarity(self, _):
            return [{"record_id":self.current, "mae":0.1}] if self.current else []
        def image_windows(self, **_):
            for candidate in candidate_ids:
                self.current = candidate
                yield {"text":"较长前文后续", "images":[
                    {"record_id":candidate, "prefix":"较长前文", "loaded":True, "width":4, "height":4}
                ]}

    writes = []
    runner = TaskRunner(None, SimpleNamespace(write=lambda value: writes.append(value)))
    runner._assert_target = lambda _: None
    result = runner._recover_unknown(DistantEditor(), record, SimpleNamespace(plain_text="较长前文M0M1后续"), second)
    assert result is should_recover
    assert second["status"] == ("DISPLAYED" if should_recover else "UNKNOWN")
    assert bool(writes) is should_recover


@pytest.mark.parametrize(
    "exact_bytes,exact_pixels,previous_block,block_ids,suffix,should_recover",
    [
        (True, False, "previous", ["previous", "candidate"], "后续", True),
        (False, True, "previous", ["previous", "candidate"], "后续", True),
        (False, False, "previous", ["previous", "candidate"], "后续", False),
        (True, False, "other", ["previous", "candidate"], "后续", False),
        (True, False, "previous", ["previous", "other", "candidate"], "后续", False),
        (True, False, "previous", ["previous", "candidate", "candidate"], "后续", False),
        (True, False, "previous", ["previous", "candidate"], "错误位置", False),
    ],
)
def test_recovery_scans_adjacent_images_only_with_exact_content(
    tmp_path, exact_bytes, exact_pixels, previous_block, block_ids, suffix, should_recover,
):
    import hashlib
    from types import SimpleNamespace

    image(tmp_path / "b.png", "blue")
    data = (tmp_path / "b.png").read_bytes()
    first = {"index":0, "marker":"M0", "status":"DISPLAYED", "evidence":{"record_id":"previous"}}
    second = {"index":1, "marker":"M1", "status":"UNKNOWN", "sha256":hashlib.sha256(data).hexdigest(),
              "source":"b.png", "source_url":"", "local_path":str(tmp_path / "b.png"), "remote":False}
    record = {"mode":"import", "images":[first, second]}

    class VirtualizedEditor:
        frame = SimpleNamespace(evaluate=lambda _: "navigation")
        def scan_document_text(self, **_): return "较长前文后续"
        def reveal_image_record(self, *_args, **_kwargs): return True
        def guard_changed(self): return False
        def snapshot(self):
            return {"text":suffix, "images":[{"record_id":"candidate", "prefix":"", "loaded":True}]}
        def image_similarity(self, _):
            return [{"record_id":"candidate", "mae":0.1,
                     "exact_bytes":exact_bytes, "exact_pixels":exact_pixels}]
        def image_windows(self, **_):
            yield {"text":suffix, "image_blocks":block_ids, "images":[
                {"record_id":"previous", "prefix":"", "loaded":True},
                {"record_id":"candidate", "previous_image_record_id":previous_block,
                 "prefix":"", "loaded":True, "width":4, "height":4},
            ]}

    writes = []
    runner = TaskRunner(None, SimpleNamespace(write=lambda value: writes.append(value)))
    runner._assert_target = lambda _: None
    result = runner._recover_unknown(VirtualizedEditor(), record, SimpleNamespace(plain_text="较长前文M0M1后续"), second)

    assert result is should_recover
    assert second["status"] == ("DISPLAYED" if should_recover else "UNKNOWN")
    assert bool(writes) is should_recover


def test_image_snapshot_and_similarity_report_exact_adjacent_images(tmp_path, page):
    import base64

    image(tmp_path / "a.png", "red")
    image(tmp_path / "b.png", "blue")
    data = (tmp_path / "b.png").read_bytes()
    with Image.open(tmp_path / "b.png") as original:
        original.save(tmp_path / "reencoded.png", compress_level=0)
    assert (tmp_path / "reencoded.png").read_bytes() != data
    page.set_content('''<div data-fmh-editor contenteditable="true">
      <div data-block-type="image" data-record-id="previous"><img></div>
      <div data-block-type="image" data-record-id="candidate"><img></div></div>''')
    for i, path in enumerate((tmp_path / "a.png", tmp_path / "reencoded.png")):
        src = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
        page.locator("img").nth(i).evaluate("(img, src) => img.src = src", src)
    page.wait_for_function("[...document.querySelectorAll('img')].every(i => i.complete && i.naturalWidth)")
    editor = RichEditor(page, allow_data_images=True)

    snapshot = editor.snapshot()
    matches = {match["record_id"]: match for match in editor.image_similarity(data)}

    assert snapshot["images"][1]["previous_image_record_id"] == "previous"
    assert matches["candidate"]["exact_bytes"] is False
    assert matches["candidate"]["exact_pixels"] is True
    assert matches["previous"]["exact_bytes"] is False
    assert matches["previous"]["exact_pixels"] is False

    original_src = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
    page.locator("img").nth(1).evaluate("(img, src) => img.src = src", original_src)
    page.wait_for_function("document.querySelectorAll('img')[1].complete && document.querySelectorAll('img')[1].naturalWidth")
    exact = {match["record_id"]: match for match in editor.image_similarity(data)}["candidate"]
    assert exact["exact_bytes"] is True


def test_retry_reports_images_that_remain_pending(tmp_path, page, monkeypatch):
    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "正文\n\n![a](a.png)\n\n![b](a.png)")
    record = journal.read()
    record["body_state"] = "DONE"
    record["images"][0]["status"] = "DISPLAYED"
    journal.write(record)
    messages, visited = [], []
    monkeypatch.setattr(TaskRunner, "_run_image", lambda self, editor, record, item, plan: visited.append(item["index"]))
    runner = TaskRunner(page, journal, allow_local_test=True,
                        progress=lambda message, _: messages.append(message))
    result = runner.run(retry_failed_only=True)
    assert visited == [0]
    assert result["images"][1]["status"] == "PENDING"
    assert "待处理 1" in messages[-1] and "开始 / 继续" in messages[-1]


def test_verify_recovers_recorded_images_after_unrelated_prefix_is_removed(tmp_path, page):
    from app.engine import VERIFY_POSITION_ERROR

    image(tmp_path / "a.png", "red")
    image(tmp_path / "b.png", "blue")
    journal = task(tmp_path, page, "jdbc\n\n# jdbc入门:\n\n![a](a.png)\n\n![b](b.png)")
    result = run(page, journal)
    for index, item in enumerate(result["images"]):
        record_id = f"image-{index}"
        page.locator("#editor img").nth(index).evaluate("(element, id) => element.setAttribute('data-record-id', id)", record_id)
        item["evidence"].update(record_id=record_id, navigation_id="previous-navigation")
        item.update(status="UNKNOWN", error=VERIFY_POSITION_ERROR)
    journal.write(result)
    page.locator("#editor > p").first.evaluate("element => element.remove()")
    verified = TaskRunner(page, journal, allow_local_test=True).verify(timeout_ms=100)
    assert [item["status"] for item in verified["images"]] == ["DISPLAYED", "DISPLAYED"]
    assert page.locator("#editor img").count() == 2


def test_verify_retries_unresolved_image_after_time_budget(tmp_path, page, monkeypatch):
    from app.engine import VERIFY_POSITION_ERROR

    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "正文\n\n![a](a.png)")
    result = run(page, journal)
    page.locator("#editor img").evaluate("element => element.setAttribute('data-record-id', 'recorded')")
    item = result["images"][0]
    item["evidence"].update(record_id="recorded", navigation_id="previous-navigation")
    item.update(status="UNKNOWN", error=VERIFY_POSITION_ERROR)
    journal.write(result)
    original, calls = TaskRunner._evidence_match, []
    def delayed(self, editor, image, record):
        calls.append(image["index"])
        return None if len(calls) == 1 else original(self, editor, image, record)
    monkeypatch.setattr(TaskRunner, "_evidence_match", delayed)
    verified = TaskRunner(page, journal, allow_local_test=True).verify(timeout_ms=0)
    assert len(calls) == 2 and verified["images"][0]["status"] == "DISPLAYED"
    assert page.locator("#editor img").count() == 1


def test_shortened_prefix_requires_unique_source_context_and_neighbor(tmp_path):
    from types import SimpleNamespace

    source = tmp_path / "context.md"
    source.write_text("jdbc\n\n# jdbc入门:\n\n# jdbc入门:", encoding="utf-8")
    first = {"index":0, "marker":"M0", "evidence":{"record_id":"first", "prefix":"jdbcjdbc入门:"}}
    second = {"index":1, "marker":"M1", "evidence":{"record_id":"second", "prefix":"jdbcjdbc入门:"}}
    record = {"source_path":str(source), "images":[first, second]}
    class Editor:
        guard_active = False
        def snapshot(self):
            return {"images":[
                {"record_id":"first", "prefix":"jdbc入门:", "loaded":True},
                {"record_id":"second", "prefix":"jdbc入门:", "loaded":True},
            ]}
    runner = TaskRunner(None, SimpleNamespace())
    assert runner._evidence_match(Editor(), first, record) is None
    source.write_text("jdbc\n\n# jdbc入门:", encoding="utf-8")
    record["images"] = [first]
    assert runner._evidence_match(Editor(), first, record) is None


def test_resume_checks_document_before_pasting_pending_images(tmp_path, page, monkeypatch):
    import app.engine as engine

    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "原文\n\n![a](a.png)\n\n结尾")
    record = journal.read()
    record["body_state"] = "DONE"
    journal.write(record)
    page.locator("#editor").evaluate("e => e.innerText = '正文已被改动'")
    monkeypatch.setattr(engine, "RECOVERY_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(engine, "RECOVERY_RETRY_DELAY_MS", 0)
    with pytest.raises(EditorError, match="无法确认正文和剩余图片标记"):
        run(page, journal)
    assert journal.read()["images"][0]["status"] == "PENDING"
    assert page.locator("#editor").inner_text() == "正文已被改动"
    assert page.locator("#editor img").count() == 0


def test_changed_selection_is_detected_before_any_image_paste(tmp_path):
    from types import SimpleNamespace

    image(tmp_path / "a.png", "red")
    item = {"index":0, "status":"PENDING", "source":"a.png", "source_url":"",
            "local_path":str(tmp_path / "a.png"), "remote":False}
    record = {"mode":"import", "images":[item]}
    selections, pasted = [], []

    class MovingEditor:
        def guard_changed(self): return False
        def snapshot(self): return {"text":"变化后的正文"}

    runner = TaskRunner(SimpleNamespace(wait_for_timeout=lambda _: None), SimpleNamespace(write=lambda _: None))
    runner._assert_target = lambda _: None
    runner._select_image = lambda *_: (selections.append(True) or {"prefix":"原来的正文", "text":"标记"})
    runner._paste_image = lambda *_: pasted.append(True)
    with pytest.raises(EditorError, match="未粘贴该图片"):
        runner._run_image(MovingEditor(), record, item, None)
    assert len(selections) == 3 and not pasted
    assert item["status"] == "PENDING"


def test_waits_for_editor_to_become_editable(tmp_path, page, monkeypatch):
    import app.engine as engine

    journal = task(tmp_path, page, "稍后加载的正文")
    page.evaluate("""() => {
      const editor = document.querySelector('#editor');
      editor.removeAttribute('contenteditable');
      setTimeout(() => editor.setAttribute('contenteditable', 'true'), 1200);
    }""")
    monkeypatch.setattr(engine, "EDITOR_LOAD_TIMEOUT_SECONDS", 5)
    result = run(page, journal)
    assert result["body_state"] == "DONE"
    assert page.locator("#editor").inner_text() == "稍后加载的正文"


def test_editor_does_not_bind_to_outer_shell_during_delayed_body_load(page):
    page.set_content("""<div id="docx" class="garr-container-docx">
      <div contenteditable="true">工具栏</div><div class="page-block-children"></div></div>""")
    with pytest.raises(EditorError, match="无法唯一识别"):
        RichEditor(page, allow_data_images=True)
    page.locator(".page-block-children").evaluate(
        "body => body.innerHTML = '<div contenteditable=\"true\">正文</div>'")
    editor = RichEditor(page, allow_data_images=True)
    assert editor.root.get_attribute("class") == "page-block-children"
    assert editor.snapshot()["text"] == "正文"


@pytest.mark.parametrize("with_docx_shell", [False, True])
def test_editor_wiki_body_imports_with_or_without_docx_shell(tmp_path, page, monkeypatch, with_docx_shell):
    import app.engine as engine

    wiki_body = '''<div class="bear-web-x-container ccm-scope docx-in-wiki">
      <div class="page-block root-block"><div class="zone-container editor-kit-container">
      <div class="page-block-children"><div id="editor" contenteditable="true"></div></div>
      </div></div></div>'''
    if with_docx_shell:
        wiki_body = '<div id="docx">' + wiki_body + '</div>'
    html = MOCK_HTML.replace(
        '<div id="docx"><div id="editor" data-fmh-editor contenteditable="true"></div></div>',
        wiki_body,
    )
    page.set_content(html.replace('<script>\n', '<script>\n(() => {\n', 1).replace(
        '\n</script>', '\n})();\n</script>', 1,
    ))
    monkeypatch.setattr(engine, "EDITOR_LOAD_TIMEOUT_SECONDS", 1)
    image(tmp_path / "wiki.png", "red")
    journal = task(tmp_path, page, "飞书正文\n\n![图片](wiki.png)\n\n正文结束")

    result = run(page, journal)

    assert result["body_state"] == "DONE"
    assert [item["status"] for item in result["images"]] == ["DISPLAYED"]
    assert page.locator("#editor img").count() == 1
    assert page.locator("#editor").inner_text().split() == ["飞书正文", "正文结束"]


def test_editor_wiki_body_activates_empty_document(page):
    page.set_content('''<div class="ccm-scope docx-in-wiki">
      <div id="hint">输入“/”快速插入内容</div>
      <div class="page-block root-block"><div class="editor-kit-container">
      <div class="page-block-children"><div id="editor"></div></div>
      </div></div></div>
      <script>document.querySelector('#hint').onclick = () => {
        document.querySelector('#editor').setAttribute('contenteditable', 'true');
      };</script>''')

    editor = RichEditor(page, allow_data_images=True)

    assert editor.root.locator('[contenteditable="true"]').count() == 1
    editor.assert_blank()


def test_editor_wiki_body_rejects_multiple_candidates(page):
    page.set_content('''<div id="docx"><div class="page-block-children">
      <div contenteditable="true">正文一</div></div></div>
      <div class="ccm-scope docx-in-wiki"><div class="page-block root-block">
      <div class="editor-kit-container"><div class="page-block-children">
      <div contenteditable="true">正文二</div></div></div></div></div>''')

    with pytest.raises(EditorError, match="无法唯一识别"):
        RichEditor(page, allow_data_images=True)


def test_editor_wiki_body_rejects_candidates_in_separate_frames(page):
    page.set_content('''<div id="docx"><div class="page-block-children">
      <div contenteditable="true">正文一</div></div></div><iframe></iframe>''')
    page.locator("iframe").evaluate('''frame => {
      frame.contentDocument.body.innerHTML = `<div class="ccm-scope docx-in-wiki">
        <div class="page-block root-block"><div class="editor-kit-container">
        <div class="page-block-children"><div contenteditable="true">正文二</div></div>
        </div></div></div>`;
    }''')

    with pytest.raises(EditorError, match="无法唯一识别"):
        RichEditor(page, allow_data_images=True)


def test_code_language_repair_waits_for_real_body_instead_of_toolbar(tmp_path, page):
    from app.code_languages import CodeLanguageRepair

    source = tmp_path / "slow.md"
    source.write_text("```java\nConnection getConnection()\n```\n", encoding="utf-8")
    page.set_content("""<div id="docx" class="garr-container-docx"><div contenteditable="true">工具栏</div>
      <div class="page-block-children"></div></div><script>
      setTimeout(()=>{const body=document.querySelector('.page-block-children');body.innerHTML=`
        <div data-block-type="code" data-record-id="code-one"><div class="code-block-header" contenteditable="false">
        <button class="code-block-header-btn"><span>Plain Text</span></button></div>
        <div class="code-block-zone-container" contenteditable="true">Connection getConnection()</div></div>`;
        const button=body.querySelector('button');button.onclick=()=>{const item=document.createElement('div');
        item.setAttribute('role','menuitem');item.innerText='Java';item.onclick=()=>{button.querySelector('span').innerText='Java';item.remove();};document.body.append(item);};
      },1200);</script>""")
    result = CodeLanguageRepair(page, source, allow_local_test=True).run()
    assert result == {"changed":1, "already":0, "skipped":0}
    assert page.locator('.code-block-header-btn span').inner_text() == "Java"
    assert page.locator('.code-block-zone-container').inner_text() == "Connection getConnection()"


def test_recovery_waits_past_three_incomplete_scans(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace
    import app.engine as engine
    from app.editor import UncertainResult

    image(tmp_path / "b.png", "blue")
    data = (tmp_path / "b.png").read_bytes()
    first = {"index":0,"marker":"M0","status":"DISPLAYED","evidence":{"record_id":"previous"}}
    second = {"index":1,"marker":"M1","status":"UNKNOWN","sha256":hashlib.sha256(data).hexdigest(),
              "source":"b.png","source_url":"","local_path":str(tmp_path / "b.png"),"remote":False}
    record = {"mode":"import", "images":[first,second]}

    class FakePage:
        elapsed_ms = 0
        def wait_for_timeout(self, delay): self.elapsed_ms += delay

    class SlowEditor:
        frame = SimpleNamespace(evaluate=lambda _: "new-navigation")
        attempts = 0
        def scan_document_text(self, **_):
            self.attempts += 1
            if self.attempts == 1:
                raise UncertainResult("页面尚未拼接")
            return "较长前文后续" if self.attempts >= 5 else "较长前文"
        def reveal_image_record(self, *_args, **_kwargs): return True
        def image_similarity(self, _): return [{"record_id":"candidate","mae":0.1}]
        def snapshot(self):
            return {"text":"后续", "images":[
                {"record_id":"previous","prefix":"","loaded":True,"width":4,"height":4},
                {"record_id":"candidate","prefix":"","loaded":True,"width":4,"height":4},
            ]}
        def guard_changed(self): return False

    page = FakePage()
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: page.elapsed_ms / 1000))
    editor = SlowEditor()
    runner = TaskRunner(page, SimpleNamespace(write=lambda _: None))
    runner._assert_target = lambda _: None
    assert runner._recover_unknown(editor, record, SimpleNamespace(plain_text="较长前文M0M1后续"), second)
    assert editor.attempts == 5 and page.elapsed_ms == 4000
    assert second["status"] == "DISPLAYED" and second["evidence"]["record_id"] == "candidate"


def test_recovery_waits_for_slow_real_browser_render(tmp_path, page, monkeypatch):
    import base64
    import hashlib
    import app.engine as engine
    from app.planner import build_plan

    image(tmp_path / "a.png", "blue")
    data = (tmp_path / "a.png").read_bytes()
    journal = task(tmp_path, page, "前文\n\n![a](a.png)\n\n后文")
    record = journal.read()
    record["body_state"] = "DONE"
    item = record["images"][0]
    item.update(status="UNKNOWN", sha256=hashlib.sha256(data).hexdigest())
    journal.write(record)
    plan = build_plan(record["source_path"], nonce=record["nonce"])
    page.set_content('<div id="docx"><div id="editor" data-fmh-editor contenteditable="true">'
                     '前文<span data-record-id="candidate" data-block-type="image">'
                     '<img style="width:40px;height:40px"></span></div></div>')
    page.locator("img").evaluate("(img, src) => img.src = src", "data:image/png;base64," + base64.b64encode(data).decode())
    page.evaluate("setTimeout(() => document.querySelector('#editor').append('后文'), 3300)")
    page.wait_for_function("document.querySelector('img').complete && document.querySelector('img').naturalWidth > 0")
    editor = RichEditor(page, allow_data_images=True)
    editor.start_guard()
    monkeypatch.setattr(engine, "RECOVERY_TIMEOUT_SECONDS", 8)
    runner = TaskRunner(page, journal, allow_local_test=True)
    try:
        assert runner._recover_unknown(editor, record, plan, item)
    finally:
        editor.stop_guard()
    assert item["status"] == "DISPLAYED" and item["evidence"]["record_id"] == "candidate"
    assert page.locator("#editor img").count() == 1


def test_recovery_timeout_preserves_uncertain_state(monkeypatch):
    from types import SimpleNamespace
    import app.engine as engine

    class FakePage:
        elapsed_ms = 0
        def wait_for_timeout(self, delay): self.elapsed_ms += delay

    class IncompleteEditor:
        def scan_document_text(self, **_): return "部分"
        def guard_changed(self): return False

    page = FakePage()
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: page.elapsed_ms / 1000))
    monkeypatch.setattr(engine, "RECOVERY_TIMEOUT_SECONDS", 3)
    item = {"index":0,"marker":"M0","status":"UNKNOWN","sha256":"unchanged"}
    record = {"mode":"import", "images":[item]}
    messages = []
    runner = TaskRunner(page, SimpleNamespace(write=lambda _: pytest.fail("must not save a recovery")),
                        progress=lambda message, _: messages.append(message))
    runner._assert_target = lambda _: None
    assert not runner._recover_unknown(IncompleteEditor(), record, SimpleNamespace(plain_text="完整M0正文"), item)
    assert item["status"] == "UNKNOWN" and page.elapsed_ms == 3000
    assert "未能确认正文完整一致" in messages[-1] and "预期" in messages[-1]


def test_recovery_stops_when_user_interacts_during_wait(monkeypatch):
    from types import SimpleNamespace
    import app.engine as engine

    class FakePage:
        elapsed_ms = 0
        def wait_for_timeout(self, delay): self.elapsed_ms += delay

    class InterruptedEditor:
        def scan_document_text(self, **_): return "部分"
        def guard_changed(self): return page.elapsed_ms > 0

    page = FakePage()
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: page.elapsed_ms / 1000))
    item = {"index":0,"marker":"M0","status":"UNKNOWN","sha256":"unchanged"}
    record = {"mode":"import", "images":[item]}
    runner = TaskRunner(page, SimpleNamespace(write=lambda _: pytest.fail("must not save a recovery")))
    runner._assert_target = lambda _: None
    with pytest.raises(EditorError, match="检测到文档操作"):
        runner._recover_unknown(InterruptedEditor(), record, SimpleNamespace(plain_text="完整M0正文"), item)
    assert item["status"] == "UNKNOWN"


def test_code_language_repair_matches_content_and_is_idempotent(tmp_path, page):
    from app.code_languages import CodeLanguageRepair

    source = tmp_path / "code.md"
    source.write_text("```mysql\nSELECT id FROM sample;\n```\n\n```java\nConnection getConnection()\n```\n", encoding="utf-8")
    page.set_content("""<div id="docx"><div id="editor" data-fmh-editor contenteditable="true">
      <div data-block-type="code" data-record-id="sql-code"><div class="code-block-header" contenteditable="false">
        <button class="code-block-header-btn"><span>Plain Text</span></button></div>
        <div class="code-block-zone-container" contenteditable="true">SELECT id FROM sample;</div></div>
      <div data-block-type="code" data-record-id="java-code"><div class="code-block-header" contenteditable="false">
        <button class="code-block-header-btn"><span>Plain Text</span></button></div>
        <div class="code-block-zone-container" contenteditable="true">Connection getConnection()</div></div>
      </div></div><script>
      window.languageClicks=0;
      for(const button of document.querySelectorAll('.code-block-header-btn')) button.onclick=()=>{
        const old=document.querySelector('#language-menu');if(old){old.remove();return;}
        const menu=document.createElement('ul');menu.id='language-menu';
        for(const language of ['SQL','Java']){const item=document.createElement('li');item.setAttribute('role','menuitem');
          item.textContent=language;item.onclick=()=>{button.querySelector('span').textContent=language;window.languageClicks++;menu.remove();};menu.append(item);}
        document.body.append(menu);
      };
      </script>""")
    messages = []
    repair = CodeLanguageRepair(page, source, allow_local_test=True, progress=messages.append)
    assert repair.run() == {"changed":2, "already":0, "skipped":0}
    assert page.locator('.code-block-header-btn span').all_inner_texts() == ["SQL", "Java"]
    assert page.locator('.code-block-zone-container').all_inner_texts() == ["SELECT id FROM sample;", "Connection getConnection()"]
    assert repair.run() == {"changed":0, "already":2, "skipped":0}
    assert page.evaluate("window.languageClicks") == 2


def test_code_language_repair_waits_for_temporary_rerender_to_settle(tmp_path, page):
    from app.code_languages import CodeLanguageRepair

    source = tmp_path / "code.md"
    source.write_text("```java\nConnection getConnection()\n```\n", encoding="utf-8")
    page.set_content("""<div id="docx"><div id="editor" data-fmh-editor contenteditable="true">
      <div data-block-type="code" data-record-id="one"><div class="code-block-header" contenteditable="false">
      <button class="code-block-header-btn"><span>Plain Text</span></button></div>
      <div class="code-block-zone-container" contenteditable="true">Connection getConnection()</div></div>
      </div></div><script>
      const button=document.querySelector('button'), zone=document.querySelector('.code-block-zone-container');
      button.onclick=()=>{const item=document.createElement('div');item.setAttribute('role','menuitem');item.innerText='Java';
        item.onclick=()=>{button.querySelector('span').innerText='Java';zone.innerText='Connection getConnection()临时渲染';
          setTimeout(()=>zone.innerText='Connection getConnection()',700);item.remove();};document.body.append(item);};
      </script>""")
    result = CodeLanguageRepair(page, source, allow_local_test=True).run()
    assert result == {"changed":1, "already":0, "skipped":0}
    assert page.locator('.code-block-zone-container').inner_text() == "Connection getConnection()"


def test_code_language_mapping_rejects_ambiguous_fragments():
    from app.code_languages import CodeSpec, match_code_blocks

    specs = [CodeSpec(0, 1, "java", "sameuniquecontent"), CodeSpec(1, 4, "sql", "sameuniquecontent")]
    with pytest.raises(EditorError, match="无法唯一匹配"):
        match_code_blocks(specs, {"first":{"sameuniquecontent"}, "second":{"sameuniquecontent"}})


def test_code_language_waits_for_complete_document_not_stable_partial_text(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import app.code_languages as code_languages

    source = tmp_path / "slow.md"
    source.write_text("```java\npublic class Ready {}\n```\n", encoding="utf-8")
    class Page:
        url = "http://127.0.0.1/docx/test"
        elapsed_ms = 0
        def wait_for_timeout(self, delay): self.elapsed_ms += delay
    class SlowEditor:
        attempts = 0
        def scan_document_text(self, **_):
            self.attempts += 1
            return "前文publicclassReady{}" if self.attempts >= 3 else "前文"
        def guard_changed(self): return False
    page, editor = Page(), SlowEditor()
    monkeypatch.setattr(code_languages, "time", SimpleNamespace(monotonic=lambda: page.elapsed_ms / 1000))
    repair = code_languages.CodeLanguageRepair(page, source, allow_local_test=True)
    assert repair._stable_text(editor) == "前文publicclassReady{}"
    assert editor.attempts == 4


def test_existing_image_journal_is_read_without_creating_a_new_task(tmp_path, page):
    from app.journal import existing_journal

    image(tmp_path / "a.png", "red")
    journal = task(tmp_path, page, "正文\n\n![a](a.png)")
    record = journal.read()
    record["images"][0]["status"] = "VERIFIED"
    journal.write(record)
    directory = tmp_path / "tasks"
    found = existing_journal(directory, record["source_path"], "import", page.url, allow_local_test=True)
    assert found["images"][0]["status"] == "VERIFIED"
    assert existing_journal(directory, record["source_path"], "repair", page.url, allow_local_test=True) is None
    assert len(list(directory.glob("*.json"))) == 1
