"""Ordered import/repair runner with durable, conservative paste recovery."""
from __future__ import annotations

from dataclasses import asdict
import threading
import time

from playwright.sync_api import Error as PlaywrightError

from .clipboard import ClipboardError, WindowsClipboard
from .editor import EditorError, RichEditor, UncertainResult, compact_text, selection_matches_snapshot
from .images import ImageError, ImageProcessor
from .journal import JournalError, document_identity
from .planner import build_plan, read_markdown


class Cancelled(EditorError):
    pass


RECOVERY_TIMEOUT_SECONDS = 30
RECOVERY_RETRY_DELAY_MS = 1000
EDITOR_LOAD_TIMEOUT_SECONDS = 15
VERIFY_POSITION_ERROR = "刷新后未能在原位置唯一确认图片，请人工检查。"


class TaskRunner:
    def __init__(self, page, journal, *, progress=None, manual=None, cancel=None,
                 clipboard_factory=WindowsClipboard, paste_mode="synthetic", allow_local_test=False):
        self.page = page
        self.journal = journal
        self.progress = progress or (lambda *_: None)
        self.manual = manual or (lambda *_: False)
        self.cancel = cancel or threading.Event()
        self.clipboard_factory = clipboard_factory
        self.paste_mode = paste_mode
        self.allow_local_test = allow_local_test
        self.processor = ImageProcessor()

    def _save(self, record, message=""):
        self.journal.write(record)
        self.progress(message, record)

    def _cancelled(self):
        if self.cancel.is_set():
            raise Cancelled("已安全停止；已确认的图片会保留。")

    def _assert_target(self, record):
        current = document_identity(self.page.url, allow_local_test=self.allow_local_test)
        if current != record["document"]:
            raise EditorError("浏览器中的目标文档已变化，已停止。")
        _, digest = read_markdown(record["source_path"])
        if digest != record["source_sha256"]:
            raise EditorError("Markdown 文件已变化，已停止；请恢复原文件后继续。")

    def _wait_for_editor(self, record):
        """Give the webpage time to create its editable document area."""
        deadline = time.monotonic() + EDITOR_LOAD_TIMEOUT_SECONDS
        while True:
            self._cancelled()
            self._assert_target(record)
            try:
                return RichEditor(self.page, allow_data_images=self.allow_local_test)
            except EditorError:
                if time.monotonic() >= deadline:
                    raise
                self.page.wait_for_timeout(500)

    def _paste_html(self, editor, plan):
        if self.paste_mode == "synthetic":
            result = editor.paste_html_synthetic(plan.rich_html, plan.plain_text)
            if not result.get("handled"):
                raise UncertainResult("网页没有确认模拟正文粘贴；请检查文档，如未写入可在新空白文档使用兼容模式重新开始。")
        else:
            editor.paste_native(self.clipboard_factory(), rich_html=plan.rich_html, plain_text=plan.plain_text)

    def _paste_image(self, editor, image):
        if self.paste_mode == "synthetic":
            result = editor.paste_image_synthetic(image)
            if not result.get("handled"):
                raise UncertainResult("网页没有确认模拟图片粘贴，请先检查文档。")
        else:
            editor.paste_native(self.clipboard_factory(), image=image)

    def _evidence_match(self, editor, image, record):
        evidence = image.get("evidence") or {}
        if not evidence:
            return None
        # Other image placeholders disappear as the task progresses. They do
        # not describe a position in the finished document and must not make a
        # previously inserted image look misplaced during retry or verification.
        def stable_prefix(value):
            for other in record["images"]:
                value = (value or "").replace(other["marker"], "")
            return compact_text(value)

        snap = editor.snapshot()
        record_id = evidence.get("record_id")
        if record_id and not any(i.get("record_id") == record_id for i in snap["images"]):
            found = editor.reveal_image_record(record_id, cancelled=lambda: self.cancel.is_set() or
                                               (editor.guard_active and editor.guard_changed()))
            if not found:
                return None
            self._assert_target(record)
            snap = editor.snapshot()
        reference_prefix = stable_prefix(evidence.get("prefix"))
        prefix_tail = reference_prefix[-32:]
        visible_ids = [item.get("record_id") for item in snap["images"] if item.get("record_id")]
        known = [(j, other.get("evidence", {}).get("record_id")) for j, other in enumerate(record["images"])]

        def position_matches(item):
            actual = stable_prefix(item.get("prefix"))
            if actual.endswith(prefix_tail):
                return True
            # A user edit or virtualization may remove an earlier portion of
            # the recorded prefix. Only use the shorter context if it is unique
            # in the source and a recorded neighboring image is still adjacent.
            if not record_id or len(actual) < 6 or len(actual) >= len(prefix_tail) or not prefix_tail.endswith(actual):
                return False
            if record_id not in visible_ids:
                return False
            position = visible_ids.index(record_id)
            neighbor = any(other_id and other_id in visible_ids and
                           visible_ids.index(other_id) == position + (j - image["index"])
                           for j, other_id in known if abs(j - image["index"]) == 1)
            if not neighbor:
                return False
            source, _ = read_markdown(record["source_path"])
            return compact_text(source).count(actual) == 1

        matches = [item for item in snap["images"] if item.get("loaded")
                   and (item.get("record_id") == evidence["record_id"] if evidence.get("record_id") else item.get("src") == evidence.get("src"))
                   and position_matches(item)]
        return matches[0] if len(matches) == 1 else None

    def _import_body(self, editor, record, plan):
        state = record["body_state"]
        if state == "DONE":
            return
        if state == "PASTING":
            try:
                editor.wait_import(plan, timeout_ms=2000,
                                   cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
            except UncertainResult as exc:
                raise EditorError("上次正文粘贴结果不明确；请先检查飞书文档，助手不会重复导入。") from exc
            record["body_state"] = "DONE"
            self._save(record, "已核对上次导入的正文和图片标记")
            return
        self._cancelled()
        self._assert_target(record)
        editor.assert_blank()
        editor.select_blank_position()
        if editor.guard_changed():
            raise EditorError("检测到文档操作，已停止；请重新检查空白文档。")
        record["body_state"] = "PASTING"
        self._save(record, "正在粘贴 Markdown 正文")
        try:
            self._paste_html(editor, plan)
            editor.wait_import(plan, cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
        except ClipboardError as exc:
            # Clipboard preparation can fail before paste; conservatively retain
            # PASTING because the platform may have processed an earlier input.
            raise EditorError(str(exc)) from exc
        if editor.guard_changed():
            raise UncertainResult("正文粘贴期间检测到其他操作，请先检查文档。")
        record["body_state"] = "DONE"
        self._save(record, "正文已粘贴，开始处理图片")

    def _select_image(self, editor, record, image):
        if record["mode"] == "import":
            return editor.select_marker(image["marker"],
                                        cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
        selection = editor.select_unique_syntax(image.get("original_syntax", ""))
        if selection:
            return selection
        self._save(record, f"第 {image['index'] + 1} 张图片需要手动定位")
        try:
            self.page.bring_to_front()
        except PlaywrightError:
            pass
        decision = self.manual(image)
        self._cancelled()
        if decision == "stop":
            raise Cancelled("已取消定位并安全停止；下次可继续当前图片。")
        if not decision or decision == "skip":
            raise EditorError("已跳过此图片，可稍后重试。")
        self._assert_target(record)
        selection = editor.capture_manual_selection()
        editor.reset_guard()  # The user selection above is intentional.
        return selection

    def _run_image(self, editor, record, image, plan):
        self._cancelled()
        self._assert_target(record)
        if image["status"] in ("DISPLAYED", "RELOADED", "VERIFIED"):
            if not self._evidence_match(editor, image, record):
                image["status"] = "UNKNOWN"
                image["error"] = "此前显示的图片无法在当前页面唯一确认，请人工检查。"
                self._save(record, image["error"])
                raise UncertainResult(image["error"])
            return
        if image["status"] in ("INSERTING", "UNKNOWN"):
            image["status"] = "UNKNOWN"
            image["error"] = "上次粘贴结果不明确，请在飞书中检查；助手不会重复粘贴。"
            self._save(record, image["error"])
            return
        spec = {"source": image["source"], "url": image.get("source_url", ""),
                "local_path": image["local_path"], "remote": image["remote"]}
        try:
            asset = self.processor.load(spec)
        except (ImageError, OSError) as exc:
            image["status"], image["error"] = "FAILED", str(exc)
            self._save(record, f"第 {image['index'] + 1} 张图片读取失败：{exc}")
            return
        image.update({"sha256": asset.sha256, "size": len(asset.data), "format": asset.format, "name": asset.name})
        if editor.guard_changed():
            raise EditorError("检测到文档操作，已停止以保护正文。")
        for attempt in range(3):
            try:
                selected = self._select_image(editor, record, image)
                if selected.get("selected_image_id") and self.paste_mode != "synthetic":
                    raise EditorError("替换飞书图片块需要使用自动模拟粘贴，请切换后重试。")
                if record["mode"] == "import":
                    previous = next((other for other in reversed(record["images"][:image["index"]])
                                     if other["status"] in ("DISPLAYED", "RELOADED", "VERIFIED")
                                     and other.get("evidence", {}).get("record_id")), None)
                    if previous:
                        selected["previous_record_id"] = previous["evidence"]["record_id"]
            except Cancelled:
                raise
            except EditorError as exc:
                image["status"], image["error"] = "FAILED", str(exc)
                self._save(record, f"第 {image['index'] + 1} 张图片未处理：{exc}")
                return
            before = editor.snapshot()
            if editor.guard_changed():
                raise EditorError("图片定位后文档发生操作，已停止。")
            if selection_matches_snapshot(before, selected):
                break
            if record["mode"] != "import" or attempt == 2:
                raise EditorError("页面在定位后发生变化，未粘贴该图片；请稍后继续任务。")
            self.page.wait_for_timeout(350)
        image["status"], image["error"] = "INSERTING", ""
        self._save(record, f"正在粘贴第 {image['index'] + 1} 张图片")
        try:
            self._paste_image(editor, asset)
            _, evidence = editor.wait_image(before, selected)
            if editor.guard_changed():
                raise UncertainResult("粘贴期间检测到其他操作，需人工检查。")
        except (EditorError, ClipboardError, PlaywrightError) as exc:
            image["status"], image["error"] = "UNKNOWN", str(exc)
            image["diagnostic"] = getattr(exc, "diagnostic", {})
            self._save(record, f"第 {image['index'] + 1} 张图片待确认：{exc}")
            if hasattr(exc, "diagnostic") and not editor.guard_changed():
                try:
                    if self._recover_unknown(editor, record, plan, image):
                        return
                except (EditorError, ImageError, OSError, PlaywrightError):
                    # Leave UNKNOWN intact if a read-only reconciliation fails.
                    pass
            raise UncertainResult("粘贴结果不明确，已停止以免重复或错位。") from exc
        image["status"], image["error"] = "DISPLAYED", ""
        image["evidence"] = {key: evidence[key] for key in ("record_id", "prefix", "width", "height")}
        image["evidence"]["navigation_id"] = editor.frame.evaluate("String(performance.timeOrigin)")
        if not evidence["record_id"]:
            image["evidence"]["src"] = evidence["src"]
        self._save(record, f"第 {image['index'] + 1} 张图片已在网页显示")

    def _wait_for_import_text(self, editor, record, expected):
        """Wait for an exact text match without assuming that partial DOM is complete."""
        text, attempts, scan_error = "", 0, False
        deadline = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
        while True:
            self._cancelled()
            if editor.guard_changed():
                raise EditorError("检测到文档操作，已停止恢复检查。")
            self._assert_target(record)
            attempts += 1
            try:
                text = editor.scan_document_text(cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
                scan_error = False
            except UncertainResult:
                # A virtualized view may not yet expose overlapping blocks.
                # Keep the result uncertain and try again after it settles.
                text, scan_error = "", True
            if not scan_error and text == expected:
                return True
            # Allow a second complete scan even when the first scan itself took
            # longer than the timeout. Cancellation is checked inside scans.
            if attempts >= 2 and time.monotonic() >= deadline:
                break
            if attempts == 1 or attempts % 5 == 0:
                self.progress(f"正在等待文档加载并重新核对（第 {attempts} 次检查）", record)
            self.page.wait_for_timeout(RECOVERY_RETRY_DELAY_MS)
        detail = "页面片段未能完整拼接" if scan_error else f"预期 {len(expected)} 字，读取 {len(text)} 字"
        self.progress(f"未能确认正文完整一致（检查 {attempts} 次；{detail}），请检查网页加载和正文后重试。", record)
        return False

    def _recover_unknown(self, editor, record, plan, image):
        """Reconcile a paste only when the whole text and one image both match."""
        if record["mode"] != "import" or not image.get("sha256"):
            return False
        self._assert_target(record)
        self.progress(f"正在检查第 {image['index'] + 1} 张图片的上次粘贴结果", record)
        expected = compact_text(plan.plain_text)
        completed = {"DISPLAYED", "RELOADED", "VERIFIED"}
        for other in record["images"]:
            if other is image or other["status"] in completed:
                expected = expected.replace(other["marker"], "")
        if image["marker"] in expected or not self._wait_for_import_text(editor, record, expected):
            return False
        self._assert_target(record)
        next_image = next((other for other in record["images"][image["index"] + 1:]
                           if other["status"] in ("PENDING", "FAILED")), None)
        if next_image:
            editor.select_marker(next_image["marker"],
                                 cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
        elif image["index"]:
            previous = record["images"][image["index"] - 1]
            previous_id = previous.get("evidence", {}).get("record_id")
            if previous_id:
                editor.reveal_image_record(previous_id, cancelled=lambda: self.cancel.is_set() or editor.guard_changed())
        spec = {"source": image["source"], "url": image.get("source_url", ""),
                "local_path": image["local_path"], "remote": image["remote"]}
        asset = self.processor.load(spec)
        if asset.sha256 != image["sha256"]:
            self.progress("本地图片内容发生变化，不能自动恢复。", record)
            return False
        already_used = {i.get("evidence", {}).get("record_id") for i in record["images"] if i is not image}
        source = compact_text(plan.plain_text)
        expected_prefix, expected_suffix = source.split(image["marker"], 1)
        for other in record["images"]:
            if other["status"] in completed:
                expected_prefix = expected_prefix.replace(other["marker"], "")
                expected_suffix = expected_suffix.replace(other["marker"], "")
        previous = next((other for other in reversed(record["images"][:image["index"]])
                         if other["status"] in completed and other.get("evidence", {}).get("record_id")), None)
        previous_id = previous["evidence"]["record_id"] if previous else None
        prefix_tail, suffix_head = expected_prefix[-32:], expected_suffix[:32]
        candidates = {}

        def collect(snapshot, similarities, *, allow_adjacent, require_exact_adjacency=False):
            actual = compact_text(snapshot["text"])
            visible_ids = [p.get("record_id") for p in snapshot["images"] if p.get("record_id")]
            image_blocks = snapshot.get("image_blocks", [])
            for match in similarities:
                if match["mae"] > 3.5 or not match["record_id"] or match["record_id"] in already_used:
                    continue
                for picture in snapshot["images"]:
                    prefix = compact_text(picture.get("prefix"))
                    adjacent = (allow_adjacent and previous_id in visible_ids and picture.get("record_id") in visible_ids
                                and visible_ids.index(previous_id) + 1 == visible_ids.index(picture["record_id"]))
                    if adjacent and require_exact_adjacency:
                        # Across virtualized windows, adjacency is only safe when
                        # both DOM blocks are direct siblings and content is exact.
                        candidate_id = picture.get("record_id")
                        adjacent = ((match.get("exact_bytes") is True or match.get("exact_pixels") is True)
                                    and picture.get("previous_image_record_id") == previous_id
                                    and visible_ids.count(previous_id) == visible_ids.count(candidate_id) == 1
                                    and image_blocks.count(previous_id) == image_blocks.count(candidate_id) == 1
                                    and image_blocks.index(previous_id) + 1 == image_blocks.index(candidate_id))
                    if (picture.get("record_id") == match["record_id"] and picture.get("loaded")
                            and actual.startswith(prefix) and (prefix.endswith(prefix_tail) or adjacent)
                            and actual[len(prefix):].startswith(suffix_head)):
                        candidates[match["record_id"]] = (picture, match["mae"])

        collect(editor.snapshot(), editor.image_similarity(asset.data), allow_adjacent=True)
        # The last image may be several screens after the preceding image.
        # Fall back to a read-only scan only when both text anchors jointly
        # identify one position in the already verified whole document.
        if not candidates and prefix_tail and suffix_head and expected.count(prefix_tail + suffix_head) == 1:
            self.progress("正在跨长文档核对图片内容和前后位置", record)
            for window in editor.image_windows(cancelled=lambda: self.cancel.is_set() or editor.guard_changed()):
                collect(window, editor.image_similarity(asset.data), allow_adjacent=True, require_exact_adjacency=True)
        if len(candidates) != 1 or editor.guard_changed():
            self.progress(f"未能唯一核对图片内容和位置（候选 {len(candidates)}），需要人工检查。", record)
            return False
        picture, similarity = next(iter(candidates.values()))
        image["status"], image["error"] = "DISPLAYED", ""
        image["evidence"] = {key: picture[key] for key in ("record_id", "prefix", "width", "height")}
        image["evidence"]["navigation_id"] = editor.frame.evaluate("String(performance.timeOrigin)")
        image["recovery"] = {"method":"text-position-thumbnail", "thumbnail_mae":round(similarity, 3)}
        self._save(record, f"第 {image['index'] + 1} 张图片经正文、位置和缩略图核对后已恢复记录")
        return True

    def run(self, *, retry_failed_only=False):
        with self.journal.locked():
            record = self.journal.read()
            editor = None
            try:
                self._assert_target(record)
                plan = build_plan(record["source_path"], nonce=record["nonce"])
                editor = self._wait_for_editor(record)
                editor.start_guard()
                resuming_body = record["mode"] == "import" and record["body_state"] == "DONE"
                if record["mode"] == "import":
                    if retry_failed_only and record["body_state"] != "DONE":
                        raise EditorError("正文尚未完成，请先继续任务。")
                    self._import_body(editor, record, plan)
                uncertain = [i for i in record["images"] if i["status"] in ("UNKNOWN", "INSERTING")]
                if uncertain and not (len(uncertain) == 1 and self._recover_unknown(editor, record, plan, uncertain[0])):
                    raise UncertainResult("存在结果不明确的图片，请先在飞书中检查，助手不会重复粘贴。")
                actionable = any(i["status"] == ("FAILED" if retry_failed_only else "PENDING")
                                 for i in record["images"])
                if resuming_body and not uncertain and actionable:
                    expected = compact_text(plan.plain_text)
                    for item in record["images"]:
                        if item["status"] in ("DISPLAYED", "RELOADED", "VERIFIED"):
                            expected = expected.replace(item["marker"], "")
                    self.progress("继续前正在核对正文和剩余图片标记", record)
                    if not self._wait_for_import_text(editor, record, expected):
                        raise UncertainResult("无法确认正文和剩余图片标记，已停止，未继续粘贴。")
                for image in record["images"]:
                    if retry_failed_only and image["status"] in ("DISPLAYED", "RELOADED", "VERIFIED"):
                        self._run_image(editor, record, image, plan)
                        continue
                    if retry_failed_only and image["status"] != "FAILED":
                        continue
                    if not retry_failed_only and image["status"] == "FAILED":
                        continue
                    self._run_image(editor, record, image, plan)
                displayed = sum(i["status"] in ("DISPLAYED", "RELOADED", "VERIFIED") for i in record["images"])
                failed = sum(i["status"] == "FAILED" for i in record["images"])
                unknown = sum(i["status"] in ("UNKNOWN", "INSERTING") for i in record["images"])
                pending = sum(i["status"] == "PENDING" for i in record["images"])
                record["last_error"] = ""
                title = "失败图片重试结束" if retry_failed_only else "本次处理结束"
                next_step = ("；仍有待处理图片，请点击“开始 / 继续”" if pending else
                             "；请刷新文档检查保存结果")
                self._save(record, f"{title}：网页显示 {displayed}，失败 {failed}，待确认 {unknown}，待处理 {pending}{next_step}。")
                return record
            except (EditorError, ClipboardError, ImageError, JournalError, OSError, PlaywrightError) as exc:
                record["last_error"] = str(exc)
                self._save(record, f"任务已停止：{exc}")
                raise
            finally:
                if editor:
                    editor.stop_guard()

    def verify(self, *, timeout_ms=15000):
        """Read current page after the user refreshes; never paste or delete."""
        with self.journal.locked():
            record = self.journal.read()
            self._assert_target(record)
            self.progress("正在等待刷新后的网页和图片加载", record)
            targets = [i for i in record["images"] if i["status"] in ("DISPLAYED", "RELOADED", "VERIFIED") or
                       (i["status"] == "UNKNOWN" and i.get("error") == VERIFY_POSITION_ERROR and
                        i.get("evidence", {}).get("record_id"))]
            deadline = time.monotonic() + timeout_ms / 1000
            matches = {i["index"]: None for i in targets}
            editor = None
            navigation_id = ""
            rounds = 0
            while True:
                self._cancelled()
                self._assert_target(record)
                try:
                    editor = RichEditor(self.page, allow_data_images=self.allow_local_test)
                    navigation_id = editor.frame.evaluate("String(performance.timeOrigin)")
                    same_navigation = targets and all(i.get("evidence", {}).get("navigation_id") == navigation_id for i in targets)
                    for item in targets:
                        self._cancelled()
                        prior = matches[item["index"]]
                        if prior and (prior["src"].startswith("https://") or time.monotonic() >= deadline):
                            continue
                        current = self._evidence_match(editor, item, record)
                        if current:
                            matches[item["index"]] = current
                    if same_navigation:
                        break  # The same page has not been refreshed yet.
                    if all(matches[i["index"]] and matches[i["index"]]["src"].startswith("https://") for i in targets):
                        break
                except (EditorError, PlaywrightError):
                    # The document may still be rebuilding its editor after a reload.
                    pass
                rounds += 1
                # A full scan of a long document can itself consume the time
                # budget. Give unresolved images at least one more pass.
                if rounds >= 2 and time.monotonic() >= deadline:
                    break
                self.page.wait_for_timeout(250)
            if editor is None:
                raise EditorError("刷新后未找到已加载的文档正文，请稍后重新复核。")
            for image in targets:
                match = matches.get(image["index"])
                if not match:
                    image["status"] = "UNKNOWN"
                    image["error"] = VERIFY_POSITION_ERROR
                elif not image.get("evidence", {}).get("navigation_id"):
                    image["status"] = "DISPLAYED"
                    image["error"] = "缺少粘贴时的页面记录，请刷新后人工检查图片。"
                elif image["evidence"]["navigation_id"] == navigation_id:
                    image["status"] = "DISPLAYED"
                    image["error"] = "请先等待保存并刷新文档，再复核。"
                elif match["src"].startswith("https://"):
                    image["status"] = "VERIFIED"
                    image["error"] = ""
                elif match["src"].startswith("blob:"):
                    image["status"] = "RELOADED"
                    image["error"] = "刷新后图片已显示，但无法从 blob 地址确认云端来源。"
                else:
                    image["status"] = "DISPLAYED"
                    image["error"] = "资源来源无法确认；请等待保存后刷新文档再检查。"
            verified = sum(i["status"] == "VERIFIED" for i in record["images"])
            reloaded = sum(i["status"] == "RELOADED" for i in record["images"])
            unknown = sum(i["status"] in ("UNKNOWN", "INSERTING") for i in record["images"])
            if not unknown:
                record["last_error"] = ""
            self._save(record, f"复核完成：网络资源 {verified}，刷新后显示 {reloaded}，待确认 {unknown}。")
            return record
