import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from urllib.parse import unquote, urlparse

from google import genai
from google.genai import types
from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps
from tkinterdnd2 import DND_FILES, TkinterDnD

SUPPORTED_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}
PROMPT = (
    "Remove the entire background from this photo and isolate only the main "
    "subject onto a transparent background. Keep crisp edges and fine detail "
    "suitable for laser engraving."
)
DPI = 300
OUTPUT_DIR = Path.cwd() / "engrave_ready"

# Avoid stalled IPv6 routes on networks with partial IPv6 support
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    results = _orig_getaddrinfo(*args, **kwargs)
    ipv4 = [r for r in results if r[0] == socket.AF_INET]
    return ipv4 or results


socket.getaddrinfo = _ipv4_getaddrinfo


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def parse_dropped_paths(tk_root: tk.Tk, raw_data: str) -> list[Path]:
    try:
        items = list(tk_root.tk.splitlist(raw_data))
    except tk.TclError:
        items = [a or b for a, b in re.findall(r"\{([^}]+)\}|(\S+)", raw_data)]

    paths: list[Path] = []
    for item in items:
        cleaned = str(item).strip().strip("{}")
        if not cleaned:
            continue
        if cleaned.startswith("file://"):
            cleaned = unquote(urlparse(cleaned).path)
            if sys.platform == "win32" and re.match(r"^/[A-Za-z]:", cleaned):
                cleaned = cleaned[1:]
        paths.append(Path(cleaned).expanduser())
    return paths


def encode_resized(photo: Path, max_dim: int = 1600) -> tuple[str, str]:
    with Image.open(photo) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("utf-8"), "image/jpeg"


def trim_near_white(gray: Image.Image, threshold: int = 245, pad_px: int = 8) -> Image.Image:
    mask = gray.point(lambda px: 255 if px < threshold else 0)
    bbox = mask.getbbox()
    if not bbox:
        return gray
    left = max(0, bbox[0] - pad_px)
    top = max(0, bbox[1] - pad_px)
    right = min(gray.width, bbox[2] + pad_px)
    bottom = min(gray.height, bbox[3] + pad_px)
    return gray.crop((left, top, right, bottom))


def apply_gamma(gray: Image.Image, gamma: float) -> Image.Image:
    if abs(gamma - 1.0) < 0.01:
        return gray
    inv = 1.0 / gamma
    lut = [min(255, max(0, round(((i / 255.0) ** inv) * 255.0))) for i in range(256)]
    return gray.point(lut)


def build_engrave_image(raw_bytes: bytes, opts: dict) -> Image.Image:
    src = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGBA")
    white_bg = Image.new("RGBA", src.size, (255, 255, 255, 255))
    gray = Image.alpha_composite(white_bg, src).convert("L")

    white_clip = int(opts["white_clip"])
    if white_clip < 255:
        denom = max(1, white_clip)
        gray = gray.point(lambda px: 255 if px >= white_clip else round((px / denom) * 255))

    if opts["auto_trim"]:
        gray = trim_near_white(gray, threshold=min(250, white_clip))

    canvas_px = round((opts["size_mm"] / 25.4) * DPI)
    fitted = ImageOps.contain(gray, (canvas_px, canvas_px), method=Image.Resampling.LANCZOS)
    canvas = Image.new("L", (canvas_px, canvas_px), 255)
    canvas.paste(fitted, ((canvas_px - fitted.width) // 2, (canvas_px - fitted.height) // 2))

    if opts["sharpen"] > 0:
        percent = round(opts["sharpen"] * 100)
        canvas = canvas.filter(ImageFilter.UnsharpMask(radius=1.2, percent=percent, threshold=3))

    canvas = apply_gamma(canvas, opts["gamma"])
    canvas = ImageEnhance.Contrast(canvas).enhance(opts["contrast"])

    bg_mask = canvas.point(lambda px: 0 if px >= 252 else 255)

    if opts["dark"]:
        canvas = ImageOps.invert(canvas)

    if opts["dither"]:
        out_l = canvas.convert("1", dither=Image.Dither.FLOYDSTEINBERG).convert("L")
    else:
        out_l = canvas

    if opts["transparent_bg"]:
        if opts["dither"]:
            burn_alpha = (
                out_l.point(lambda px: 255 if px > 0 else 0)
                if opts["dark"]
                else out_l.point(lambda px: 255 if px < 255 else 0)
            )
            alpha = ImageChops.multiply(bg_mask, burn_alpha)
        else:
            alpha = bg_mask
        return Image.merge("RGBA", (out_l, out_l, out_l, alpha))

    if opts["dither"]:
        return out_l.convert("1")
    return out_l


def process_one(client: genai.Client | None, photo: Path, opts: dict) -> bool:
    if opts["skip_ai"]:
        raw_bytes = photo.read_bytes()
    else:
        image_b64, mime_type = encode_resized(photo)
        interaction = client.interactions.create(
            model="gemini-nano-banana-3",
            input=[
                {"type": "image", "mime_type": mime_type, "data": image_b64},
                {"type": "text", "text": PROMPT},
            ],
        )
        if not interaction.output_image or not interaction.output_image.data:
            return False
        raw_bytes = base64.b64decode(interaction.output_image.data)

    final_img = build_engrave_image(raw_bytes, opts)
    mode_tag = "dark" if opts["dark"] else "light"
    alpha_tag = "_alpha" if opts["transparent_bg"] else ""
    out_path = OUTPUT_DIR / f"{photo.stem}_{mode_tag}{alpha_tag}_engrave.png"
    final_img.save(out_path, format="PNG", dpi=(DPI, DPI))
    return True


class LaserPrepGUI(TkinterDnD.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Laser Engrave Prep")
        self.geometry("600x650")
        self.minsize(540, 600)

        self.files: list[Path] = []
        self.dark_var = tk.BooleanVar(value=False)
        self.dither_var = tk.BooleanVar(value=True)
        self.skip_ai_var = tk.BooleanVar(value=True)
        self.transparent_var = tk.BooleanVar(value=False)
        self.trim_var = tk.BooleanVar(value=True)

        self.size_var = tk.StringVar(value="100")
        self.contrast_var = tk.StringVar(value="1.35")
        self.sharpen_var = tk.StringVar(value="1.2")
        self.gamma_var = tk.StringVar(value="1.0")
        self.white_clip_var = tk.StringVar(value="242")

        self._build_ui()
        self._register_drop_targets(self, self.drop_label, self.file_list)

    def _build_ui(self) -> None:
        drop_frame = tk.LabelFrame(self, text="1. Drop Photos Anywhere on This Window")
        drop_frame.pack(fill="both", expand=True, padx=12, pady=(12, 6))

        self.drop_label = tk.Label(
            drop_frame,
            text="Drag & drop JPG, PNG, WEBP, or HEIC photos (or a folder)\n"
            "or click 'Add Photos…' below",
            relief="groove",
            bd=2,
            height=4,
            bg="#f4f6f8",
            fg="#222222",
        )
        self.drop_label.pack(fill="x", padx=10, pady=(8, 6))

        self.file_list = tk.Listbox(drop_frame, height=6, selectmode="extended")
        self.file_list.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        btn_row = tk.Frame(drop_frame)
        btn_row.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Button(btn_row, text="Add Photos…", command=self._pick_files).pack(side="left")
        ttk.Button(btn_row, text="Clear List", command=self._clear_files).pack(side="left", padx=8)
        ttk.Button(btn_row, text="Open Output Folder", command=lambda: open_folder(OUTPUT_DIR)).pack(side="right")

        opts = tk.LabelFrame(self, text="2. Engraving Options")
        opts.pack(fill="x", padx=12, pady=6)

        checks = [
            ("Dark material (invert for slate / anodized metal)", self.dark_var),
            ("Bake Floyd-Steinberg dithering (use Pass-Through in laser software)", self.dither_var),
            ("Transparent background (RGBA PNG, no solid background box)", self.transparent_var),
            ("Auto-trim empty outer margin before scaling to canvas", self.trim_var),
            ("Skip Gemini (instant local prep for white/clean backgrounds)", self.skip_ai_var),
        ]
        for row_idx, (label, var) in enumerate(checks):
            ttk.Checkbutton(opts, text=label, variable=var).grid(
                row=row_idx, column=0, columnspan=4, sticky="w", padx=10, pady=3
            )

        fields = tk.Frame(opts)
        fields.grid(row=len(checks), column=0, columnspan=4, sticky="w", padx=10, pady=(8, 10))

        num_specs = [
            ("Square size (mm):", self.size_var, 0, 0),
            ("Contrast (1.0=off):", self.contrast_var, 0, 2),
            ("Sharpen (0=off):", self.sharpen_var, 1, 0),
            ("Gamma (1.0=neutral):", self.gamma_var, 1, 2),
            ("White clip (0-255):", self.white_clip_var, 2, 0),
        ]
        for label, var, r, c in num_specs:
            ttk.Label(fields, text=label).grid(row=r, column=c, sticky="w", padx=(0, 6), pady=3)
            ttk.Entry(fields, textvariable=var, width=7).grid(
                row=r, column=c + 1, sticky="w", padx=(0, 18), pady=3
            )

        action_row = tk.Frame(self)
        action_row.pack(fill="x", padx=12, pady=(6, 12))

        self.run_btn = ttk.Button(action_row, text="Process Photos", command=self._start_processing)
        self.run_btn.pack(side="left")

        self.status_var = tk.StringVar(value="Ready.")
        ttk.Label(action_row, textvariable=self.status_var).pack(side="left", padx=12)

    def _register_drop_targets(self, *widgets: tk.Misc) -> None:
        for widget in widgets:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop)

    def _add_paths(self, paths: list[Path]) -> None:
        expanded: list[Path] = []
        for p in paths:
            if p.is_dir():
                expanded.extend(sorted(child for child in p.iterdir() if child.is_file()))
            else:
                expanded.append(p)

        existing = set(self.files)
        added = 0
        skipped = 0
        for p in expanded:
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                if p not in existing:
                    self.files.append(p)
                    self.file_list.insert(tk.END, p.name)
                    existing.add(p)
                    added += 1
            else:
                skipped += 1

        if added:
            self.status_var.set(f"{len(self.files)} photo(s) queued.")
        elif skipped:
            self.status_var.set("No supported image files found (.jpg, .png, .webp, .heic).")

    def _on_drop(self, event: tk.Event) -> str:
        self._add_paths(parse_dropped_paths(self, event.data))
        return event.action

    def _pick_files(self) -> None:
        downloads = Path.home() / "Downloads"
        dialog_kwargs: dict = {
            "title": "Select photos for laser engraving",
            "initialdir": str(downloads if downloads.exists() else Path.home()),
        }
        if sys.platform != "darwin":
            dialog_kwargs["filetypes"] = [
                ("Image files", "*.jpg *.jpeg *.png *.webp *.heic *.heif")
            ]
        chosen = filedialog.askopenfilenames(**dialog_kwargs)
        if chosen:
            self._add_paths([Path(p) for p in chosen])

    def _clear_files(self) -> None:
        self.files.clear()
        self.file_list.delete(0, tk.END)
        self.status_var.set("Ready.")

    def _read_options(self) -> dict:
        size_mm = float(self.size_var.get())
        contrast = float(self.contrast_var.get())
        sharpen = float(self.sharpen_var.get())
        gamma = float(self.gamma_var.get())
        white_clip = int(self.white_clip_var.get())
        if size_mm <= 0 or contrast <= 0 or sharpen < 0 or gamma <= 0 or not (0 <= white_clip <= 255):
            raise ValueError
        return {
            "size_mm": size_mm,
            "contrast": contrast,
            "sharpen": sharpen,
            "gamma": gamma,
            "white_clip": white_clip,
            "dark": self.dark_var.get(),
            "dither": self.dither_var.get(),
            "transparent_bg": self.transparent_var.get(),
            "auto_trim": self.trim_var.get(),
            "skip_ai": self.skip_ai_var.get(),
        }

    def _start_processing(self) -> None:
        if not self.files:
            messagebox.showinfo("No photos", "Drop or add at least one photo first.")
            return
        try:
            opts = self._read_options()
        except ValueError:
            messagebox.showerror(
                "Invalid option",
                "Check numeric values: size/contrast/gamma > 0, sharpen >= 0, white clip 0–255.",
            )
            return

        if not opts["skip_ai"] and not os.environ.get("GEMINI_API_KEY"):
            messagebox.showerror(
                "Missing API key",
                "Set GEMINI_API_KEY in your environment, or check 'Skip Gemini' for local prep.",
            )
            return

        self.run_btn.config(state="disabled")
        self.status_var.set(f"Processing 0/{len(self.files)} photo(s)…")
        worker = threading.Thread(
            target=self._process_worker,
            args=(list(self.files), opts),
            daemon=True,
        )
        worker.start()

    def _process_worker(self, photos: list[Path], opts: dict) -> None:
        try:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            client = (
                None
                if opts["skip_ai"]
                else genai.Client(
                    http_options=types.HttpOptions(
                        api_version="v1beta",
                        timeout=45_000,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    )
                )
            )
            saved = 0
            done = 0

            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(process_one, client, p, opts) for p in photos]
                for fut in as_completed(futures):
                    done += 1
                    if fut.result():
                        saved += 1
                    self.after(0, self.status_var.set, f"Finished {done}/{len(photos)} photo(s)…")

            self.after(
                0,
                self._finish,
                f"Done — saved {saved}/{len(photos)} file(s) to {OUTPUT_DIR.name}/",
            )
        except Exception as exc:
            self.after(0, self._finish, f"Error: {exc}")

    def _finish(self, message: str) -> None:
        self.status_var.set(message)
        self.run_btn.config(state="normal")


if __name__ == "__main__":
    app = LaserPrepGUI()
    app.mainloop()
