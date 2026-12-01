!macro VitalsStopInstalledProcesses
  ; The hooks run before Tauri's check. Give interactive users its normal
  ; prompt before stopping the desktop or its hub.
  ${IfNot} ${Silent}
  ${AndIf} $PassiveMode != 1
    !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  ${EndIf}

  ; Pass the directory as data so spaces and apostrophes work in custom paths.
  ; Select by full executable path before terminating a PID and its tree.
  Push $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", w "$INSTDIR") i .R9'
  ${If} $R9 = 0
    Pop $R9
    SetErrorLevel 1
    Abort "Could not determine which Vitals processes to stop."
  ${EndIf}
  nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "& { try { \
    $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; \
    $$hub = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-hub.exe'; \
    $$filter = 'Name = ''vitals-desktop.exe'' OR Name = ''vitals-hub.exe'''; \
    $$installed = { Get-CimInstance Win32_Process -Filter $$filter -ErrorAction Stop | Where-Object { $$_.ExecutablePath -eq $$desktop -or $$_.ExecutablePath -eq $$hub } }; \
    & $$installed | Sort-Object Name | ForEach-Object { & (Join-Path $$env:SystemRoot 'System32\taskkill.exe') /F /T /PID $$_.ProcessId }; \
    Start-Sleep -Milliseconds 800; \
    if (& $$installed) { throw 'Vitals is still running in the install directory.' }; \
    exit 0 } catch { Write-Output $$_.Exception.Message; exit 1 } }"`
  Pop $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", p 0)'
  ${If} $R9 != 0
    Pop $R9
    SetErrorLevel 1
    Abort "Could not stop the installed Vitals processes. Close Vitals and try again."
  ${EndIf}
  Pop $R9
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro VitalsStopInstalledProcesses
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro VitalsStopInstalledProcesses
!macroend
