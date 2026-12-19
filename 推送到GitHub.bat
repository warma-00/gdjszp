@echo off
set "GITROOT=O:\cherry-studio\Cherry Studio\resources\app.asar.unpacked\resources\binaries\win32-x64\git"
set "PATH=%GITROOT%\cmd;%GITROOT%\mingw64\bin;%GITROOT%\usr\bin;%PATH%"
cd /d O:\gdjszp
echo ============================================
echo  Push site to GitHub (for GitHub Pages)
echo ============================================
echo.
set /p GHUSER=GitHub username:
set /p REPO=Repository name (e.g. gdjszp):
echo.
git config http.sslBackend openssl
git config credential.helper manager
git remote remove origin 2>nul
git remote add origin https://github.com/%GHUSER%/%REPO%.git
git push -u origin main
if errorlevel 1 (
  echo.
  echo Push failed. Check: repo exists and is public; login in the popup window.
  pause
  exit /b 1
)
echo.
echo Done!
echo Open this page and set Source = GitHub Actions:
echo    https://github.com/%GHUSER%/%REPO%/settings/pages
echo Then visit:
echo    https://%GHUSER%.github.io/%REPO%/
pause
