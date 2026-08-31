from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from tkinter import filedialog, messagebox

from .jobs import AlignmentJobManager, progress_percent_from_worker_message, read_progress_events
from .runtime import (
    CachedGpuDetector,
    ResourceManager,
    format_bytes,
    prepare_alignment_environment,
    summarize_statuses,
)
from .worker import AlignmentJobConfig, JsonlProgressWriter, run_alignment_job

APP_TITLE = "InkForge Subtitle Aligner"

BG = ("#F5F7FB", "#0B1120")
SIDEBAR = ("#E8EEF7", "#111827")
CARD = ("#FFFFFF", "#182235")
CARD_ALT = ("#F8FAFC", "#1F2937")
TEXT = ("#0F172A", "#F8FAFC")
MUTED = ("#64748B", "#CBD5E1")
PRIMARY = ("#2563EB", "#60A5FA")
PRIMARY_HOVER = ("#1D4ED8", "#3B82F6")
BORDER = ("#D7DEE9", "#334155")

LANGUAGE_OPTIONS = {
    "自动识别": "auto",
    "中文": "zh",
    "英文": "en",
    "西班牙语": "es",
    "德语": "de",
}
PROFILE_OPTIONS = {
    "快速": "fast",
    "均衡": "balanced",
    "高精度": "accurate",
}


def launch_gui() -> None:
    try:
        import customtkinter as ctk
    except ModuleNotFoundError:
        _launch_tkinter_missing_dependency()
        return

    ctk.set_appearance_mode("System")
    ctk.set_default_color_theme("blue")
    app = SubtitleAlignerApp(ctk)
    app.mainloop()


def _launch_tkinter_missing_dependency() -> None:
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    messagebox.showerror(
        APP_TITLE,
        "缺少 CustomTkinter，无法启动新版图形界面。\n\n"
        "请在打包环境安装 customtkinter，或使用轻安装包的资源修复功能。",
    )
    root.destroy()


class SubtitleAlignerApp:
    def __init__(self, ctk_module):
        self.ctk = ctk_module
        self.root = ctk_module.CTk()
        self.root.title(APP_TITLE)
        self.root.geometry("1120x760")
        self.root.minsize(980, 680)
        self.root.configure(fg_color=BG)

        self.manager = ResourceManager()
        self.gpu_detector = CachedGpuDetector()
        self.job_manager = AlignmentJobManager(
            max_workers=_local_worker_count(),
            run_func=self._run_prepared_alignment,
        )
        self._refresh_in_flight = False
        self._active_page = "workspace"
        self._nav_buttons = {}
        self._log_lines: list[str] = []
        self._job_lines: list[str] = []
        self._progress_seen_counts: dict[str, int] = {}
        self._progress_poll_started = False

        self.audio_var = ctk_module.StringVar()
        self.text_var = ctk_module.StringVar()
        self.output_var = ctk_module.StringVar(value=str(Path.home() / "InkForgeSubtitleOutput"))
        self.basename_var = ctk_module.StringVar(value="subtitle")
        self.language_var = ctk_module.StringVar(value="自动识别")
        self.profile_var = ctk_module.StringVar(value="均衡")
        self.status_var = ctk_module.StringVar(value="准备就绪")
        self.progress_var = ctk_module.DoubleVar(value=0)
        self.resource_status_var = ctk_module.StringVar(value="")
        self.resource_notice_var = ctk_module.StringVar(value="资源操作提示会显示在这里。")
        self.settings_var = ctk_module.StringVar(value="")
        self.jobs_var = ctk_module.StringVar(value="任务: 0")

        self.content = None
        self.log_box = None
        self.jobs_box = None

        self._build()
        self.show_page("workspace")
        self.refresh_resources()
        self._schedule_progress_poll()

    def mainloop(self) -> None:
        self.root.mainloop()

    def _build(self) -> None:
        ctk = self.ctk
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        nav = ctk.CTkFrame(self.root, width=210, corner_radius=0, fg_color=SIDEBAR)
        nav.grid(row=0, column=0, sticky="nsew")
        nav.grid_propagate(False)

        ctk.CTkLabel(
            nav,
            text="InkForge\nSubtitle",
            font=ctk.CTkFont(size=24, weight="bold"),
            text_color=TEXT,
            justify="left",
        ).pack(padx=22, pady=(28, 4), anchor="w")
        ctk.CTkLabel(
            nav,
            text="本地字幕工作台",
            font=ctk.CTkFont(size=13),
            text_color=MUTED,
        ).pack(padx=22, pady=(0, 24), anchor="w")

        for label, page in [
            ("工作台", "workspace"),
            ("导出", "export"),
            ("资源", "resources"),
            ("设置", "settings"),
        ]:
            button = ctk.CTkButton(
                nav,
                text=label,
                height=38,
                anchor="w",
                fg_color="transparent",
                text_color=TEXT,
                hover_color=("#D5E0F2", "#243247"),
                corner_radius=8,
                command=lambda current=page: self.show_page(current),
            )
            button.pack(padx=14, pady=4, fill="x")
            self._nav_buttons[page] = button

        ctk.CTkLabel(
            nav,
            text="资源按需下载\n主程序保持轻量",
            font=ctk.CTkFont(size=12),
            text_color=MUTED,
            justify="left",
        ).pack(padx=22, pady=(24, 0), anchor="w")

        self.content = ctk.CTkScrollableFrame(
            self.root,
            fg_color=BG,
            corner_radius=0,
            scrollbar_button_color=("#CBD5E1", "#334155"),
            scrollbar_button_hover_color=("#94A3B8", "#475569"),
        )
        self.content.grid(row=0, column=1, sticky="nsew", padx=28, pady=26)
        self.content.grid_columnconfigure(0, weight=1)

    def show_page(self, page: str) -> None:
        if self.content is None:
            return
        self._active_page = page
        for current, button in self._nav_buttons.items():
            button.configure(fg_color=PRIMARY if current == page else "transparent")
        for child in self.content.winfo_children():
            child.destroy()
        self.content.grid_rowconfigure(3, weight=0)
        {
            "workspace": self._build_workspace_page,
            "export": self._build_export_page,
            "resources": self._build_resources_page,
            "settings": self._build_settings_page,
        }.get(page, self._build_workspace_page)()

    def _page_header(self, title: str, subtitle: str) -> None:
        ctk = self.ctk
        ctk.CTkLabel(
            self.content, text=title, font=ctk.CTkFont(size=28, weight="bold"), text_color=TEXT
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(self.content, text=subtitle, text_color=MUTED).grid(
            row=1, column=0, sticky="w", pady=(4, 18)
        )

    def _build_workspace_page(self) -> None:
        self._page_header(
            "字幕工作台", "导入音频和原稿，首次运行会自动准备资源，然后开始字幕匹配。"
        )
        self.content.grid_rowconfigure(4, weight=1)
        self._file_card(self.content).grid(row=2, column=0, sticky="ew", pady=(0, 14))
        self._run_card(self.content).grid(row=3, column=0, sticky="ew", pady=(0, 14))
        self._activity_card(self.content).grid(row=4, column=0, sticky="nsew")

    def _file_card(self, parent):
        ctk = self.ctk
        frame = ctk.CTkFrame(
            parent, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        frame.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            frame, text="导入文件", font=ctk.CTkFont(size=16, weight="bold"), text_color=TEXT
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=18, pady=(16, 10))
        self._path_row(frame, 1, "音频", self.audio_var, self.pick_audio)
        self._path_row(frame, 2, "文稿", self.text_var, self.pick_text)
        self._path_row(frame, 3, "输出目录", self.output_var, self.pick_output_dir)
        return frame

    def _run_card(self, parent):
        ctk = self.ctk
        frame = ctk.CTkFrame(
            parent, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        for col in range(4):
            frame.grid_columnconfigure(col, weight=1)
        ctk.CTkLabel(
            frame, text="匹配设置", font=ctk.CTkFont(size=16, weight="bold"), text_color=TEXT
        ).grid(row=0, column=0, columnspan=4, sticky="w", padx=18, pady=(16, 10))
        self._field_label(frame, "输出文件名").grid(row=1, column=0, sticky="w", padx=(18, 8))
        self._field_label(frame, "语言").grid(row=1, column=1, sticky="w", padx=8)
        self._field_label(frame, "模型档位").grid(row=1, column=2, sticky="w", padx=8)
        self._field_label(frame, " ").grid(row=1, column=3, sticky="w", padx=(8, 18))

        ctk.CTkEntry(frame, textvariable=self.basename_var, height=36, border_color=BORDER).grid(
            row=2, column=0, sticky="ew", padx=(18, 8), pady=(4, 18)
        )
        ctk.CTkOptionMenu(
            frame,
            variable=self.language_var,
            values=list(LANGUAGE_OPTIONS.keys()),
            height=36,
            fg_color=("#EEF2FF", "#243247"),
            button_color=PRIMARY,
            button_hover_color=PRIMARY_HOVER,
            text_color=TEXT,
        ).grid(row=2, column=1, sticky="ew", padx=8, pady=(4, 18))
        ctk.CTkOptionMenu(
            frame,
            variable=self.profile_var,
            values=list(PROFILE_OPTIONS.keys()),
            height=36,
            fg_color=("#EEF2FF", "#243247"),
            button_color=PRIMARY,
            button_hover_color=PRIMARY_HOVER,
            text_color=TEXT,
        ).grid(row=2, column=2, sticky="ew", padx=8, pady=(4, 18))
        ctk.CTkButton(
            frame,
            text="开始匹配字幕",
            height=36,
            fg_color=PRIMARY,
            hover_color=PRIMARY_HOVER,
            command=self.start_alignment,
        ).grid(row=2, column=3, sticky="ew", padx=(8, 18), pady=(4, 18))
        return frame

    def _activity_card(self, parent):
        ctk = self.ctk
        frame = ctk.CTkFrame(
            parent, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(5, weight=1)
        header = ctk.CTkFrame(frame, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 8))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            textvariable=self.status_var,
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color=TEXT,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(header, textvariable=self.jobs_var, text_color=MUTED).grid(
            row=0, column=1, sticky="e"
        )

        ctk.CTkProgressBar(
            frame, variable=self.progress_var, height=10, progress_color=PRIMARY
        ).grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 12))

        actions = ctk.CTkFrame(frame, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 10))
        self._glass_button(actions, "刷新资源", self.refresh_resources, width=110).pack(
            side="left", padx=(0, 8)
        )
        self._glass_button(actions, "打开输出目录", self.open_output_dir, width=130).pack(
            side="left", padx=(0, 8)
        )
        self._glass_button(actions, "打开资源目录", self.open_runtime_dir, width=130).pack(
            side="left"
        )

        ctk.CTkLabel(frame, text="任务", text_color=MUTED).grid(
            row=3, column=0, sticky="w", padx=18
        )
        self.jobs_box = ctk.CTkTextbox(
            frame, height=86, fg_color=CARD_ALT, border_width=1, border_color=BORDER
        )
        self.jobs_box.grid(row=4, column=0, sticky="ew", padx=18, pady=(4, 12))

        ctk.CTkLabel(frame, text="日志", text_color=MUTED).grid(
            row=5, column=0, sticky="nw", padx=18
        )
        self.log_box = ctk.CTkTextbox(
            frame, height=170, fg_color=CARD_ALT, border_width=1, border_color=BORDER
        )
        self.log_box.grid(row=6, column=0, sticky="nsew", padx=18, pady=(4, 18))
        self._render_activity_buffers()
        return frame

    def _build_export_page(self) -> None:
        ctk = self.ctk
        self._page_header("导出结果", "桌面版默认只输出 SRT，避免生成多余文件。")
        frame = ctk.CTkFrame(
            self.content, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        frame.grid_columnconfigure(1, weight=1)
        frame.grid(row=2, column=0, sticky="ew")
        self._path_row(frame, 0, "输出目录", self.output_var, self.pick_output_dir)
        self._glass_button(frame, "打开输出目录", self.open_output_dir, width=130).grid(
            row=1, column=0, sticky="w", padx=18, pady=(8, 18)
        )
        self._glass_button(
            frame, "打开 SRT", lambda: self.open_output_file(".srt"), width=110
        ).grid(row=1, column=1, sticky="w", padx=8, pady=(8, 18))

    def _build_resources_page(self) -> None:
        ctk = self.ctk
        self._page_header("资源管理", "查看首次运行需要的本地资源；工作台开始匹配时也会自动准备。")
        frame = ctk.CTkFrame(
            self.content, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        frame.grid_columnconfigure(0, weight=1)
        frame.grid(row=2, column=0, sticky="nsew")
        ctk.CTkLabel(
            frame, textvariable=self.resource_status_var, justify="left", text_color=TEXT
        ).grid(row=0, column=0, sticky="w", padx=18, pady=18)
        ctk.CTkLabel(
            frame,
            textvariable=self.resource_notice_var,
            justify="left",
            text_color=PRIMARY,
            fg_color=("#EFF6FF", "#172554"),
            corner_radius=10,
            padx=12,
            pady=8,
        ).grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 12))
        actions = ctk.CTkFrame(frame, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 18))
        self._glass_button(actions, "重新检测", self.refresh_resources, width=110).pack(
            side="left", padx=(0, 8)
        )
        self._glass_button(
            actions, "下载缺失资源", self.download_missing_resources, width=130
        ).pack(side="left", padx=(0, 8))
        self._glass_button(actions, "安装字幕环境", self.install_alignment_runtime, width=130).pack(
            side="left", padx=(0, 8)
        )
        self._glass_button(actions, "打开资源目录", self.open_runtime_dir, width=130).pack(
            side="left"
        )

    def _build_settings_page(self) -> None:
        ctk = self.ctk
        self._page_header("设置", "本地运行参数和缓存位置。")
        frame = ctk.CTkFrame(
            self.content, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER
        )
        frame.grid(row=2, column=0, sticky="ew")
        ctk.CTkLabel(frame, textvariable=self.settings_var, justify="left", text_color=TEXT).grid(
            row=0, column=0, sticky="w", padx=18, pady=18
        )
        ctk.CTkLabel(
            frame,
            text=(
                f"并发任务数: {_local_worker_count()}  |  "
                "可用环境变量 INKFORGE_LOCAL_SUBTITLE_WORKERS 调整"
            ),
            text_color=MUTED,
        ).grid(row=1, column=0, sticky="w", padx=18, pady=(0, 18))

    def _field_label(self, parent, text: str):
        return self.ctk.CTkLabel(
            parent, text=text, text_color=MUTED, font=self.ctk.CTkFont(size=12)
        )

    def _glass_button(
        self, parent, text: str, command, *, width: int | None = None, height: int = 34
    ):
        return self.ctk.CTkButton(
            parent,
            text=text,
            width=width or 100,
            height=height,
            fg_color=("#FFFFFF", "#1F2937"),
            hover_color=("#EAF2FF", "#2D3A52"),
            border_width=1,
            border_color=("#BFDBFE", "#3B82F6"),
            text_color=PRIMARY,
            corner_radius=10,
            command=command,
        )

    def _path_row(self, parent, row: int, label: str, variable, command) -> None:
        ctk = self.ctk
        ctk.CTkLabel(parent, text=label, text_color=TEXT).grid(
            row=row, column=0, sticky="w", padx=(18, 10), pady=7
        )
        ctk.CTkEntry(parent, textvariable=variable, height=34, border_color=BORDER).grid(
            row=row, column=1, sticky="ew", padx=8, pady=7
        )
        self._glass_button(parent, "选择", command, width=82).grid(
            row=row, column=2, sticky="e", padx=(8, 18), pady=7
        )

    def pick_audio(self) -> None:
        path = filedialog.askopenfilename(
            filetypes=[("Audio", "*.mp3 *.wav *.m4a"), ("All", "*.*")]
        )
        if path:
            self.audio_var.set(path)
            if self.basename_var.get() == "subtitle":
                self.basename_var.set(Path(path).stem)

    def pick_text(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Text", "*.txt *.docx"), ("All", "*.*")])
        if path:
            self.text_var.set(path)

    def pick_output_dir(self) -> None:
        path = filedialog.askdirectory()
        if path:
            self.output_var.set(path)

    def refresh_resources(self) -> None:
        if self._refresh_in_flight:
            self._set_resource_notice("正在检测资源，请稍候...")
            return
        self._refresh_in_flight = True
        if not self._has_active_jobs():
            self.status_var.set("正在检测资源")
        self.resource_status_var.set("正在检测资源...")
        self._set_resource_notice("正在检测资源...")
        import threading

        threading.Thread(target=self._refresh_resources_thread, daemon=True).start()

    def _refresh_resources_thread(self) -> None:
        try:
            statuses = self.manager.scan()
            cache_size = format_bytes(self.manager.cache_size_bytes())
            gpu = self.gpu_detector.detect()
            self.root.after(
                0, self._apply_resource_status, statuses, cache_size, gpu.available, gpu.message
            )
        finally:
            self.root.after(0, self._finish_resource_refresh)

    def _apply_resource_status(
        self, statuses, cache_size: str, cuda_ok: bool, cuda_msg: str
    ) -> None:
        resource_text = (
            "资源状态：\n"
            + summarize_statuses(statuses.values())
            + "\n\n"
            + f"GPU：{'可用' if cuda_ok else '不可用'} | {cuda_msg}\n"
            + f"资源缓存目录：{self.manager.runtime_dir}\n"
            + f"缓存占用：{cache_size}"
        )
        settings_text = (
            f"GPU: {'可用' if cuda_ok else '不可用'} | {cuda_msg}\n"
            f"资源缓存: {self.manager.runtime_dir}\n"
            f"缓存占用: {cache_size}"
        )
        self.resource_status_var.set(resource_text)
        self.settings_var.set(settings_text)
        self._set_resource_notice(
            f"资源检测完成。GPU：{'可用' if cuda_ok else '不可用'} | {cuda_msg}"
        )
        if not self._has_active_jobs():
            self.status_var.set("资源检测完成")

    def _finish_resource_refresh(self) -> None:
        self._refresh_in_flight = False

    def download_missing_resources(self) -> None:
        import threading

        self._set_resource_notice("正在检查缺失的必需资源...")
        threading.Thread(
            target=self._download_resources_thread,
            args=(self.manager.missing_required(),),
            daemon=True,
        ).start()

    def install_alignment_runtime(self) -> None:
        import threading

        self._set_resource_notice("开始安装字幕运行环境，首次安装可能需要几分钟...")
        threading.Thread(target=self._install_runtime_thread, daemon=True).start()

    def _install_runtime_thread(self) -> None:
        try:
            python_path = self.manager.install_alignment_runtime(
                progress=lambda message: self.root.after(0, self._set_resource_notice, message)
            )
            self.root.after(0, self._set_resource_notice, f"字幕运行环境已安装: {python_path}")
        except Exception as exc:  # pragma: no cover - UI error path
            self.root.after(0, self._set_resource_notice, f"字幕运行环境安装失败: {exc}")
        self.root.after(0, self.refresh_resources)

    def _download_resources_thread(self, statuses) -> None:
        if not statuses:
            self.root.after(
                0,
                self._set_resource_notice,
                "必需资源已可用；如字幕运行环境未安装，请点击“安装字幕环境”，或直接开始匹配时自动安装。",
            )
            return
        for status in statuses:
            if not status.definition.url:
                self.root.after(
                    0, self._set_resource_notice, f"无法下载: {status.label} 没有配置 URL"
                )
                continue
            self.root.after(0, self._set_resource_notice, f"开始下载: {status.label}")
            try:
                self.manager.download_resource(
                    status.id,
                    progress=lambda rid, done, total: self.root.after(
                        0,
                        self._set_resource_notice,
                        f"{rid}: {format_bytes(done)} / {format_bytes(total)}",
                    ),
                )
                self.root.after(0, self._set_resource_notice, f"{status.label} 已准备完成。")
            except Exception as exc:  # pragma: no cover - UI error path
                self.root.after(0, self._set_resource_notice, f"下载失败: {status.label} | {exc}")
        self.root.after(0, self.refresh_resources)

    def start_alignment(self) -> None:
        audio = Path(self.audio_var.get())
        text = Path(self.text_var.get())
        output = Path(self.output_var.get())
        if not audio.exists():
            messagebox.showwarning(APP_TITLE, f"音频文件不存在:\n{audio}")
            return
        if not text.exists():
            messagebox.showwarning(APP_TITLE, f"文稿文件不存在:\n{text}")
            return
        output.mkdir(parents=True, exist_ok=True)
        config = AlignmentJobConfig(
            audio_path=audio,
            text_path=text,
            output_dir=output,
            output_basename=self.basename_var.get(),
            language=LANGUAGE_OPTIONS.get(self.language_var.get(), "auto"),
            model_profile=PROFILE_OPTIONS.get(self.profile_var.get(), "balanced"),
        )
        job = self.job_manager.submit(config)
        self._progress_seen_counts[job.id] = 0
        job.future.add_done_callback(
            lambda future, job_id=job.id: self.root.after(0, self._finish_job, job_id, future)
        )
        self.status_var.set(f"已提交 {job.id}")
        self.progress_var.set(0.08)
        self._refresh_jobs_summary()
        self._log(f"任务已提交: {job.id} | {audio.name} + {text.name}")
        self._append_job_line(f"{job.id} | preparing | {config.output_basename}")

    def _run_prepared_alignment(self, config: AlignmentJobConfig, *, writer: JsonlProgressWriter):
        writer.emit("running", 3, "准备字幕资源", stage="prepare")
        prepare_alignment_environment(
            self.manager,
            require_runtime_python=getattr(sys, "frozen", False),
            progress=lambda message: writer.emit("running", 8, message, stage="prepare"),
        )
        return run_alignment_job(config, writer=writer)

    def _finish_job(self, job_id, future) -> None:
        try:
            result = future.result()
        except Exception as exc:
            self.status_var.set(f"{job_id} 失败")
            self.progress_var.set(0)
            self._log(f"{job_id}: failed: {exc}")
            self._append_job_line(f"{job_id} | failed | {exc}")
            self._refresh_jobs_summary()
            return
        self.status_var.set(result.message)
        self.progress_var.set(1.0 if result.status == "completed" else 0.0)
        self._log(f"{job_id}: {result.status}: {result.message}")
        self._append_job_line(f"{job_id} | {result.status} | {result.srt_path.name}")
        if result.status == "completed":
            self._log(f"SRT: {result.srt_path}")
        self._refresh_jobs_summary()
        self.refresh_resources()

    def _refresh_jobs_summary(self) -> None:
        self.jobs_var.set(self.job_manager.summary())

    def _has_active_jobs(self) -> bool:
        return any(not job.future.done() for job in self.job_manager.list_jobs())

    def open_output_dir(self) -> None:
        path = Path(self.output_var.get())
        path.mkdir(parents=True, exist_ok=True)
        open_path(path)

    def open_runtime_dir(self) -> None:
        self.manager.runtime_dir.mkdir(parents=True, exist_ok=True)
        open_path(self.manager.runtime_dir)

    def open_output_file(self, suffix: str) -> None:
        name = self.basename_var.get().strip() or "subtitle"
        path = Path(self.output_var.get()) / f"{name}{suffix}"
        if not path.exists():
            messagebox.showwarning(APP_TITLE, f"文件不存在:\n{path}")
            return
        open_path(path)

    def _append_job_line(self, message: str) -> None:
        self._job_lines.append(message)
        self._job_lines = self._job_lines[-200:]
        if self.jobs_box is None:
            return
        self.jobs_box.insert("end", message + "\n")
        self.jobs_box.see("end")

    def _set_resource_notice(self, message: str) -> None:
        self.resource_notice_var.set(message)
        self._log(message)

    def _log(self, message: str) -> None:
        self._log_lines.append(message)
        self._log_lines = self._log_lines[-600:]
        if self.log_box is None:
            return
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")

    def _render_activity_buffers(self) -> None:
        if self.jobs_box is not None:
            self.jobs_box.delete("1.0", "end")
            for line in self._job_lines[-200:]:
                self.jobs_box.insert("end", line + "\n")
            self.jobs_box.see("end")
        if self.log_box is not None:
            self.log_box.delete("1.0", "end")
            for line in self._log_lines[-600:]:
                self.log_box.insert("end", line + "\n")
            self.log_box.see("end")

    def _schedule_progress_poll(self) -> None:
        if self._progress_poll_started:
            return
        self._progress_poll_started = True
        self.root.after(800, self._poll_job_progress)

    def _poll_job_progress(self) -> None:
        try:
            for job in self.job_manager.list_jobs():
                events = read_progress_events(job.progress_path)
                seen = self._progress_seen_counts.get(job.id, 0)
                if len(events) <= seen:
                    continue
                for event in events[seen:]:
                    self._apply_progress_event(job.id, event)
                self._progress_seen_counts[job.id] = len(events)
            self._refresh_jobs_summary()
        finally:
            self.root.after(1000, self._poll_job_progress)

    def _apply_progress_event(self, job_id: str, event: dict) -> None:
        message = str(event.get("message", "") or "")
        stage = str(event.get("stage", "") or "")
        status = str(event.get("status", "") or "")
        progress = event.get("progress")
        if isinstance(progress, int | float):
            self.progress_var.set(max(0.0, min(1.0, float(progress) / 100.0)))

        worker_percent = progress_percent_from_worker_message(message)
        if worker_percent is not None and status != "completed":
            self.progress_var.set(
                max(float(self.progress_var.get()), 0.20 + worker_percent * 0.0065)
            )
            self.status_var.set(f"{job_id}: {message[:96]}")
            return

        if message:
            self.status_var.set(f"{job_id}: {message[:96]}")
            if stage != "worker_output" or message.startswith(
                ("OK:", "source=", "Traceback", "ValueError", "RuntimeError")
            ):
                self._log(f"{job_id}: {message}")


def open_path(path: Path) -> None:
    if os.name == "nt":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _local_worker_count() -> int:
    try:
        return max(1, int(os.getenv("INKFORGE_LOCAL_SUBTITLE_WORKERS", "2")))
    except ValueError:
        return 2
