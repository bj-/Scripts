@echo off
cd /d "%~dp0"
echo Starting PMI API collection... Keep this window open while you work.
where py >nul 2>nul && (py -3 serve.py & goto :end)
where node >nul 2>nul && (node serve.cjs & goto :end)
python -c "import sys; sys.exit(0 if sys.version_info[0]==3 else 1)" >nul 2>nul && (python serve.py & goto :end)
echo.
echo Python 3 or Node.js not found. Install one of them - see INSTRUCTION.md, step 2.
:end
pause
