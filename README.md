# PDF Splitter (CustomTkinter + pypdf + PyMuPDF)

A small Windows-friendly PDF splitting tool with a dark-themed GUI (CustomTkinter).

## Features

- Select input PDF and output folder
- Split by:
  - Every N pages (e.g. 1 = split into single pages)
  - Page ranges (e.g. 1-3,5,8-10)
- Output filenames use the original PDF name as a prefix:
  - MyDoc_001-003.pdf, MyDoc_005.pdf, MyDoc_008-010.pdf
- Page preview (thumbnails) with lazy loading:
  - Click **Preview & Select Pages...** to open per-page thumbnails
  - Thumbnails are loaded only when visible (scroll to load more)
  - Select pages and export them into **one** combined PDF:
    - MyDoc_selected.pdf

## Requirements

- Windows 10/11
- Python 3.10+ recommended
- Tkinter (used under the hood; usually included with standard Python on Windows)
- Dependencies (see requirements.txt):
  - customtkinter (dark themed UI)
  - pypdf (splitting/writing PDFs)
  - pymupdf (PyMuPDF/fitz) (rendering thumbnails)
  - pillow (image handling for thumbnails)

## Run (from source)

1) Create and activate a virtual environment

PowerShell:
- python -m venv .venv
- .\.venv\Scripts\Activate.ps1

cmd.exe:
- python -m venv .venv
- .\.venv\Scripts\activate.bat

2) Install dependencies

- python -m pip install -U pip
- python -m pip install -r requirements.txt

3) Start the app

- python -m pdf_splitter_app.main

## Build EXE with PyInstaller

1) Install PyInstaller

- python -m pip install pyinstaller

2) Build

Recommended (single exe, no console window):
- pyinstaller --noconsole --onefile --name PDFSplitter pdf_splitter_app/main.py

Output will be generated in:
- dist/PDFSplitter.exe

### Optional: add an icon

If you have an .ico file (example: assets/app.ico), build with:
- pyinstaller --noconsole --onefile --name PDFSplitter --icon assets/app.ico pdf_splitter_app/main.py

## Notes

- The app defaults to dark mode (configured in code via CustomTkinter).
- If you choose page ranges that exceed the PDF total pages, the app will show an error.
- Page numbers are 1-based (page 1 is the first page).
- The preview window requires PyMuPDF (fitz) and Pillow. If not installed, you will see an error.