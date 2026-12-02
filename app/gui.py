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

from .browser import BrowserSession, data_root
from .code_languages import CodeLanguageRepair
from .engine import TaskRunner
from .journal import existing_journal, open_journal
from .planner import build_plan


STATUS = {
    "PENDING": "待处理", "INSERTING": "正在粘贴", "DISPLAYED": "网页已显示",
    "RELOADED": "刷新后已显示", "VERIFIED": "刷新复核通过", "FAILED": "失败", "UNKNOWN": "待人工检查",
}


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
        self.geometry("1120x780")
        self.minsize(780, 620)
        self.configure(bg="#f3f5f9")
        self.path = tk.StringVar()
        self.browser = tk.StringVar(value="Microsoft Edge")
        self.mode = tk.StringVar(value="import")
        self.paste = tk.StringVar(value="自动模拟粘贴")
        self.summary = tk.StringVar(value="请选择 Markdown 文件")
        self.status = tk.StringVar(value="准备就绪")
        self.target = tk.StringVar(value="目标文档：尚未选择")
        self.opened = False
        self.busy = False
        self.record = None
        self.closing = False
        self.manual_dialog = None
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
        style.configure("TFrame", background="#f3f5f9")
        style.configure("Card.TFrame", background="white")
        style.configure("TLabel", background="#f3f5f9", foreground="#24324a", font=("Microsoft YaHei UI", 9))
        style.configure("Card.TLabel", background="white", foreground="#24324a")
        style.configure("Heading.TLabel", background="#f3f5f9", foreground="#13213b", font=("Microsoft YaHei UI", 17, "bold"))
        style.configure("Section.TLabel", background="white", foreground="#182b4b", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("TRadiobutton", background="white", font=("Microsoft YaHei UI", 9))
        style.configure("TButton", font=("Microsoft YaHei UI", 9), padding=(10, 5))
        style.configure("Primary.TButton", foreground="white", background="#315efb")
        style.map("Primary.TButton", background=[("disabled", "#9aa9dc"), ("active", "#254ad2")])
        style.configure("Treeview", rowheight=27, font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        shell = ttk.Frame(self, padding=(22, 16))
        shell.pack(fill="both", expand=True)
        ttk.Label(shell, text="飞书 Markdown 图片助手", style="Heading.TLabel").pack(anchor="w")
        ttk.Label(shell, text="网页版 · 在自己的浏览器中登录飞书，用粘贴插入正文和图片").pack(anchor="w", pady=(2, 12))

        doc = ttk.Frame(shell, style="Card.TFrame", padding=14)
        doc.pack(fill="x", pady=(0, 9))
        ttk.Label(doc, text="1  选择 Markdown", style="Section.TLabel").grid(row=0, column=0, sticky="w", columnspan=4)
        self.file_combo = ttk.Combobox(doc, textvariable=self.path, state="readonly")
        self.file_combo.grid(row=1, column=0, sticky="ew", pady=(8, 5), padx=(0, 8))
        self.file_combo.bind("<<ComboboxSelected>>", lambda _: self._preview())
        self.file_button = ttk.Button(doc, text="选择文件", command=self._choose_file)
        self.file_button.grid(row=1, column=1, padx=(0, 5))
        self.folder_button = ttk.Button(doc, text="选择文件夹", command=self._choose_folder)
        self.folder_button.grid(row=1, column=2)
        ttk.Label(doc, textvariable=self.summary, style="Card.TLabel").grid(row=2, column=0, sticky="w", columnspan=4)
        doc.columnconfigure(0, weight=1)

        settings = ttk.Frame(shell, style="Card.TFrame", padding=14)
        settings.pack(fill="x", pady=(0, 9))
        ttk.Label(settings, text="2  打开飞书并选择处理方式", style="Section.TLabel").grid(row=0, column=0, columnspan=6, sticky="w")
        self.browser_combo = ttk.Combobox(settings, textvariable=self.browser, values=("Microsoft Edge", "Google Chrome"), state="readonly", width=18)
        self.browser_combo.grid(row=1, column=0, sticky="w", pady=(8, 3), padx=(0, 6))
        self.open_button = ttk.Button(settings, text="打开助手浏览器", command=self._open, style="Primary.TButton")
        self.open_button.grid(row=1, column=1, sticky="w", padx=(0, 12))
        self.radio_import = ttk.Radiobutton(settings, text="导入到空白文档", variable=self.mode, value="import")
        self.radio_import.grid(row=1, column=2, sticky="w", padx=(0, 10))
        self.radio_repair = ttk.Radiobutton(settings, text="修复已有文档图片", variable=self.mode, value="repair")
        self.radio_repair.grid(row=1, column=3, sticky="w")
        ttk.Label(settings, text="粘贴方式", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=(7, 0))
        self.paste_combo = ttk.Combobox(settings, textvariable=self.paste, state="readonly", width=20,
                                       values=("自动模拟粘贴", "兼容模式：使用系统剪贴板"))
        self.paste_combo.grid(row=2, column=1, columnspan=2, sticky="w", pady=(7, 0))
        ttk.Label(settings, text="仅保留一个目标飞书文档标签页；任务期间请勿编辑文档。", style="Card.TLabel").grid(row=3, column=0, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Label(settings, textvariable=self.target, style="Card.TLabel", wraplength=920).grid(row=4, column=0, columnspan=6, sticky="w", pady=(3, 0))

        result = ttk.Frame(shell, style="Card.TFrame", padding=14)
        result.pack(fill="both", expand=True)
        header = ttk.Frame(result, style="Card.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="3  图片清单与处理进度", style="Section.TLabel").pack(side="left")
        ttk.Label(header, textvariable=self.status, style="Card.TLabel").pack(side="right")
        grid = ttk.Frame(result, style="Card.TFrame")
        grid.pack(fill="both", expand=True, pady=(9, 8))
        columns = ("number", "line", "source", "kind", "status", "detail")
        self.tree = ttk.Treeview(grid, columns=columns, show="headings", selectmode="browse", height=6)
        for column, title, width, stretch in (("number", "序号", 52, False), ("line", "行号", 56, False),
                                              ("source", "图片引用", 260, True), ("kind", "类型", 60, False),
                                              ("status", "状态", 112, False), ("detail", "说明", 260, True)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, minwidth=45, stretch=stretch, anchor="w")
        scrollbar = ttk.Scrollbar(grid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.progress = ttk.Progressbar(result, mode="determinate")
        self.progress.pack(fill="x", pady=(0, 8))
        controls = ttk.Frame(result, style="Card.TFrame")
        controls.pack(fill="x")
        self.start_button = ttk.Button(controls, text="开始 / 继续", style="Primary.TButton", command=lambda: self._start("run"))
        self.start_button.pack(side="left", padx=(0, 6))
        self.retry_button = ttk.Button(controls, text="重试失败图片", command=lambda: self._start("retry"))
        self.retry_button.pack(side="left", padx=(0, 6))
        self.verify_button = ttk.Button(controls, text="刷新后复核", command=lambda: self._start("verify"))
        self.verify_button.pack(side="left", padx=(0, 6))
        self.code_button = ttk.Button(controls, text="恢复代码语言", command=lambda: self._start("code_languages"))
        self.code_button.pack(side="left", padx=(0, 6))
        self.stop_button = ttk.Button(controls, text="停止", command=self._stop, state="disabled")
        self.stop_button.pack(side="left")
        self.log = tk.Text(result, height=4, wrap="word", state="disabled", relief="flat", background="#f5f7fb",
                           foreground="#46566f", font=("Microsoft YaHei UI", 9))
        self.log.pack(fill="x", pady=(9, 0))
        self._append("先选择文件，再打开助手浏览器并登录飞书。")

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
        self.tree.delete(*self.tree.get_children())
        for image in images:
            detail = image.get("error", "")
            if image.get("status") == "PENDING" and not image.get("remote") and not Path(image.get("local_path") or "").is_file():
                detail = "本地文件不存在或路径无效"
            self.tree.insert("", "end", iid=str(image["index"]), values=(
                image["index"] + 1, image["line"], image["source"], "网络" if image["remote"] else "本地",
                STATUS.get(image["status"], image["status"]), detail))

    def _append(self, message):
        self.log.configure(state="normal")
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {message}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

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
