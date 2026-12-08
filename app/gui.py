"""Tk desktop interface. Playwright lives exclusively on its worker thread."""
from __future__ import annotations

import copy
from datetime import datetime
import logging
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageDraw, ImageTk

from .browser import BrowserSession, data_root
from .code_languages import CodeLanguageRepair
from .engine import TaskRunner
from .journal import existing_journal, open_journal
from .planner import build_plan


STATUS = {
    "PENDING": "待处理", "INSERTING": "正在粘贴", "DISPLAYED": "网页已显示",
    "RELOADED": "刷新后已显示", "VERIFIED": "刷新复核通过", "FAILED": "失败", "UNKNOWN": "待人工检查",
}

COLORS = {
    "page": "#F5F6F8", "card": "#FFFFFF", "ink": "#202833", "muted": "#566170",
    "line": "#DCE0E5", "blue": "#315EFB", "blue_dark": "#254BCB", "blue_pale": "#F0F2F5",
}


class AutoScrollbar(ttk.Scrollbar):
    """Show a scrollbar only while its content can actually scroll."""

    def set(self, first, last):
        if float(first) <= 0 and float(last) >= 1:
            self.pack_forget()
        elif not self.winfo_manager():
            self.pack(side="right", fill="y")
        super().set(first, last)


def _configure_control_styles(root, style):
    """Keep ttk interactions while drawing understated, rounded controls."""
    scale = float(root.tk.call("tk", "scaling")) / 1.33
    width = max(12, round(12 * scale))
    thumb_width = max(6, round(6 * scale))
    cap = max(4, round(5 * scale))
    height = cap * 2 + 2

    def thumb(color):
        picture = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(picture)
        left = (width - thumb_width) // 2
        draw.rounded_rectangle((left, 1, left + thumb_width - 1, height - 2), radius=thumb_width // 2, fill=color)
        return ImageTk.PhotoImage(picture, master=root)

    normal = thumb("#929DA9")
    hover = thumb("#75818E")
    pressed = thumb("#596674")
    style.element_create("Workbench.Vertical.Scrollbar.thumb", "image", normal,
                         ("pressed", pressed), ("active", hover), border=(0, cap, 0, cap), sticky="nswe")
    scrollbar_layout = [
        ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Workbench.Vertical.Scrollbar.thumb", {"sticky": "nswe"}),
        ]}),
    ]
    for name, background in (("Workbench.Vertical.TScrollbar", COLORS["page"]),
                             ("Card.Vertical.TScrollbar", COLORS["card"])):
        style.layout(name, scrollbar_layout)
        style.configure(name, troughcolor=background, background=background, bordercolor=background,
                        lightcolor=background, darkcolor=background, borderwidth=0, relief="flat")

    side = max(22, round(22 * scale))
    arrow = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(arrow)
    center = side // 2
    half = max(3, round(4 * scale))
    line_width = max(1, round(1.5 * scale))
    draw.line([(center - half, center - 2), (center, center + 2), (center + half, center - 2)],
              fill="#657186", width=line_width, joint="curve")
    arrow_image = ImageTk.PhotoImage(arrow, master=root)
    style.element_create("Workbench.Combobox.downarrow", "image", arrow_image, sticky="")
    style.layout("Workbench.TCombobox", [
        ("Combobox.field", {"sticky": "nswe", "children": [
            ("Workbench.Combobox.downarrow", {"side": "right", "sticky": ""}),
            ("Combobox.padding", {"expand": True, "sticky": "nswe", "children": [
                ("Combobox.textarea", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])
    style.configure("Workbench.TCombobox", padding=(8, 5), font=("Microsoft YaHei UI", 10),
                    foreground=COLORS["ink"], fieldbackground="white", background="white",
                    bordercolor="#D7DCE5", lightcolor="white", darkcolor="white", borderwidth=1)
    style.map("Workbench.TCombobox", fieldbackground=[("disabled", "#EDF0F5"), ("readonly", "white")],
              foreground=[("disabled", "#66758C")], bordercolor=[("focus", COLORS["blue"])])
    root._control_images = (normal, hover, pressed, arrow_image)


def image_counts(images):
    """Keep displayed, failed and uncertain images distinct in the workbench."""
    counts = {key: 0 for key in ("displayed", "pending", "inserting", "failed", "unknown")}
    for image in images:
        status = image.get("status", "PENDING")
        if status in ("DISPLAYED", "RELOADED", "VERIFIED"):
            counts["displayed"] += 1
        elif status == "FAILED":
            counts["failed"] += 1
        elif status == "UNKNOWN":
            counts["unknown"] += 1
        elif status == "INSERTING":
            counts["inserting"] += 1
        else:
            counts["pending"] += 1
    counts["total"] = len(images)
    return counts


class BrowserWorker(threading.Thread):
    def __init__(self, commands, events, answers, cancel):
        super().__init__(name="feishu-browser", daemon=True)
        self.commands, self.events, self.answers, self.cancel = commands, events, answers, cancel
        self.session = BrowserSession()

    def _progress(self, message, record):
        if message:
            logging.info("%s", message)
        self.events.put(("progress", (message, copy.deepcopy(record))))

    def _manual(self, image):
        self.events.put(("manual", copy.deepcopy(image)))
        while not self.cancel.is_set():
            try:
                return self.answers.get_nowait()
            except queue.Empty:
                if not self.session.poll():
                    self.events.put(("closed", None))
                    return False
        return False

    def run(self):
        try:
            while True:
                try:
                    action, options = self.commands.get(timeout=0.1)
                except queue.Empty:
                    if not self.session.poll():
                        self.events.put(("closed", None))
                    continue
                if action == "quit":
                    break
                try:
                    if action == "open":
                        page = self.session.open(options["browser"], initial_url=options.get("initial_url"))
                        self.events.put(("opened", None))
                        page.bring_to_front()
                    elif action == "code_languages":
                        page = self.session.target()
                        record = existing_journal(data_root() / "tasks", options["path"], options["mode"], page.url)
                        self.events.put(("code_target", {"url": page.url, "record": record}))
                        CodeLanguageRepair(page, options["path"], cancel=self.cancel,
                                           progress=lambda message: self.events.put(("code_log", message))).run()
                    else:
                        page = self.session.target()
                        journal, record, plan, _ = open_journal(
                            data_root() / "tasks", options["path"], options["mode"], page.url)
                        self.events.put(("target", {"url": page.url, "record": record, "warnings": plan.warnings}))
                        runner = TaskRunner(page, journal, progress=self._progress, manual=self._manual,
                                            cancel=self.cancel, paste_mode=options["paste"])
                        if action == "verify":
                            runner.verify()
                        else:
                            runner.run(retry_failed_only=action == "retry")
                except Exception as exc:
                    logging.exception("Browser task failed")
                    self.events.put(("error", str(exc) or type(exc).__name__))
                finally:
                    self.events.put(("idle", None))
        finally:
            self.session.close()


class Application(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("飞书 Markdown 图片助手 · 网页版")
        self.geometry("1180x820")
        self.minsize(720, 560)
        self.configure(bg=COLORS["page"])
        self.path = tk.StringVar()
        self.browser = tk.StringVar(value="Microsoft Edge")
        self.mode = tk.StringVar(value="import")
        self.paste = tk.StringVar(value="自动模拟粘贴")
        self.summary = tk.StringVar(value="请选择 Markdown 文件")
        self.status = tk.StringVar(value="准备就绪")
        self.latest_message = tk.StringVar(value="")
        self.target = tk.StringVar(value="目标文档：尚未选择")
        self.opened = False
        self.busy = False
        self.record = None
        self.closing = False
        self.manual_dialog = None
        self._images = {}
        self._layout_job = None
        self._text_scroll_job = None
        self._wide_layout = None
        self._wide_actions = None
        self.commands, self.events, self.answers = queue.Queue(), queue.Queue(), queue.Queue()
        self.cancel = threading.Event()
        self.worker = BrowserWorker(self.commands, self.events, self.answers, self.cancel)
        self.worker.start()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(100, self._drain)

    def _build(self):
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TFrame", background=COLORS["page"])
        style.configure("Card.TFrame", background=COLORS["card"])
        style.configure("TLabel", background=COLORS["page"], foreground=COLORS["ink"], font=("Microsoft YaHei UI", 10))
        style.configure("Card.TLabel", background=COLORS["card"], foreground=COLORS["ink"])
        style.configure("Muted.TLabel", background=COLORS["card"], foreground=COLORS["muted"], font=("Microsoft YaHei UI", 9))
        style.configure("Heading.TLabel", foreground=COLORS["ink"], font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Section.TLabel", background=COLORS["card"], foreground=COLORS["ink"], font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("TRadiobutton", background=COLORS["card"], foreground=COLORS["ink"], font=("Microsoft YaHei UI", 10), padding=(0, 3))
        style.map("TRadiobutton", background=[("active", COLORS["card"])], foreground=[("disabled", "#66758C")])
        style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=(12, 7), background="#F3F4F6",
                        foreground=COLORS["ink"], bordercolor=COLORS["line"], focusthickness=2)
        style.map("TButton", background=[("disabled", "#ECEEF1"), ("active", "#E8EAEE")],
                  foreground=[("disabled", "#66758C")])
        style.configure("Primary.TButton", foreground="white", background=COLORS["blue"], bordercolor=COLORS["blue"])
        style.map("Primary.TButton", foreground=[("disabled", "#455673"), ("!disabled", "white")],
                  background=[("disabled", "#DCE3F1"), ("active", COLORS["blue_dark"])],
                  bordercolor=[("disabled", "#DCE3F1"), ("active", COLORS["blue_dark"])])
        _configure_control_styles(self, style)
        style.configure("Treeview", rowheight=max(30, round(30 * float(self.tk.call("tk", "scaling")) / 1.33)),
                        font=("Microsoft YaHei UI", 10), background="white", fieldbackground="white",
                        foreground=COLORS["ink"], bordercolor=COLORS["line"], relief="flat")
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"),
                        background="#F1F3F5", foreground=COLORS["ink"], relief="flat", padding=(5, 7))
        style.map("Treeview", background=[("selected", COLORS["blue"])], foreground=[("selected", "white")])
        style.configure("Workbench.Horizontal.TProgressbar", background=COLORS["blue"], troughcolor="#E8EAEE",
                        bordercolor="#E8EAEE", lightcolor=COLORS["blue"], darkcolor=COLORS["blue"], thickness=8)

        header = ttk.Frame(self, padding=(24, 16, 24, 12))
        header.pack(fill="x")
        ttk.Label(header, text="飞书 Markdown 图片助手", style="Heading.TLabel").pack(side="left", anchor="w")
        ttk.Label(header, text="浏览器工作台", foreground=COLORS["blue"], font=("Microsoft YaHei UI", 10, "bold")).pack(side="right", anchor="s")

        # A scrollable work area keeps every control reachable on small windows and high DPI.
        footer = ttk.Frame(self, style="Card.TFrame", padding=(22, 10))
        footer.pack(side="bottom", fill="x")
        self.actions = ttk.Frame(footer, style="Card.TFrame")
        self.actions.pack(fill="x")
        self.start_button = ttk.Button(self.actions, text="开始 / 继续", style="Primary.TButton", command=lambda: self._start("run"))
        self.stop_button = ttk.Button(self.actions, text="停止", command=self._stop, state="disabled")
        self.retry_button = ttk.Button(self.actions, text="重试失败图片", command=lambda: self._start("retry"))
        self.verify_button = ttk.Button(self.actions, text="刷新后复核", command=lambda: self._start("verify"))
        self.code_button = ttk.Button(self.actions, text="恢复代码语言", command=lambda: self._start("code_languages"))

        viewport = ttk.Frame(self)
        viewport.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(viewport, background=COLORS["page"], highlightthickness=0, borderwidth=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.page_scrollbar = AutoScrollbar(viewport, orient="vertical", command=self.canvas.yview,
                                             style="Workbench.Vertical.TScrollbar")
        self.page_scrollbar.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=self.page_scrollbar.set)
        shell = ttk.Frame(self.canvas, padding=(22, 0, 18, 18))
        self.canvas_window = self.canvas.create_window((0, 0), window=shell, anchor="nw")
        shell.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._canvas_resized)
        self.bind_all("<MouseWheel>", self._scroll_page, add="+")

        ttk.Label(shell, text="选择文件，打开目标文档，然后开始处理。", foreground=COLORS["muted"]).pack(anchor="w", pady=(0, 12))
        self.setup = ttk.Frame(shell)
        self.setup.pack(fill="x", pady=(0, 12))
        self.doc_card = ttk.Frame(self.setup, style="Card.TFrame", padding=16)
        self.settings_card = ttk.Frame(self.setup, style="Card.TFrame", padding=16)
        doc = self.doc_card
        ttk.Label(doc, text="01  选择 Markdown", style="Section.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(doc, text="选择单个文件或从文件夹中挑选", style="Muted.TLabel").grid(row=1, column=0, columnspan=3, sticky="w", pady=(3, 10))
        self.file_combo = ttk.Combobox(doc, textvariable=self.path, state="readonly", width=25, style="Workbench.TCombobox")
        self.file_combo.grid(row=2, column=0, columnspan=3, sticky="ew")
        self.file_combo.bind("<<ComboboxSelected>>", lambda _: self._preview())
        self.file_button = ttk.Button(doc, text="选择文件", command=self._choose_file)
        self.file_button.grid(row=3, column=0, sticky="w", pady=(9, 0), padx=(0, 8))
        self.folder_button = ttk.Button(doc, text="选择文件夹", command=self._choose_folder)
        self.folder_button.grid(row=3, column=1, sticky="w", pady=(9, 0))
        self.summary_label = ttk.Label(doc, textvariable=self.summary, style="Muted.TLabel", wraplength=420, justify="left")
        self.summary_label.grid(row=4, column=0, columnspan=3, sticky="w", pady=(11, 0))
        doc.columnconfigure(2, weight=1)

        settings = self.settings_card
        ttk.Label(settings, text="02  连接飞书文档", style="Section.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(settings, text="在助手浏览器中登录并打开目标文档", style="Muted.TLabel").grid(row=1, column=0, columnspan=3, sticky="w", pady=(3, 8))
        self.browser_combo = ttk.Combobox(settings, textvariable=self.browser, values=("Microsoft Edge", "Google Chrome"),
                                          state="readonly", width=15, style="Workbench.TCombobox")
        self.browser_combo.grid(row=2, column=0, sticky="ew", padx=(0, 8))
        self.open_button = ttk.Button(settings, text="打开助手浏览器", command=self._open)
        self.open_button.grid(row=2, column=1, columnspan=2, sticky="w")
        self.radio_import = ttk.Radiobutton(settings, text="导入到空白文档", variable=self.mode, value="import")
        self.radio_import.grid(row=3, column=0, sticky="w", pady=(8, 0), padx=(0, 8))
        self.radio_repair = ttk.Radiobutton(settings, text="修复已有文档图片", variable=self.mode, value="repair")
        self.radio_repair.grid(row=3, column=1, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(settings, text="粘贴方式", style="Muted.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.paste_combo = ttk.Combobox(settings, textvariable=self.paste, state="readonly", width=20,
                                       values=("自动模拟粘贴", "兼容模式：使用系统剪贴板"), style="Workbench.TCombobox")
        self.paste_combo.grid(row=4, column=1, columnspan=2, sticky="ew", pady=(8, 0))
        self.target_label = ttk.Label(settings, textvariable=self.target, style="Muted.TLabel", wraplength=420, justify="left")
        self.target_label.grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))
        settings.columnconfigure(1, weight=1)

        result = ttk.Frame(shell, style="Card.TFrame", padding=16)
        result.pack(fill="x")
        result_header = ttk.Frame(result, style="Card.TFrame")
        result_header.pack(fill="x")
        ttk.Label(result_header, text="03  图片清单与进度", style="Section.TLabel").pack(side="left")
        tk.Label(result_header, textvariable=self.status, bg=COLORS["blue_pale"], fg=COLORS["blue_dark"],
                 font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=4).pack(side="right")
        ttk.Label(result, text="仅保留一个目标文档标签页；处理期间请勿编辑文档。", style="Muted.TLabel").pack(anchor="w", pady=(3, 10))
        self.latest_label = ttk.Label(result, textvariable=self.latest_message, style="Card.TLabel", justify="left")
        self.latest_label.pack(anchor="w", pady=(0, 10))

        stats = ttk.Frame(result, style="Card.TFrame")
        stats.pack(fill="x", pady=(0, 10))
        self.stat_values = {}
        for key, label in (
            ("total", "图片总数"), ("displayed", "已显示"), ("pending", "待处理"),
            ("failed", "失败"), ("unknown", "待确认"),
        ):
            tile = tk.Frame(stats, bg=COLORS["page"], padx=10, pady=6)
            tile.pack(side="left", fill="both", expand=True, padx=(0, 6))
            value = tk.StringVar(value="0")
            self.stat_values[key] = value
            tk.Label(tile, text=label, bg=COLORS["page"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)).pack(anchor="w")
            tk.Label(tile, textvariable=value, bg=COLORS["page"], fg=COLORS["ink"], font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")

        grid = ttk.Frame(result, style="Card.TFrame")
        grid.pack(fill="both", expand=True)
        columns = ("number", "line", "source", "kind", "status", "detail")
        self.tree = ttk.Treeview(grid, columns=columns, show="headings", selectmode="browse", height=5)
        for column, title, width, stretch in (("number", "序号", 55, False), ("line", "行号", 58, False),
                                              ("source", "图片引用", 270, True), ("kind", "类型", 62, False),
                                              ("status", "状态", 130, False), ("detail", "说明", 220, True)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, minwidth=40, stretch=stretch, anchor="w")
        self.tree.bind("<<TreeviewSelect>>", self._show_selected_image)
        self.tree_scrollbar = AutoScrollbar(grid, orient="vertical", command=self.tree.yview,
                                             style="Card.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=self.tree_scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree_scrollbar.pack(side="right", fill="y")
        self.progress = ttk.Progressbar(result, mode="determinate", style="Workbench.Horizontal.TProgressbar")
        self.progress.pack(fill="x", pady=(10, 4))
        self.progress_caption = tk.StringVar(value="已处理 0 / 0 · 处理中 0")
        ttk.Label(result, textvariable=self.progress_caption, style="Muted.TLabel").pack(anchor="w")
        ttk.Label(result, text="选中图片的完整信息  ·  可选择并复制", style="Muted.TLabel").pack(anchor="w", pady=(10, 4))
        detail_box = ttk.Frame(result, style="Card.TFrame")
        detail_box.pack(fill="x")
        self.detail_text = tk.Text(detail_box, height=3, wrap="word", state="disabled", relief="flat", padx=9, pady=6,
                                   background="#F5F6F8", foreground=COLORS["ink"], font=("Microsoft YaHei UI", 9))
        self.detail_scrollbar = AutoScrollbar(detail_box, orient="vertical", command=self.detail_text.yview,
                                              style="Workbench.Vertical.TScrollbar")
        self.detail_text.configure(yscrollcommand=self.detail_scrollbar.set)
        self.detail_text.pack(side="left", fill="both", expand=True)
        self.detail_scrollbar.pack(side="right", fill="y")
        self.detail_text.bind("<Configure>", self._schedule_text_scroll_sync, add="+")
        self._show_selected_image()
        ttk.Label(result, text="运行日志", style="Muted.TLabel").pack(anchor="w", pady=(10, 4))
        log_box = ttk.Frame(result, style="Card.TFrame")
        log_box.pack(fill="x")
        self.log = tk.Text(log_box, height=3, wrap="word", state="disabled", relief="flat", padx=9, pady=6,
                           background="#F5F6F8", foreground=COLORS["ink"], font=("Microsoft YaHei UI", 9))
        self.log_scrollbar = AutoScrollbar(log_box, orient="vertical", command=self.log.yview,
                                           style="Workbench.Vertical.TScrollbar")
        self.log.configure(yscrollcommand=self.log_scrollbar.set)
        self.log.pack(side="left", fill="both", expand=True)
        self.log_scrollbar.pack(side="right", fill="y")
        self.log.bind("<Configure>", self._schedule_text_scroll_sync, add="+")
        self._layout_content()
        self._append("先选择文件，再打开助手浏览器并登录飞书。")

    def _canvas_resized(self, event):
        self.canvas.itemconfigure(self.canvas_window, width=event.width)
        if self._layout_job is None:
            self._layout_job = self.after_idle(self._layout_content)

    def _layout_content(self):
        self._layout_job = None
        scale = float(self.tk.call("tk", "scaling")) / 1.33
        width = max(self.canvas.winfo_width(), self.winfo_width() - 35)
        wide = width >= max(860, round(860 * scale))
        if wide != self._wide_layout:
            self._wide_layout = wide
            self.doc_card.grid_forget()
            self.settings_card.grid_forget()
            self.setup.columnconfigure(0, weight=1, uniform="setup" if wide else "")
            self.setup.columnconfigure(1, weight=1 if wide else 0, uniform="setup" if wide else "")
            self.doc_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6) if wide else 0)
            self.settings_card.grid(row=0 if wide else 1, column=1 if wide else 0, sticky="nsew",
                                    padx=(6, 0) if wide else 0, pady=0 if wide else (10, 0))
        card_width = max(220, (width - 80) // 2 if wide else width - 80)
        self.summary_label.configure(wraplength=card_width)
        self.target_label.configure(wraplength=card_width)
        self.latest_label.configure(wraplength=max(200, width - 100))
        # The selected-row panel supplies the full detail when space is tight.
        self.tree.configure(displaycolumns=("number", "line", "source", "kind", "status", "detail") if wide
                            else ("number", "line", "source", "kind", "status"))

        buttons = (self.start_button, self.stop_button, self.retry_button, self.verify_button, self.code_button)
        needed = sum(button.winfo_reqwidth() + 8 for button in buttons)
        wide_actions = max(self.actions.winfo_width(), self.winfo_width() - 44) >= needed
        if wide_actions != self._wide_actions:
            self._wide_actions = wide_actions
            for button in buttons:
                button.grid_forget()
            for index, button in enumerate(buttons):
                row = 0 if wide_actions or index < 2 else 1
                column = index if row == 0 else index - 2
                button.grid(row=row, column=column, sticky="w", padx=(0, 8), pady=(0, 6) if row == 0 and not wide_actions else 0)

    def _scroll_page(self, event):
        if event.widget.winfo_toplevel() is not self or event.widget in (self.tree, self.log, self.detail_text):
            return
        if event.delta:
            target = {self.tree_scrollbar: self.tree, self.detail_scrollbar: self.detail_text,
                      self.log_scrollbar: self.log}.get(event.widget, self.canvas)
            target.yview_scroll(-int(event.delta / 120), "units")

    def _schedule_text_scroll_sync(self, _event=None):
        # Tk's wrapped Text widget can report stale scrollbar fractions until
        # its display lines are calculated, even after yscrollcommand fires.
        if self._text_scroll_job is None:
            self._text_scroll_job = self.after_idle(self._sync_text_scrollbars)

    def _sync_text_scrollbars(self):
        self._text_scroll_job = None
        for text_name, bar_name in (("detail_text", "detail_scrollbar"), ("log", "log_scrollbar")):
            widget = getattr(self, text_name, None)
            scrollbar = getattr(self, bar_name, None)
            if widget is not None and scrollbar is not None:
                widget.count("1.0", "end", "displaylines")
                scrollbar.set(*widget.yview())

    def _show_selected_image(self, _event=None):
        selected = self.tree.selection()
        image = self._images.get(selected[0]) if selected else None
        if image:
            lines = [f"引用：{image.get('source', '')}"]
            if not image.get("remote") and image.get("local_path"):
                lines.append(f"本地路径：{image['local_path']}")
            lines.append(f"状态：{STATUS.get(image.get('status'), image.get('status', ''))}")
            if image.get("detail"):
                lines.append(f"说明：{image['detail']}")
            text = "\n".join(lines)
        else:
            text = "选择列表中的图片后，可在这里查看完整引用、路径和处理说明。"
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", text)
        self.detail_text.configure(state="disabled")
        self._schedule_text_scroll_sync()

    def _choose_file(self):
        path = filedialog.askopenfilename(title="选择 Markdown 文件", filetypes=[("Markdown", "*.md"), ("全部文件", "*.*")])
        if path:
            self.file_combo["values"] = (path,)
            self.path.set(path)
            self._preview()

    def _choose_folder(self):
        folder = filedialog.askdirectory(title="选择 Markdown 文件夹")
        if not folder:
            return
        paths = sorted((p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() == ".md"), key=lambda p: p.name.casefold())
        if not paths:
            messagebox.showinfo("没有 Markdown 文件", "该文件夹中没有 .md 文件。", parent=self)
            return
        self.file_combo["values"] = tuple(map(str, paths))
        self.path.set(str(paths[0]))
        self._preview()
        self._append(f"文件夹中找到 {len(paths)} 个 Markdown 文件；请逐篇选择文件和目标文档。")

    def _preview(self):
        try:
            plan = build_plan(self.path.get())
            file = Path(plan.source_path)
            local = sum(not i.remote for i in plan.images)
            missing = sum(not i.remote and (not i.local_path or not Path(i.local_path).is_file()) for i in plan.images)
            self.summary.set(f"大小 {file.stat().st_size / 1024:.1f} KB  ·  图片 {len(plan.images)} 张  ·  本地 {local} 张  ·  网络 {len(plan.images) - local} 张  ·  本地缺失 {missing} 张")
            self.record = None
            self._rows([vars(i) for i in plan.images])
            self.progress["value"] = 0
            for warning in plan.warnings:
                self._append(warning)
        except Exception as exc:
            self.summary.set("文件无法预览")
            self._rows([])
            messagebox.showerror("无法读取 Markdown", str(exc), parent=self)

    def _rows(self, images):
        selected = self.tree.selection()
        top = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        self._images = {}
        for image in images:
            detail = image.get("error", "")
            if image.get("status") == "PENDING" and not image.get("remote") and not Path(image.get("local_path") or "").is_file():
                detail = "本地文件不存在或路径无效"
            iid = str(image["index"])
            self._images[iid] = {**image, "detail": detail}
            status = image.get("status", "PENDING")
            tag = "displayed" if status in ("DISPLAYED", "RELOADED", "VERIFIED") else status.lower()
            self.tree.insert("", "end", iid=iid, tags=(tag,), values=(
                image["index"] + 1, image["line"], image["source"], "网络" if image["remote"] else "本地",
                STATUS.get(status, status), detail))
        if selected and selected[0] in self._images:
            self.tree.selection_set(selected[0])
            self.tree.yview_moveto(top)
        elif self._images:
            self.tree.selection_set(next(iter(self._images)))
        self._show_selected_image()
        counts = image_counts(images)
        for key, value in self.stat_values.items():
            value.set(str(counts[key]))
        done = counts["displayed"] + counts["failed"] + counts["unknown"]
        self.progress.configure(maximum=max(1, counts["total"]), value=done)
        self.progress_caption.set(f"已处理 {done} / {counts['total']} · 处理中 {counts['inserting']}")

    def _append(self, message):
        self.latest_message.set("最新动态：" + message)
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        self._schedule_text_scroll_sync()

    def _set_busy(self, value):
        self.busy = value
        for widget in (self.file_button, self.folder_button, self.open_button, self.start_button, self.retry_button,
                       self.verify_button, self.code_button, self.radio_import, self.radio_repair):
            widget.configure(state="disabled" if value else "normal")
        self.file_combo.configure(state="disabled" if value else "readonly")
        self.browser_combo.configure(state="disabled" if value or self.opened else "readonly")
        self.paste_combo.configure(state="disabled" if value else "readonly")
        self.open_button.configure(state="disabled" if value or self.opened else "normal")
        self.stop_button.configure(state="normal" if value else "disabled")

    def _open(self):
        self.cancel.clear()
        self._set_busy(True)
        self.status.set("正在打开浏览器")
        self.commands.put(("open", {"browser": self.browser.get()}))

    def _start(self, action):
        if not self.path.get():
            messagebox.showinfo("请选择文件", "请先选择 Markdown 文件。", parent=self)
            return
        if not self.opened:
            messagebox.showinfo("请打开浏览器", "请先打开助手浏览器，在其中登录并打开目标飞书文档。", parent=self)
            return
        if action == "verify" and not messagebox.askokcancel("刷新后复核", "请先确认飞书已保存，然后手动刷新目标文档并等待图片加载；确认已完成后点击“确定”。", parent=self):
            return
        try:
            while True:
                self.answers.get_nowait()
        except queue.Empty:
            pass
        self.cancel.clear()
        self._set_busy(True)
        self.status.set("处理中")
        self.commands.put((action, {"path": self.path.get(), "mode": self.mode.get(),
                                    "paste": "synthetic" if self.paste.get() == "自动模拟粘贴" else "native"}))

    def _stop(self):
        self.cancel.set()
        if self.manual_dialog and self.manual_dialog.winfo_exists():
            self.manual_dialog.destroy()
            self.manual_dialog = None
            self.answers.put("stop")
        self.status.set("正在停止")
        self._append("已请求停止，将在当前安全步骤完成后停止。")

    def _manual(self, image):
        if self.cancel.is_set():
            self.answers.put("stop")
            return
        dialog = tk.Toplevel(self)
        self.manual_dialog = dialog
        dialog.title("请在飞书中定位图片")
        dialog.transient(self)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=20, style="Card.TFrame")
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"第 {image['index'] + 1} 张图片需要手动定位", style="Section.TLabel").pack(anchor="w")
        ttk.Label(body, text=f"Markdown 第 {image['line']} 行：{image['source']}",
                  style="Card.TLabel", wraplength=540).pack(anchor="w", pady=(10, 8))
        ttk.Label(body, text="切换到飞书，单击选中要替换的图片块，或选中对应的引用文字；然后回到这里点击“已选中”。\n"
                             "替换图片块需要使用“自动模拟粘贴”。", style="Card.TLabel", wraplength=540,
                  justify="left").pack(anchor="w", pady=(0, 16))
        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(fill="x")

        def finish(decision):
            if self.manual_dialog is not dialog:
                return
            self.manual_dialog = None
            dialog.destroy()
            self.answers.put(decision)

        ttk.Button(buttons, text="已选中，继续", style="Primary.TButton", command=lambda: finish("selected")).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="跳过此图片", command=lambda: finish("skip")).pack(side="left", padx=(0, 6))
        ttk.Button(buttons, text="停止任务", command=lambda: finish("stop")).pack(side="left")
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish("stop"))
        dialog.bind("<Escape>", lambda _: finish("stop"))
        dialog.update_idletasks()
        x = max(0, min(self.winfo_rootx() + (self.winfo_width() - dialog.winfo_reqwidth()) // 2,
                       self.winfo_screenwidth() - dialog.winfo_reqwidth()))
        y = max(0, min(self.winfo_rooty() + (self.winfo_height() - dialog.winfo_reqheight()) // 2,
                       self.winfo_screenheight() - dialog.winfo_reqheight()))
        dialog.geometry(f"+{x}+{y}")
        dialog.lift()

    def _drain(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "opened":
                    self.opened = True
                    self._append("助手浏览器已打开。请在该窗口登录飞书，并打开唯一的目标文档。")
                elif kind == "closed":
                    self.opened = False
                    self._append("助手浏览器已关闭，可重新打开继续任务。")
                    if not self.busy:
                        self._set_busy(False)
                elif kind == "target":
                    self.target.set("目标文档：" + value["url"])
                    self.record = value["record"]
                    self._rows(self.record["images"])
                    for warning in value["warnings"]:
                        self._append(warning)
                elif kind == "code_target":
                    self.target.set("目标文档：" + value["url"])
                    self.record = value["record"]
                    self._rows(self.record["images"] if self.record else [])
                    if not self.record:
                        self.progress.configure(value=0)
                        self._append("当前仅处理代码块；没有对应的图片任务记录。")
                elif kind == "code_log":
                    self._append(value)
                elif kind == "progress":
                    message, self.record = value
                    images = self.record["images"]
                    self._rows(images)
                    done = sum(i["status"] in ("DISPLAYED", "RELOADED", "VERIFIED", "FAILED", "UNKNOWN") for i in images)
                    self.progress.configure(maximum=max(1, len(images)), value=done)
                    self.status.set(f"已处理 {done}/{len(images)}")
                    if message:
                        self._append(message)
                elif kind == "manual":
                    self._manual(value)
                elif kind == "error":
                    self.status.set("已停止，请查看原因")
                    self._append(value)
                    messagebox.showerror("任务未完成", value, parent=self)
                elif kind == "idle":
                    self._set_busy(False)
                    if self.status.get() in ("正在打开浏览器", "处理中"):
                        self.status.set("准备就绪")
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(100, self._drain)

    def _close(self):
        if self.closing:
            return
        if self.busy:
            self._stop()
            messagebox.showinfo("正在停止", "请等待当前步骤安全结束后再关闭助手。", parent=self)
            return
        self.closing = True
        self.status.set("正在关闭浏览器")
        self._set_busy(True)
        self.stop_button.configure(state="disabled")
        self.commands.put(("quit", {}))

        def finish_close():
            if self.worker.is_alive():
                self.after(100, finish_close)
            else:
                self.destroy()

        self.after(100, finish_close)


def main():
    logdir = data_root() / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=logdir / "helper.log", level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(message)s")
    Application().mainloop()


if __name__ == "__main__":
    main()
