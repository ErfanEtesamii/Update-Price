@echo off
REM Opens a visible Chrome window to log in to the DigiKala seller panel (reCAPTCHA +
REM SMS OTP). Needed once, and again only if the Telegram bot says the panel login
REM expired. Run it by double-clicking in the normal desktop session of this PC
REM (NOT from the service). Closes itself when the login is accepted.
setlocal
pushd "%~dp0.."
"venv\Scripts\python.exe" -m faraz_honar.platforms.digikala.panel_login
popd
pause
