import io
import os
import re
import threading
import tkinter as tk
from collections import OrderedDict
from dataclasses import dataclass
from tkinter import filedialog, messagebox
from typing import Callable

import customtkinter as ctk
from pypdf import PdfReader, PdfWriter

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover - optional dependency at runtime
    fitz = None

try:
    from PIL import Image
except Exception:  # pragma: no cover - optional dependency at runtime
    Image = None


@dataclass(frozen=True)
class PageRange:
    start: int  # 1-based, inclusive
    end: int  # 1-based, inclusive

    def normalized(self) -> "PageRange":
        if self.start <= self.end:
            return self
        return PageRange(self.end, self.start)


_RANGE_SPLIT_RE = re.compile(r"[,\uFF0C;\n]+")


def parse_page_ranges(raw: str) -> list[PageRange]:
    """
    Parse a page range string like: '1-3,5,8-10' (1-based).
    Returns a list of PageRange objects in the user-provided order.
    """
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Please enter page ranges, e.g.: 1-3,5,8-10")

    parts = [p.strip() for p in _RANGE_SPLIT_RE.split(raw) if p.strip()]
    if not parts:
        raise ValueError("Please enter page ranges, e.g.: 1-3,5,8-10")

    ranges: list[PageRange] = []
    for part in parts:
        part = part.replace(" ", "")
        if "-" in part:
            a, b = part.split("-", 1)
            if not a or not b:
                raise ValueError(f"Invalid range segment: {part}")
            try:
                start = int(a)
                end = int(b)
            except ValueError as e:
                raise ValueError(f"Invalid page number: {part}") from e
            ranges.append(PageRange(start=start, end=end).normalized())
        else:
            try:
                p = int(part)
            except ValueError as e:
                raise ValueError(f"Invalid page number: {part}") from e
            ranges.append(PageRange(start=p, end=p))

    for r in ranges:
        if r.start <= 0 or r.end <= 0:
            raise ValueError("Page numbers must start from 1")
        if r.start > r.end:
            raise ValueError("Invalid page range (start must be <= end)")

    return ranges


def iter_ranges_by_chunk(total_pages: int, chunk_size: int) -> list[PageRange]:
    if chunk_size <= 0:
        raise ValueError("Pages per file must be a positive integer")
    if total_pages <= 0:
        raise ValueError("PDF has no pages")

    ranges: list[PageRange] = []
    start = 1
    while start <= total_pages:
        end = min(total_pages, start + chunk_size - 1)
        ranges.append(PageRange(start=start, end=end))
        start = end + 1
    return ranges


def write_range_to_pdf(reader: PdfReader, out_path: str, r: PageRange) -> None:
    writer = PdfWriter()
    for idx in range(r.start - 1, r.end):  # 1-based -> 0-based
        writer.add_page(reader.pages[idx])
    with open(out_path, "wb") as f:
        writer.write(f)


def write_selected_pages_to_single_pdf(reader: PdfReader, out_path: str, page_indexes: list[int]) -> None:
    """
    page_indexes: 0-based page indexes, output in the order provided
    """
    writer = PdfWriter()
    for idx in page_indexes:
        writer.add_page(reader.pages[idx])
    with open(out_path, "wb") as f:
        writer.write(f)


def format_output_filename(base_name: str, r: PageRange) -> str:
    if r.start == r.end:
        return f"{base_name}_{r.start:03d}.pdf"
    return f"{base_name}_{r.start:03d}-{r.end:03d}.pdf"


class ScrollableFrame(ctk.CTkFrame):
    """
    A scrollable container (Canvas + interior Frame) that works well with CustomTkinter widgets.
    """

    def __init__(self, master: tk.Widget, *args, **kwargs) -> None:
        super().__init__(master, *args, **kwargs)

        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0)
        self.v_scroll = ctk.CTkScrollbar(self, orientation="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.v_scroll.set)

        self.interior = ctk.CTkFrame(self.canvas, fg_color="transparent")
        self._interior_window = self.canvas.create_window((0, 0), window=self.interior, anchor="nw")

        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.v_scroll.grid(row=0, column=1, sticky="ns")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.interior.bind("<Configure>", self._on_interior_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)

        # Mouse wheel support (Windows)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.interior.bind("<MouseWheel>", self._on_mousewheel)

    def _on_interior_configure(self, _event: tk.Event) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event: tk.Event) -> None:
        # keep interior width matched to canvas width
        self.canvas.itemconfigure(self._interior_window, width=event.width)

    def _on_mousewheel(self, event: tk.Event) -> None:
        delta = int(-1 * (event.delta / 120))
        self.canvas.yview_scroll(delta, "units")


class PagePreviewWindow(ctk.CTkToplevel):
    """
    Shows per-page thumbnails with lazy loading as the user scrolls.
    User can select pages and export them into a single PDF.
    """

    def __init__(
        self,
        parent: "PdfSplitterApp",
        input_pdf: str,
        output_dir_getter: Callable[[], str],
        on_status: Callable[[str], None],
    ) -> None:
        super().__init__(parent)

        if fitz is None:
            raise RuntimeError("PyMuPDF (fitz) is not installed. Please install pymupdf.")
        if Image is None:
            raise RuntimeError("Pillow is not installed. Please install pillow.")

        self.parent = parent
        self.input_pdf = input_pdf
        self.output_dir_getter = output_dir_getter
        self.on_status = on_status

        self.title("Page Preview")
        self.geometry("780x680")
        self.minsize(680, 520)

        self._doc = fitz.open(self.input_pdf)
        self._total_pages = self._doc.page_count

        # Selection state (0-based indexes)
        self._selected: set[int] = set()

        # Rendering state
        self._thumb_target_width = 200
        self._cache_limit = 50
        self._thumb_cache: "OrderedDict[int, ctk.CTkImage]" = OrderedDict()
        self._render_inflight: set[int] = set()
        self._render_semaphore = threading.Semaphore(2)
        self._lazy_after_id: str | None = None

        # Per-row widget refs
        self._rows: list[ctk.CTkFrame] = []
        self._thumb_labels: list[ctk.CTkLabel] = []
        self._check_vars: list[tk.IntVar] = []

        self._build_ui()
        self._populate_rows()
        self._bind_scroll_events()

        self.after(80, self._schedule_lazy_load)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        pad = 12
        container = ctk.CTkFrame(self)
        container.pack(fill="both", expand=True, padx=pad, pady=pad)

        header = ctk.CTkFrame(container, fg_color="transparent")
        header.pack(fill="x", pady=(0, 10))

        self._pages_label = ctk.CTkLabel(header, text=f"Pages: {self._total_pages}")
        self._pages_label.pack(side="left")

        self.selected_label_var = tk.StringVar(value="Selected: 0")
        self._selected_label = ctk.CTkLabel(header, textvariable=self.selected_label_var)
        self._selected_label.pack(side="left", padx=(12, 0))

        btns = ctk.CTkFrame(container, fg_color="transparent")
        btns.pack(fill="x", pady=(0, 10))

        ctk.CTkButton(btns, text="Select All", command=self._select_all, width=120).pack(side="left")
        ctk.CTkButton(btns, text="Clear", command=self._clear_selection, width=120).pack(
            side="left", padx=(10, 0)
        )
        ctk.CTkButton(btns, text="Export Selected to Single PDF", command=self._export_selected).pack(
            side="right"
        )

        self.scroll = ScrollableFrame(container)
        self.scroll.pack(fill="both", expand=True)

        hint = ctk.CTkLabel(
            container,
            text="Tip: Thumbnails are loaded only when visible (lazy loading). Scroll to load more.",
            anchor="w",
        )
        hint.pack(fill="x", pady=(10, 0))

    def _toggle_page(self, page_index: int) -> str:
        v = self._check_vars[page_index]
        v.set(0 if v.get() == 1 else 1)
        self._on_toggle(page_index)
        return "break"

    def _populate_rows(self) -> None:
        for i in range(self._total_pages):
            row = ctk.CTkFrame(self.scroll.interior)
            row.grid(row=i, column=0, sticky="ew", padx=8, pady=6)
            row.grid_columnconfigure(2, weight=1)

            var = tk.IntVar(value=0)
            chk = ctk.CTkCheckBox(
                row,
                text=f"Page {i + 1}",
                variable=var,
                onvalue=1,
                offvalue=0,
                command=lambda idx=i: self._on_toggle(idx),
            )
            chk.grid(row=0, column=0, sticky="w", padx=(10, 0), pady=10)

            thumb = ctk.CTkLabel(row, text="(thumbnail not loaded yet)", width=220, anchor="w")
            thumb.grid(row=0, column=1, sticky="w", padx=(14, 14))

            meta = ctk.CTkLabel(row, text="", anchor="w", text_color=("gray30", "gray70"))
            meta.grid(row=0, column=2, sticky="w", padx=(0, 10))

            # Click-to-toggle selection
            row.bind("<Button-1>", lambda _e, idx=i: self._toggle_page(idx))
            thumb.bind("<Button-1>", lambda _e, idx=i: self._toggle_page(idx))
            meta.bind("<Button-1>", lambda _e, idx=i: self._toggle_page(idx))

            self._rows.append(row)
            self._thumb_labels.append(thumb)
            self._check_vars.append(var)

        self.scroll.interior.grid_columnconfigure(0, weight=1)

    def _bind_scroll_events(self) -> None:
        self.scroll.canvas.configure(yscrollcommand=self._on_canvas_yview)
        self.scroll.canvas.bind("<Configure>", lambda _e: self._schedule_lazy_load())
        self.scroll.canvas.bind("<MouseWheel>", lambda _e: self._schedule_lazy_load())
        self.scroll.interior.bind("<MouseWheel>", lambda _e: self._schedule_lazy_load())

    def _on_canvas_yview(self, first: str, last: str) -> None:
        self.scroll.v_scroll.set(first, last)
        self._schedule_lazy_load()

    def _schedule_lazy_load(self) -> None:
        if self._lazy_after_id is not None:
            try:
                self.after_cancel(self._lazy_after_id)
            except Exception:
                pass
        self._lazy_after_id = self.after(80, self._lazy_load_visible)

    def _lazy_load_visible(self) -> None:
        self._lazy_after_id = None
        if not self.winfo_exists():
            return

        canvas = self.scroll.canvas
        top = canvas.canvasy(0)
        bottom = top + canvas.winfo_height()
        buffer_px = 500

        visible: list[int] = []
        for i, row in enumerate(self._rows):
            if not row.winfo_ismapped():
                continue
            y = row.winfo_y()
            h = max(1, row.winfo_height())
            if (y + h) >= (top - buffer_px) and y <= (bottom + buffer_px):
                visible.append(i)

        for idx in visible:
            self._ensure_thumbnail(idx)

        self._release_cache(keep=set(visible))

    def _ensure_thumbnail(self, page_index: int) -> None:
        if page_index in self._thumb_cache:
            img = self._thumb_cache.pop(page_index)
            self._thumb_cache[page_index] = img
            return
        if page_index in self._render_inflight:
            return

        self._render_inflight.add(page_index)
        threading.Thread(target=self._render_thumbnail_worker, args=(page_index,), daemon=True).start()

    def _render_thumbnail_worker(self, page_index: int) -> None:
        acquired = self._render_semaphore.acquire(timeout=30)
        if not acquired:
            self._render_inflight.discard(page_index)
            return

        try:
            page = self._doc.load_page(page_index)
            rect = page.rect
            scale = max(0.1, self._thumb_target_width / max(1.0, rect.width))
            mat = fitz.Matrix(scale, scale)
            pix = page.get_pixmap(matrix=mat, alpha=False)

            png_bytes = pix.tobytes("png")
            pil = Image.open(io.BytesIO(png_bytes))

            # Use rendered size for CTkImage
            ctk_img = ctk.CTkImage(light_image=pil, dark_image=pil, size=(pix.width, pix.height))

            def apply_img() -> None:
                if not self.winfo_exists():
                    return

                self._thumb_cache[page_index] = ctk_img
                self._trim_cache()

                lbl = self._thumb_labels[page_index]
                lbl.configure(image=ctk_img, text="")
                lbl.image = ctk_img  # keep ref

            self.after(0, apply_img)
        except Exception:
            def show_err() -> None:
                if not self.winfo_exists():
                    return
                self._thumb_labels[page_index].configure(text="(failed to render thumbnail)", image=None)

            self.after(0, show_err)
        finally:
            self._render_inflight.discard(page_index)
            try:
                self._render_semaphore.release()
            except Exception:
                pass

    def _trim_cache(self) -> None:
        while len(self._thumb_cache) > self._cache_limit:
            old_idx, _old_img = self._thumb_cache.popitem(last=False)
            try:
                lbl = self._thumb_labels[old_idx]
                lbl.configure(image=None, text="(thumbnail not loaded yet)")
                lbl.image = None
            except Exception:
                pass

    def _release_cache(self, keep: set[int]) -> None:
        if len(self._thumb_cache) <= self._cache_limit:
            return
        to_drop = [idx for idx in list(self._thumb_cache.keys()) if idx not in keep]
        for idx in to_drop:
            if len(self._thumb_cache) <= self._cache_limit:
                break
            try:
                self._thumb_cache.pop(idx, None)
                lbl = self._thumb_labels[idx]
                lbl.configure(image=None, text="(thumbnail not loaded yet)")
                lbl.image = None
            except Exception:
                pass

    def _on_toggle(self, page_index: int) -> None:
        if self._check_vars[page_index].get() == 1:
            self._selected.add(page_index)
        else:
            self._selected.discard(page_index)
        self._update_selected_label()

    def _update_selected_label(self) -> None:
        self.selected_label_var.set(f"Selected: {len(self._selected)}")

    def _select_all(self) -> None:
        for i in range(self._total_pages):
            self._check_vars[i].set(1)
            self._selected.add(i)
        self._update_selected_label()

    def _clear_selection(self) -> None:
        for i in range(self._total_pages):
            self._check_vars[i].set(0)
        self._selected.clear()
        self._update_selected_label()

    def _export_selected(self) -> None:
        if not self._selected:
            messagebox.showinfo("Info", "No pages selected.")
            return

        output_dir = (self.output_dir_getter() or "").strip()
        if not output_dir:
            messagebox.showerror("Error", "Please select an output folder in the main window first.")
            return
        os.makedirs(output_dir, exist_ok=True)

        base_name = os.path.splitext(os.path.basename(self.input_pdf))[0]
        out_path = os.path.join(output_dir, f"{base_name}_selected.pdf")

        if os.path.exists(out_path):
            ok = messagebox.askyesno("Confirm", f"File already exists:\n{out_path}\n\nOverwrite?")
            if not ok:
                return

        page_indexes = sorted(self._selected)
        try:
            self.on_status(f"Exporting selected pages to:\n{out_path}\n")
            reader = PdfReader(self.input_pdf)
            total_pages = len(reader.pages)
            for idx in page_indexes:
                if idx < 0 or idx >= total_pages:
                    raise ValueError(f"Invalid page index: {idx + 1}")
            write_selected_pages_to_single_pdf(reader, out_path, page_indexes)
        except Exception as e:
            messagebox.showerror("Error", str(e))
            return

        messagebox.showinfo("Done", f"Export completed:\n{out_path}")

    def _on_close(self) -> None:
        try:
            self._doc.close()
        except Exception:
            pass
        self.destroy()


class PdfSplitterApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()

        self.title("Tiny PDF Parser")
        self.geometry("760x520")
        self.minsize(720, 520)

        self.input_pdf_var = tk.StringVar()
        self.output_dir_var = tk.StringVar()

        self.mode_var = tk.StringVar(value="chunk")  # chunk | ranges
        self.chunk_size_var = tk.StringVar(value="1")
        self.ranges_var = tk.StringVar(value="1-3,5,8-10")

        self.status_var = tk.StringVar(value="Ready")
        self._worker_thread: threading.Thread | None = None

        # widget refs for enable/disable
        self._controls: list[tk.Widget] = []

        self._build_ui()

    def _build_ui(self) -> None:
        pad = 14
        frm = ctk.CTkFrame(self)
        frm.pack(fill="both", expand=True, padx=pad, pady=pad)

        # Input PDF
        input_row = ctk.CTkFrame(frm, fg_color="transparent")
        input_row.pack(fill="x", pady=(0, 10))

        ctk.CTkLabel(input_row, text="Input PDF:", width=110, anchor="w").pack(side="left")
        self.input_entry = ctk.CTkEntry(input_row, textvariable=self.input_pdf_var)
        self.input_entry.pack(side="left", fill="x", expand=True, padx=(10, 10))
        self.input_btn = ctk.CTkButton(input_row, text="Browse...", width=120, command=self._pick_input_pdf)
        self.input_btn.pack(side="left")

        # Output folder
        out_row = ctk.CTkFrame(frm, fg_color="transparent")
        out_row.pack(fill="x", pady=(0, 14))

        ctk.CTkLabel(out_row, text="Output folder:", width=110, anchor="w").pack(side="left")
        self.output_entry = ctk.CTkEntry(out_row, textvariable=self.output_dir_var)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(10, 10))
        self.output_btn = ctk.CTkButton(out_row, text="Browse...", width=120, command=self._pick_output_dir)
        self.output_btn.pack(side="left")

        # Mode box
        mode_box = ctk.CTkFrame(frm)
        mode_box.pack(fill="x", pady=(0, 14))

        ctk.CTkLabel(mode_box, text="Split mode", font=ctk.CTkFont(size=14, weight="bold")).pack(
            anchor="w", padx=12, pady=(10, 6)
        )

        mode_row = ctk.CTkFrame(mode_box, fg_color="transparent")
        mode_row.pack(fill="x", padx=12, pady=(0, 10))

        self.rb_chunk = ctk.CTkRadioButton(
            mode_row,
            text="Split every N pages",
            value="chunk",
            variable=self.mode_var,
            command=self._sync_mode_state,
        )
        self.rb_chunk.pack(side="left")

        self.rb_ranges = ctk.CTkRadioButton(
            mode_row,
            text="Page ranges (e.g. 1-3,5,8-10)",
            value="ranges",
            variable=self.mode_var,
            command=self._sync_mode_state,
        )
        self.rb_ranges.pack(side="left", padx=(18, 0))

        # Chunk options
        chunk_row = ctk.CTkFrame(mode_box, fg_color="transparent")
        chunk_row.pack(fill="x", padx=12, pady=(0, 10))

        ctk.CTkLabel(chunk_row, text="Pages per file:", width=110, anchor="w").pack(side="left")
        self.chunk_entry = ctk.CTkEntry(chunk_row, textvariable=self.chunk_size_var, width=120)
        self.chunk_entry.pack(side="left", padx=(10, 10))
        ctk.CTkLabel(chunk_row, text="(e.g. 1 = split into single pages)", anchor="w").pack(side="left")

        # Ranges options
        ranges_row = ctk.CTkFrame(mode_box, fg_color="transparent")
        ranges_row.pack(fill="x", padx=12, pady=(0, 12))

        ctk.CTkLabel(ranges_row, text="Page ranges:", width=110, anchor="w").pack(side="left")
        self.ranges_entry = ctk.CTkEntry(ranges_row, textvariable=self.ranges_var)
        self.ranges_entry.pack(side="left", fill="x", expand=True, padx=(10, 0))

        # Buttons
        btn_row = ctk.CTkFrame(frm, fg_color="transparent")
        btn_row.pack(fill="x", pady=(0, 14))

        self.run_btn = ctk.CTkButton(btn_row, text="Start", width=120, command=self._on_run)
        self.run_btn.pack(side="left")

        self.preview_btn = ctk.CTkButton(
            btn_row, text="Preview & Select Pages...", command=self._open_preview
        )
        self.preview_btn.pack(side="left", padx=(10, 0))

        self.reset_btn = ctk.CTkButton(btn_row, text="Reset", width=120, command=self._on_clear)
        self.reset_btn.pack(side="left", padx=(10, 0))

        # Status
        status_box = ctk.CTkFrame(frm)
        status_box.pack(fill="both", expand=True)

        ctk.CTkLabel(status_box, text="Status", font=ctk.CTkFont(size=14, weight="bold")).pack(
            anchor="w", padx=12, pady=(10, 6)
        )

        self.status_label = ctk.CTkLabel(
            status_box,
            textvariable=self.status_var,
            justify="left",
            anchor="nw",
        )
        self.status_label.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self._controls = [
            self.input_entry,
            self.output_entry,
            self.input_btn,
            self.output_btn,
            self.rb_chunk,
            self.rb_ranges,
            self.chunk_entry,
            self.ranges_entry,
            self.run_btn,
            self.preview_btn,
            self.reset_btn,
        ]

        self._sync_mode_state()

    def _pick_input_pdf(self) -> None:
        path = filedialog.askopenfilename(
            title="Select PDF",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if path:
            self.input_pdf_var.set(path)
            if not self.output_dir_var.get().strip():
                self.output_dir_var.set(os.path.dirname(path))

    def _pick_output_dir(self) -> None:
        path = filedialog.askdirectory(title="Select output folder")
        if path:
            self.output_dir_var.set(path)

    def _sync_mode_state(self) -> None:
        mode = self.mode_var.get()
        if mode == "chunk":
            self.chunk_entry.configure(state="normal")
            self.ranges_entry.configure(state="disabled")
        else:
            self.chunk_entry.configure(state="disabled")
            self.ranges_entry.configure(state="normal")

    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        for w in self._controls:
            try:
                w.configure(state=state)
            except Exception:
                pass

        # Keep status readable
        try:
            self.status_label.configure(state="normal")
        except Exception:
            pass

        if not running:
            self._sync_mode_state()

    def _on_clear(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            messagebox.showinfo("Info", "Processing. Cannot reset right now.")
            return
        self.input_pdf_var.set("")
        self.output_dir_var.set("")
        self.chunk_size_var.set("1")
        self.ranges_var.set("1-3,5,8-10")
        self.mode_var.set("chunk")
        self.status_var.set("Ready")
        self._sync_mode_state()

    def _validate_inputs(self) -> tuple[str, str]:
        input_pdf = self.input_pdf_var.get().strip()
        output_dir = self.output_dir_var.get().strip()

        if not input_pdf:
            raise ValueError("Please select an input PDF")
        if not os.path.isfile(input_pdf):
            raise ValueError("Input PDF does not exist or path is invalid")
        if not input_pdf.lower().endswith(".pdf"):
            raise ValueError("Input file is not a .pdf")

        if not output_dir:
            raise ValueError("Please select an output folder")
        os.makedirs(output_dir, exist_ok=True)

        return input_pdf, output_dir

    def _open_preview(self) -> None:
        try:
            input_pdf = self.input_pdf_var.get().strip()
            if not input_pdf:
                raise ValueError("Please select an input PDF first.")
            if not os.path.isfile(input_pdf):
                raise ValueError("Input PDF does not exist or path is invalid")
            if fitz is None:
                raise RuntimeError("PyMuPDF (fitz) is not installed. Please install pymupdf.")
            if Image is None:
                raise RuntimeError("Pillow is not installed. Please install pillow.")
        except Exception as e:
            messagebox.showerror("Error", str(e))
            return

        try:
            PagePreviewWindow(
                parent=self,
                input_pdf=input_pdf,
                output_dir_getter=lambda: self.output_dir_var.get(),
                on_status=lambda s: self.status_var.set(s),
            )
        except Exception as e:
            messagebox.showerror("Error", str(e))

    def _on_run(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            messagebox.showinfo("Info", "Processing. Please wait.")
            return

        try:
            input_pdf, output_dir = self._validate_inputs()
            mode = self.mode_var.get()
            if mode == "chunk":
                chunk_size = int(self.chunk_size_var.get().strip())
                if chunk_size <= 0:
                    raise ValueError("Pages per file must be a positive integer")
            else:
                _ = parse_page_ranges(self.ranges_var.get())
        except Exception as e:
            messagebox.showerror("Input Error", str(e))
            return

        self._set_running(True)
        self.status_var.set("Processing...")

        self._worker_thread = threading.Thread(
            target=self._run_split_worker,
            args=(input_pdf, output_dir),
            daemon=True,
        )
        self._worker_thread.start()

    def _run_split_worker(self, input_pdf: str, output_dir: str) -> None:
        try:
            base_name = os.path.splitext(os.path.basename(input_pdf))[0]
            reader = PdfReader(input_pdf)
            total_pages = len(reader.pages)
            if total_pages <= 0:
                raise ValueError("PDF has no pages")

            mode = self.mode_var.get()
            if mode == "chunk":
                chunk_size = int(self.chunk_size_var.get().strip())
                ranges = iter_ranges_by_chunk(total_pages=total_pages, chunk_size=chunk_size)
            else:
                ranges = parse_page_ranges(self.ranges_var.get())

            for r in ranges:
                if r.end > total_pages:
                    raise ValueError(
                        f"Page range exceeds total pages: {r.start}-{r.end} (total: {total_pages})"
                    )

            self._ui_set_status(
                f"Total pages: {total_pages}\nOutput files: {len(ranges)}\nWriting output...\n"
            )

            for i, r in enumerate(ranges, start=1):
                out_name = format_output_filename(base_name, r)
                out_path = os.path.join(output_dir, out_name)

                self._ui_set_status_append(f"[{i}/{len(ranges)}] Generating: {out_name}\n")
                write_range_to_pdf(reader, out_path, r)

            self._ui_set_status_append("\nDone.")
            self._ui_done_success()
        except Exception as e:
            self._ui_done_error(str(e))

    def _ui_set_status(self, text: str) -> None:
        self.after(0, lambda: self.status_var.set(text))

    def _ui_set_status_append(self, text: str) -> None:
        def append() -> None:
            current = self.status_var.get()
            self.status_var.set(current + text)

        self.after(0, append)

    def _ui_done_success(self) -> None:
        def done() -> None:
            self._set_running(False)
            messagebox.showinfo("Done", "PDF splitting completed.")

        self.after(0, done)

    def _ui_done_error(self, message: str) -> None:
        def done() -> None:
            self._set_running(False)
            messagebox.showerror("Error", message)

        self.after(0, done)


def main() -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")

    app = PdfSplitterApp()
    app.mainloop()


if __name__ == "__main__":
    main()