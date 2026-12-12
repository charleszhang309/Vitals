LangString VitalsSaveLaunchedApps 2052 "正在运行的 Vitals 版本不支持自动关闭。请保存由 Vitals 启动的应用中的工作，退出旧版 Vitals 桌面端，然后重试安装。"
LangString VitalsSaveLaunchedApps 1033 "Setup cannot safely close this version of Vitals. Save your work in apps launched by Vitals, quit the older Vitals desktop, and retry setup."

LangString VitalsQuitBeta 2052 "旧版卸载程序无法在此测试版 Vitals 运行时继续。请从系统托盘退出 Vitals，然后重试安装。"
LangString VitalsQuitBeta 1033 "The old uninstaller cannot continue while this Vitals beta is running. Quit Vitals from the system tray and retry setup."
LangString VitalsInspectFailed 2052 "无法检查正在运行的 Vitals 进程。请关闭 Vitals 后重试。"
LangString VitalsInspectFailed 1033 "Could not inspect running Vitals processes. Close Vitals and try again."
LangString VitalsStopFailed 2052 "无法停止已安装的 Vitals 进程。请关闭 Vitals 后重试。"
LangString VitalsStopFailed 1033 "Could not stop the installed Vitals processes. Close Vitals and try again."

LangString VitalsMsiMigration 2052 "继续安装将为所有用户卸载旧版 Vitals (MSI)，然后仅为当前用户安装新版本。"
LangString VitalsMsiMigration 1033 "Continuing will remove the old Vitals MSI for all users and install the new version for the current user only."
LangString VitalsMsiRequired 2052 "安装已停止。请先为所有用户卸载旧版 Vitals (MSI)，然后重新运行安装程序。"
LangString VitalsMsiRequired 1033 "Setup stopped. Uninstall the old machine-wide Vitals MSI for all users first, then run setup again."
LangString VitalsMsiFailed 2052 "无法确认旧版 Vitals 已卸载。MSI 退出代码为 $0。请退出 Vitals 后重试。"
LangString VitalsMsiFailed 1033 "Could not confirm removal of the old Vitals MSI (exit code $0). Quit Vitals and try again."
LangString VitalsMsiRestart 2052 "旧版 Vitals 已卸载。请重启 Windows 后重新运行安装程序。MSI 退出代码为 $0。"
LangString VitalsMsiRestart 1033 "The old Vitals MSI was removed (exit code $0). Restart Windows and run setup again."
LangString VitalsAutostartFailed 2052 "无法恢复登录时自动启动。请在 Vitals 设置中重新启用此选项。"
LangString VitalsAutostartFailed 1033 "Could not restore Start at login. Re-enable it in Vitals settings."

LangString VitalsCloseForSetup 1033 "Close the installed Vitals desktop and Hub to continue?"
LangString VitalsCloseForSetup 2052 "关闭已安装的 Vitals 桌面端和主机服务以继续吗？"

; Check the registered directory immediately before invoking its old uninstaller.
!macro VitalsCheckUpgrade directory legacyMsi
  Push $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", w "${directory}") i .R9'
  ${If} $R9 != 0
    nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "try { $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; foreach ($$p in (Get-CimInstance Win32_Process -Filter 'Name = ''vitals-desktop.exe''' -ErrorAction Stop)) { if ($$p.ExecutablePath -eq $$desktop) { $$v = [Diagnostics.FileVersionInfo]::GetVersionInfo($$p.ExecutablePath).ProductVersion; if ($$v -cnotmatch '^(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$$' -or [bigint]$$Matches[1] -lt 3 -or ([bigint]$$Matches[1] -eq 3 -and ([bigint]$$Matches[2] -lt 5 -or ([bigint]$$Matches[2] -eq 5 -and [bigint]$$Matches[3] -eq 0 -and $$Matches.ContainsKey(4))))) { exit 1 }; if ($$v -eq '3.5.1-beta.1' -or (${legacyMsi} -and $$Matches.ContainsKey(4))) { exit 4 } } }; exit 0 } catch { exit 3 }"`
    Pop $R9
    System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", p 0)'
  ${Else}
    StrCpy $R9 3
  ${EndIf}
  ${If} $R9 != 0
    ${IfNot} ${Silent}
    ${AndIf} $PassiveMode != 1
      ${If} $R9 == 1
        MessageBox MB_OK|MB_ICONSTOP "$(VitalsSaveLaunchedApps)"
      ${ElseIf} $R9 == 4
        MessageBox MB_OK|MB_ICONSTOP "$(VitalsQuitBeta)"
      ${Else}
        MessageBox MB_OK|MB_ICONSTOP "$(VitalsInspectFailed)"
      ${EndIf}
    ${EndIf}
    SetErrorLevel 1
    Quit
  ${EndIf}
  Pop $R9
!macroend

; Resolve the bundled script relative to this include, before the hooks expand.
!define VITALS_STOP_SCRIPT "${__FILEDIR__}\vitals-stop.ps1"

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
    Abort "$(VitalsInspectFailed)"
  ${EndIf}
  ; A legacy desktop's job may still own editors after its Hub has exited.
  ; Only that desktop owns the job handle. Do not close it during an upgrade.
  nsExec::ExecToLog `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "& { try { \
    $$desktop = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'; \
    $$hub = Join-Path $$env:VITALS_NSIS_INSTALL_DIR 'vitals-hub.exe'; \
    $$active = @(Get-CimInstance Win32_Process -Filter 'Name = ''vitals-desktop.exe'' OR Name = ''vitals-hub.exe''' -ErrorAction Stop | Where-Object { $$_.ExecutablePath -eq $$desktop -or $$_.ExecutablePath -eq $$hub }); \
    if ($$active | Where-Object { $$_.ExecutablePath -eq $$desktop }) { \
      $$v = [Diagnostics.FileVersionInfo]::GetVersionInfo($$desktop).ProductVersion; \
      if ($$v -cnotmatch '^(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$$' -or [bigint]$$Matches[1] -lt 3 -or ([bigint]$$Matches[1] -eq 3 -and ([bigint]$$Matches[2] -lt 5 -or ([bigint]$$Matches[2] -eq 5 -and [bigint]$$Matches[3] -eq 0 -and $$Matches.ContainsKey(4))))) { exit 1 } }; \
    if ($$active.Count) { exit 2 }; exit 0 } catch { exit 3 } }"`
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
    SetErrorLevel 1
    ${If} $PassiveMode = 1
      Quit
    ${EndIf}
    ${If} $R9 != 1
      Abort "$(VitalsInspectFailed)"
    ${EndIf}
    Abort "$(VitalsSaveLaunchedApps)"
  ${EndIf}
  InitPluginsDir
  File "/oname=$PLUGINSDIR\vitals-stop.ps1" "${VITALS_STOP_SCRIPT}"
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\vitals-stop.ps1"'
  Pop $R9
  System::Call 'kernel32::SetEnvironmentVariableW(w "VITALS_NSIS_INSTALL_DIR", p 0)'
  ${If} $R9 != 0
    Pop $R9
    SetErrorLevel 1
    Abort "$(VitalsStopFailed)"
  ${EndIf}
  Pop $R9
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro VitalsStopInstalledProcesses
!macroend

!macro VitalsWarnAutostart
  DetailPrint "$(VitalsAutostartFailed)"
  ${IfNot} ${Silent}
  ${AndIf} $PassiveMode != 1
    MessageBox MB_OK|MB_ICONEXCLAMATION "$(VitalsAutostartFailed)"
  ${EndIf}
  ClearErrors
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; The separate StartupApproved flag still controls Task Manager's setting.
  ${If} $VitalsAutostart != ""
    ClearErrors
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${PRODUCTNAME}" '"$INSTDIR\${MAINBINARYNAME}.exe" --background'
    ${If} ${Errors}
      !insertmacro VitalsWarnAutostart
    ${EndIf}
  ${EndIf}
  ${If} $VitalsPendingAutostart != ""
    DeleteRegValue HKCU "Software\Vitals" "PendingAutostart"
    ClearErrors
  ${EndIf}
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro VitalsStopInstalledProcesses
!macroend
