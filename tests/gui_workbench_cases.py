"""Workbench cases run one per process, with no browser or task journal."""
import tkinter as tk

import pytest

from app import gui


class FakeWorker:
    def __init__(self, commands, events, answers, cancel):
        self.commands = commands

    def start(self):
        pass

    def is_alive(self):
        return False


def create_window():
    try:
        return gui.Application()
    except tk.TclError as exc:
        message = str(exc).lower()
        if "no display name" in message or "couldn't connect to display" in message:
            pytest.skip(f"Tk display is unavailable: {exc}")
        raise


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(gui, "BrowserWorker", FakeWorker)
    window = create_window()
    window.update()
    yield window
    if window.winfo_exists():
        window.destroy()


def image(index, status, *, source=None, error=""):
    return {"index": index, "line": index + 1, "source": source or f"image-{index}.png",
            "remote": True, "local_path": "", "status": status, "error": error}


def test_rows_keep_selection_show_full_details_and_separate_outcomes(app):
    long_source = "https://example.com/" + "long-path/" * 30 + "image.png"
    images = [image(0, "DISPLAYED"), image(1, "FAILED", source=long_source, error="图片加载失败"),
              image(2, "UNKNOWN", error="需要人工检查"), image(3, "PENDING"), image(4, "INSERTING")]
    app._rows(images)
    app.tree.selection_set("1")
    app._show_selected_image()
    assert long_source in app.detail_text.get("1.0", "end")
    assert "图片加载失败" in app.detail_text.get("1.0", "end")
    assert {key: value.get() for key, value in app.stat_values.items()} == {
        "total": "5", "displayed": "1", "pending": "1", "failed": "1", "unknown": "1"}
    assert app.progress["value"] == 3
    assert "处理中 1" in app.progress_caption.get()
    app._rows(images)
    assert app.tree.selection() == ("1",)
    assert long_source in app.detail_text.get("1.0", "end")
    app._rows([])
    assert "选择列表中的图片" in app.detail_text.get("1.0", "end")


def test_preview_reports_missing_local_file_without_starting_a_task(app, tmp_path):
    markdown = tmp_path / "示例.md"
    markdown.write_text("正文\n\n![图片](missing.png)\n", encoding="utf-8")
    app.path.set(str(markdown))
    app._preview()
    assert "本地缺失 1 张" in app.summary.get()
    assert app.stat_values["pending"].get() == "1"
    assert "本地文件不存在或路径无效" in app.detail_text.get("1.0", "end")
    assert app.commands.empty()


def test_scrollbars_hide_when_not_needed_and_support_drag_and_wheel(app):
    app.geometry("720x560")
    app.update()
    style = gui.ttk.Style(app)
    assert app.winfo_rgb(style.lookup(app.page_scrollbar.cget("style"), "troughcolor")) == app.winfo_rgb(app.canvas.cget("background"))
    assert app.winfo_rgb(style.lookup(app.tree_scrollbar.cget("style"), "troughcolor")) == app.winfo_rgb(style.lookup("Treeview", "background"))
    assert app.winfo_rgb(style.lookup(app.detail_scrollbar.cget("style"), "troughcolor")) == app.winfo_rgb(app.detail_text.cget("background"))
    assert not app.tree_scrollbar.winfo_manager()
    app._rows([image(i, "PENDING") for i in range(30)])
    app.canvas.yview_moveto(1)
    app.update()
    bar = app.tree_scrollbar
    assert bar.winfo_manager() == "pack"
    assert app.page_scrollbar.winfo_manager() == "pack"
    first, last = bar.get()
    x = bar.winfo_width() // 2
    y = max(1, round(bar.winfo_height() * (first + last) / 2))
    bar.event_generate("<ButtonPress-1>", x=x, y=y)
    bar.event_generate("<B1-Motion>", x=x, y=bar.winfo_height() - 2)
    bar.event_generate("<ButtonRelease-1>", x=x, y=bar.winfo_height() - 2)
    app.update()
    assert app.tree.yview()[0] > 0.5

    app.tree.yview_moveto(0)
    page_before = app.canvas.yview()
    bar.event_generate("<MouseWheel>", x=x, y=y, delta=-120)
    app.update()
    assert app.tree.yview()[0] > 0
    assert app.canvas.yview() == page_before

    app._rows([image(0, "FAILED", source="long/" * 300, error="错误详情")])
    app.update()
    assert not bar.winfo_manager()
    assert app.detail_scrollbar.winfo_manager() == "pack"
    app._rows([])
    app.update()
    assert not app.detail_scrollbar.winfo_manager()
    for index in range(12):
        app._append(f"测试日志 {index}")
    app.update()
    assert app.log_scrollbar.winfo_manager() == "pack"


def test_combobox_arrow_opens_menu_and_allows_selection(app):
    combo = app.paste_combo
    combo.event_generate("<ButtonPress-1>", x=combo.winfo_width() - 8, y=combo.winfo_height() // 2)
    combo.event_generate("<ButtonRelease-1>", x=combo.winfo_width() - 8, y=combo.winfo_height() // 2)
    app.update()
    popdown = app.tk.call("ttk::combobox::PopdownWindow", str(combo))
    assert app.tk.getboolean(app.tk.call("winfo", "ismapped", popdown))
    app.tk.call(f"{popdown}.f.l", "selection", "clear", 0, "end")
    app.tk.call(f"{popdown}.f.l", "selection", "set", 1)
    app.tk.call(f"{popdown}.f.l", "activate", 1)
    app.tk.call("ttk::combobox::LBSelected", f"{popdown}.f.l")
    app.update()
    assert app.paste.get() == "兼容模式：使用系统剪贴板"


def test_start_stop_and_worker_events_keep_original_contract(app, monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kwargs: errors.append(args))
    app.path.set("example.md")
    app.opened = True
    app.mode.set("repair")
    app.paste.set("兼容模式：使用系统剪贴板")
    app._start("run")
    assert app.commands.get_nowait() == ("run", {"path": "example.md", "mode": "repair", "paste": "native"})
    assert app.busy and str(app.start_button["state"]) == "disabled"
    assert str(app.stop_button["state"]) == "normal"
    app._stop()
    assert app.cancel.is_set()
    record = {"images": [image(0, "DISPLAYED"), image(1, "UNKNOWN", error="结果不明确")]}
    app.events.put(("progress", ("需要检查", record)))
    app.events.put(("error", "结果不明确"))
    app.events.put(("idle", None))
    app._drain()
    assert app.status.get() == "已停止，请查看原因"
    assert app.stat_values["unknown"].get() == "1"
    assert "结果不明确" in app.latest_message.get()
    assert "结果不明确" in app.log.get("1.0", "end")
    assert errors and not app.busy


def test_manual_location_dialog_allows_browser_switch_and_skip(app):
    app._manual(image(0, "PENDING"))
    dialog = app.manual_dialog
    assert dialog is not None and dialog.grab_current() is None
    buttons = [widget for frame in dialog.winfo_children() for child in frame.winfo_children()
               for widget in child.winfo_children() if isinstance(widget, gui.ttk.Button)]
    next(button for button in buttons if button.cget("text") == "跳过此图片").invoke()
    assert app.answers.get_nowait() == "skip"
    assert app.manual_dialog is None


@pytest.mark.parametrize("scaling", [1.33, 1.66, 2.0])
@pytest.mark.parametrize("width,height", [(1180, 820), (720, 560)])
def test_workbench_reflows_and_controls_fit_at_multiple_scales(monkeypatch, scaling, width, height):
    monkeypatch.setattr(gui, "BrowserWorker", FakeWorker)
    original_build = gui.Application._build

    def build_at_scale(window):
        window.tk.call("tk", "scaling", scaling)
        original_build(window)

    monkeypatch.setattr(gui.Application, "_build", build_at_scale)
    window = create_window()
    try:
        window.geometry(f"{width}x{height}")
        window.update()
        assert window._wide_layout == (window.canvas.winfo_width() >= max(860, round(860 * float(window.tk.call("tk", "scaling")) / 1.33)))
        for button in (window.start_button, window.stop_button, window.retry_button, window.verify_button, window.code_button):
            assert button.winfo_ismapped()
            assert button.winfo_rootx() + button.winfo_width() <= window.winfo_rootx() + window.winfo_width()
        assert window.canvas.bbox("all")[3] >= window.canvas.winfo_height()
        window.canvas.yview_moveto(1)
        window.update()
        assert window.log.winfo_rooty() < window.canvas.winfo_rooty() + window.canvas.winfo_height()
    finally:
        window.destroy()
