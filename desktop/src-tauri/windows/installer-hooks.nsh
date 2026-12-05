LangString VitalsSaveLaunchedApps 1033 "Save your work in apps launched by Vitals, quit the older Vitals desktop, and retry setup."
LangString VitalsSaveLaunchedApps 2052 "请保存由 Vitals 启动的应用中的工作，退出旧版 Vitals 桌面端，然后重试安装。"

LangString VitalsCloseForSetup 1033 "Close the installed Vitals desktop and Hub to continue?"
LangString VitalsCloseForSetup 2052 "关闭已安装的 Vitals 桌面端和主机服务以继续吗？"

; Check the registered directory immediately before invoking its old uninstaller.
!macro VitalsCheckUpgrade directory
  Push $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", w "${directory}") i .R9'
  ${If} $R9 != 0
    nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "try { $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; foreach ($$p in (Get-CimInstance Win32_Process -Filter 'Name = ''vitals-desktop.exe''' -ErrorAction Stop)) { if ($$p.ExecutablePath -eq $$desktop) { $$v = [Diagnostics.FileVersionInfo]::GetVersionInfo($$p.ExecutablePath).ProductVersion; if ($$v -notmatch '^\d+\.\d+\.\d+$$' -or [version]$$v -lt [version]'3.5.0') { exit 1 } } }; exit 0 } catch { exit 1 }"`
    Pop $R9
    System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", p 0)'
  ${Else}
    StrCpy $R9 1
  ${EndIf}
  ${If} $R9 != 0
    ${IfNot} ${Silent}
    ${AndIf} $PassiveMode != 1
      MessageBox MB_OK|MB_ICONSTOP "$(VitalsSaveLaunchedApps)"
    ${EndIf}
    SetErrorLevel 1
    Quit
  ${EndIf}
  Pop $R9
!macroend

!macro VitalsStopInstalledProcesses
  ; The hooks run before Tauri's check. Give interactive users its normal
  ; prompt before stopping the desktop or its hub.

  ; Pass the directory as data so spaces and apostrophes work in custom paths.
  ; Select by full executable path before terminating only the installed executables.
  Push $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", w "$INSTDIR") i .R9'
  ${If} $R9 = 0
    Pop $R9
    SetErrorLevel 1
    Abort "Could not determine which Vitals processes to stop."
  ${EndIf}
  ; A running beta job may still own editors after its Hub has exited.
  ; Only that desktop owns the job handle. Do not close it during an upgrade.
  nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "& { try { \
    $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; \
    $$hub = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-hub.exe'; \
    $$active = @(Get-CimInstance Win32_Process -Filter 'Name = ''vitals-desktop.exe'' OR Name = ''vitals-hub.exe''' -ErrorAction Stop | Where-Object { $$_.ExecutablePath -eq $$desktop -or $$_.ExecutablePath -eq $$hub }); \
    if ($$active | Where-Object { $$_.ExecutablePath -eq $$desktop }) { \
      $$v = [Diagnostics.FileVersionInfo]::GetVersionInfo($$desktop).ProductVersion; \
      if ($$v -notmatch '^\d+\.\d+\.\d+$$' -or [version]$$v -lt [version]'3.5.0') { exit 1 } }; \
    if ($$active.Count) { exit 2 }; exit 0 } catch { exit 1 } }"`
  Pop $R9
  ${If} $R9 == 2
    ${IfNot} ${Silent}
    ${AndIf} $PassiveMode != 1
      MessageBox MB_OKCANCEL|MB_ICONQUESTION "$(VitalsCloseForSetup)" IDOK +4
      Pop $R9
      SetErrorLevel 1
      Abort
    ${EndIf}
  ${ElseIf} $R9 != 0
    System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", p 0)'
    Pop $R9
    SetErrorLevel 1
    ${If} $PassiveMode = 1
      Quit
    ${EndIf}
    Abort "$(VitalsSaveLaunchedApps)"
  ${EndIf}
  nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "& { try { \
    $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; \
    $$hub = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-hub.exe'; \
    $$filter = 'Name = ''vitals-desktop.exe'' OR Name = ''vitals-hub.exe'''; \
    $$installed = { Get-CimInstance Win32_Process -Filter $$filter -ErrorAction Stop | Where-Object { $$_.ExecutablePath -eq $$desktop -or $$_.ExecutablePath -eq $$hub } }; \
    & $$installed | Sort-Object Name | ForEach-Object { $$p = Get-Process -Id $$_.ProcessId -ErrorAction SilentlyContinue; if ($$p) { try { $$null = $$p.Handle; if ($$p.Path -eq $$desktop -or $$p.Path -eq $$hub) { $$p.Kill() } } finally { $$p.Dispose() } } }; \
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
