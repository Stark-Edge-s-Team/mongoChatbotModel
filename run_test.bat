@echo off
set DJANGO_SETTINGS_MODULE=config.settings
python -m pytest %1 %2 %3 %4 %5
timeout /t 180 /nobreak >nul
echo.
echo TEST COMPLETE
timeout /t 3 /nobreak >nul