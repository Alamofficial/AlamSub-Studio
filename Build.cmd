@echo off
setlocal
cd /d "%~dp0"
set "fw=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319"
set "meta=%WINDIR%\System32\WinMetadata"
set "out=%~dp0"
if not "%~1"=="" set "out=%~1\"
"%fw%\csc.exe" /nologo /target:winexe /platform:x64 /optimize+ /win32manifest:Studio.manifest ^
  "/out:%out%AlamSub.exe" "/reference:%fw%\WPF\PresentationFramework.dll" ^
  "/reference:%fw%\WPF\PresentationCore.dll" "/reference:%fw%\WPF\WindowsBase.dll" ^
  /reference:System.Xaml.dll /reference:System.Web.Extensions.dll Studio.cs
if errorlevel 1 exit /b 1
if not exist "%meta%\Windows.Media.winmd" (
  echo Optional Windows OCR metadata unavailable. The ONNX reader can run on its own.
  exit /b 0
)
"%fw%\csc.exe" /nologo /target:exe /platform:x64 /optimize+ "/out:%out%Ocr.exe" ^
  "/reference:%fw%\System.Runtime.dll" "/reference:%fw%\System.Runtime.WindowsRuntime.dll" ^
  "/reference:%fw%\System.Runtime.InteropServices.WindowsRuntime.dll" ^
  "/reference:%meta%\Windows.Foundation.winmd" "/reference:%meta%\Windows.Globalization.winmd" ^
  "/reference:%meta%\Windows.Graphics.winmd" "/reference:%meta%\Windows.Media.winmd" ^
  "/reference:%meta%\Windows.Storage.winmd" Ocr.cs
exit /b %errorlevel%
