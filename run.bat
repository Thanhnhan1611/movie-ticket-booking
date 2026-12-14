@echo off
if not exist .venv\Scripts\python.exe (
  echo Chua tao virtual environment. Hay xem README.md de cai dat.
  pause
  exit /b 1
)
.venv\Scripts\python.exe run.py
