# Laser Engrave Prep

Cross-platform desktop GUI (Windows & macOS) that batch-prepares images for diode laser engravers (LightBurn, Rayforge, LaserGRBL) at 300 DPI.

## Features
- Drag-and-drop batch queue (JPG, PNG, WEBP, HEIC, or folders)
- Optional Gemini background removal (or instant local prep with **Skip Gemini**)
- Auto-trim empty outer margins before scaling to target square mm size
- White-point clipping, contrast, unsharp mask sharpening, and gamma controls
- Dark material inversion (slate, anodized metal)
- Optional RGBA transparent background PNG export
- Baked 1-bit Floyd-Steinberg dithering (use **Pass-Through** in laser software)

## Quick Start

### Windows
Install Python 3.10+ (with Tcl/Tk enabled, included by default), then double-click `launch_windows.bat` or run:

```bat
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python app.py
```

### macOS
If using Homebrew Python, install Tk support once (`brew install python-tk`), then run `chmod +x launch_mac.command` and double-click `launch_mac.command` or run:

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python app.py
```

### Optional: Gemini Background Removal
Set `GEMINI_API_KEY` before launching, then uncheck **Skip Gemini**:
- macOS/Linux: `export GEMINI_API_KEY="your_key"`
- Windows PowerShell: `$env:GEMINI_API_KEY="your_key"`
