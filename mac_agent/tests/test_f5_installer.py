"""Exercise the shipped installer branches with no real registry or uninstall actions."""

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


DESKTOP = Path(__file__).resolve().parents[2] / "desktop"
WINDOWS = DESKTOP / "src-tauri/windows"
TEMPLATE = (WINDOWS / "installer.nsi").read_text(encoding="utf-8")
HOOKS = (WINDOWS / "installer-hooks.nsh").read_text(encoding="utf-8")
INIT = TEMPLATE.split("Function .onInit\n")[1].split("FunctionEnd")[0]
LEAVE = TEMPLATE.split("Function PageLeaveReinstall\n")[1].split("FunctionEnd")[0]


def test_migration_choice_and_silent_refusal_precede_removal():
    page = TEMPLATE.split("Function PageReinstall\n")[1].split("FunctionEnd")[0]
    migration = page.split('StrCpy $R1 "$(VitalsMsiMigration)"')[1].split("${ElseIf}")[0]
    assert 'StrCpy $R2 "$(uninstallBeforeInstalling)"' in migration
    assert 'StrCpy $R3 "$(dontUninstall)"' in migration
    assert LEAVE.index("${NSD_GetState}") < LEAVE.index("$R1 != ${BST_CHECKED}") < LEAVE.index("Quit")
    assert LEAVE.index("$(VitalsMsiRequired)") < LEAVE.index("Quit") < LEAVE.index("Goto reinst_uninstall")
    assert INIT.index("!insertmacro SetContext") < INIT.index("Call FindWixInstall") < INIT.index("!if \"${ALLOWDOWNGRADES}")
    silent = INIT.split("Call FindWixInstall")[1].split("${EndIf}")[0]
    assert '${If} ${Silent}\n  ${AndIf} $R6 != ""' in silent
    assert "$(VitalsMsiRequired)" in silent and "SetErrorLevel 1638\n    Quit" in silent
    assert "ExecWait" not in INIT


def test_localized_installer_diagnostics():
    for key in ("VitalsInspectFailed", "VitalsStopFailed", "VitalsSaveLaunchedApps", "VitalsQuitBeta",
                "VitalsMsiMigration", "VitalsMsiRequired", "VitalsMsiFailed", "VitalsMsiRestart",
                "VitalsAutostartFailed"):
        entries = dict(re.findall(rf'^LangString {key} (\d+) "(.+)"$', HOOKS, re.M))
        assert set(entries) == {"2052", "1033"}
        assert re.search(r"[\u4e00-\u9fff]", entries["2052"])
        if key in ("VitalsMsiFailed", "VitalsMsiRestart"):
            assert all("$0" in text for text in entries.values())
    assert 'Abort "Could not' not in HOOKS
    assert HOOKS.count("catch { exit 3 }") == 2
    assert HOOKS.count('Abort "$(VitalsInspectFailed)"') == 2
    assert 'Abort "$(VitalsStopFailed)"' in HOOKS


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell")
def test_running_beta_one_requires_exit_before_legacy_uninstall():
    guard = HOOKS.split("!macro VitalsCheckUpgrade")[1].split("!macroend")[0]
    legacy = LEAVE.split('ReadRegStr $R1 HKLM "$R6" "DisplayVersion"')[1]
    assert legacy.index('$R1 == "3.5.1.1"') < legacy.index("StrCpy $5 1") < legacy.index(
        '!insertmacro VitalsCheckUpgrade "$4" "$5"') < legacy.index("ExecWait")
    script = re.search(r'-Command "(.*?)"`', guard)[1].replace("$$", "$")
    # Simulate CIM and product metadata, keeping the real path match and exit conditions.
    script = script.replace("[Diagnostics.FileVersionInfo]::GetVersionInfo($p.ExecutablePath).ProductVersion",
                            "$env:F5_VERSION")
    stub = "function Get-CimInstance { [pscustomobject]@{ExecutablePath=$env:F5_PATH} }; "
    for version, folder, legacy_msi, code in [
        ("3.5.1-beta.1", "Old", 0, 4), ("3.5.1-beta.1", "Other", 0, 0),
        ("3.5.1-beta.5", "Old", 0, 0), ("3.4.0", "Old", 0, 1),
        ("3.5.1-beta.5", "Old", 1, 4), ("3.5.1-beta.5", "Other", 1, 0),
        ("3.5.1", "Old", 1, 0),
    ]:
        env = dict(os.environ, VITALS_NSIS_INSTALL_DIR=r"C:\Old", F5_VERSION=version,
                   F5_PATH=rf"C:\{folder}\vitals-desktop.exe")
        command = script.replace("${legacyMsi}", str(legacy_msi))
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", stub + command],
                                env=env, capture_output=True)
        assert result.returncode == code, result.stderr
    assert guard.index("$R9 == 4") < guard.index("$(VitalsQuitBeta)") < guard.index("Quit\n")


@pytest.mark.skipif(os.name != "nt", reason="Windows NSIS")
def test_nsis_snapshot_and_passive_msi_outcomes(tmp_path):
    tool = Path(os.environ["LOCALAPPDATA"]) / "tauri/NSIS/makensis.exe"
    if not tool.exists():
        pytest.skip("NSIS is not installed")
    # Compile just the decisions into a silent test program. Simulate registry reads
    # and ExecWait results. Never run setup, the uninstallers or the process hooks.
    validate = TEMPLATE.split("Function ValidateVitalsAutostart\n")[1].split("FunctionEnd")[0]
    validate = validate.replace('ReadRegStr $0 SHCTX "${UNINSTKEY}" "InstallLocation"', 'ReadEnvStr $0 F5_NSIS')
    validate = validate.replace('ReadRegStr $1 HKLM "$R6" "InstallLocation"', 'ReadEnvStr $1 F5_MSI')
    snapshot = INIT[INIT.index("ReadRegStr $VitalsPendingAutostart"):].split("ClearErrors")[0]
    outcome = LEAVE.split("    BringToFront\n")[1].split("    ; The NSIS uninstaller")[0]
    outcome = outcome.replace('ReadRegStr $5 HKLM "$R6" "UninstallString"', 'ReadEnvStr $5 F5_REMAINING')
    failure = LEAVE.split("  reinst_failed:")[1]
    post = HOOKS.split("!macro NSIS_HOOK_POSTINSTALL\n")[1].split("!macroend")[0]
    # Keep the simulated registry between two separate setup invocations.
    pending = r'HKCU "Software\Vitals" "PendingAutostart"'
    marker = r'"$EXEDIR\migration.ini" "Vitals" "Pending"'
    snapshot = snapshot.replace(f"ReadRegStr $VitalsPendingAutostart {pending}",
                                f"ReadINIStr $VitalsPendingAutostart {marker}")
    outcome = outcome.replace(f"WriteRegStr {pending}", f"WriteINIStr {marker}")
    post = post.replace(f"DeleteRegValue {pending}", f"DeleteINIStr {marker}")
    post = re.sub(r"WriteRegStr HKCU .*", lambda _: r'WriteINIStr "$EXEDIR\migration.ini" "Vitals" "Run" 1', post)
    assert not re.search(r"ReadReg|WriteReg|DeleteReg|ExecWait|Delete |RMDir",
                         validate + snapshot + outcome + failure + post)
    probe = tmp_path / "test_f5_probe.exe"
    source = tmp_path / "test_f5_probe.nsi"
    source.write_text(rf'''
Unicode true
SilentInstall silent
RequestExecutionLevel user
Name "F5"
OutFile "{probe}"
!include LogicLib.nsh
!include FileFunc.nsh
!define MAINBINARYNAME "vitals-desktop"
Var VitalsAutostart
Var VitalsPendingAutostart
Var PassiveMode
Var WixMode
!include "{WINDOWS / 'installer-hooks.nsh'}"
LangString unableToUninstall 1033 "Unexpected"
Function ValidateVitalsAutostart
{validate}
FunctionEnd
Section
  ReadEnvStr $VitalsAutostart F5_RUN
  ReadEnvStr $R6 F5_MSI
  {snapshot}
  ReadEnvStr $1 F5_KEEP
  StrCpy $2 ""
  ${{If}} $VitalsAutostart != ""
    StrCpy $2 1
  ${{EndIf}}
  ${{If}} $2 != $1
    SetErrorLevel 99
    Quit
  ${{EndIf}}
  ReadEnvStr $1 F5_RETRY
  ${{If}} $1 == 1
    {post}
    ReadINIStr $1 {marker}
    ReadINIStr $2 "$EXEDIR\migration.ini" "Vitals" "Run"
    ${{If}} $1 != ""
    ${{OrIf}} $2 != "1"
      SetErrorLevel 98
      Quit
    ${{EndIf}}
    SetErrorLevel 0
    Quit
  ${{EndIf}}
  StrCpy $PassiveMode 1
  StrCpy $WixMode 1
  StrCpy $INSTDIR "$EXEDIR"
  ReadEnvStr $4 F5_OLD
  ReadEnvStr $0 F5_CODE
  {outcome}
  SetErrorLevel 0
  Quit
  reinst_failed:
  {failure}
SectionEnd
''', encoding="utf-8-sig")
    subprocess.run([tool, "/V2", source], check=True)
    (tmp_path / "vitals-desktop.exe").touch()  # NSIS already installed in a different directory
    old = r"C:\Old Vitals"
    valid = rf'"{old}\vitals-desktop.exe" --background'
    beta = r"C:\Users\x\AppData\Local\Vitals"
    archive = r"C:\Apps -- Archive\Vitals"
    for entry, nsis, msi, keep in [
        (valid, "", "", ""), (valid, old, "", "1"), (valid, "", old + "\\", "1"),
        (rf"{archive}\vitals-desktop.exe --background", f'"{archive}"', "", "1"),
        (r"c:\OLD Vitals\VITALS-DESKTOP.EXE", old, "", "1"),
        (r'"C:\Tools.exe Archive\Vitals\vitals-desktop.exe" --background', r"C:\Tools.exe Archive\Vitals", "", "1"),
        (r'"D:\Tools.exe Archive\vitals-desktop.exe"', "", r"D:\Tools.exe Archive", "1"),
        (valid, beta, old, "1"), (valid, old, beta, "1"), (valid, beta, archive, ""),
        (r"C:\Other\vitals-desktop.exe", old, "", ""),
        (r"C:\Windows\System32\more.com logs\vitals-desktop.exe", old, "", ""),
        (r".\vitals-desktop.exe --background", "", old, ""),
        ('"vitals-desktop.exe"', "", old, ""), ("vitals-desktop.exe --background", "", old, ""),
        ("", old, "", ""), ("unrelated.exe", "", old, ""),
        (valid + " --other", "", old, ""), (valid[1:], old, "", ""),
        (r"other.exe C:\Old\vitals-desktop.exe", old, "", ""),
        (r"notepad .\vitals-desktop.exe", old, "", ""),
        (r"notepad .\vitals-desktop.exe --background", "", old, ""),
        (r'C:\other.exe .\vitals-desktop.exe', "", old, ""),
        (r'C:\Windows\notepad .\vitals-desktop.exe', "", old, ""),
        (r'cmd /c .\vitals-desktop.exe', "", old, ""),
        ("notepad\t.\\vitals-desktop.exe", "", old, ""),
        (valid + " --background", "", old, ""),
        (valid.replace("--background", "--BACKGROUND"), "", old, ""),
    ]:
        env = dict(os.environ, F5_RUN=entry, F5_NSIS=nsis, F5_MSI=msi, F5_KEEP=keep,
                   F5_CODE="0", F5_REMAINING="", F5_OLD=str(tmp_path / "removed"))
        assert subprocess.run([probe], env=env, timeout=10).returncode == 0, (entry, nsis, msi)
    for code, remaining, folder, expected in [
        (1602, "", "removed", 1602), (1603, "", "removed", 1603), (2, "", "removed", 2),
        (3010, "msi", ".", 3010), (1641, "", ".", 1641),
        (0, "msi", "removed", 1603), (0, "", ".", 1603),
    ]:
        restart = code in (3010, 1641)
        env.update(F5_CODE=str(code), F5_REMAINING=remaining, F5_OLD=str(tmp_path / folder), F5_MSI=old,
                   F5_RUN=r"notepad .\vitals-desktop.exe" if restart else valid, F5_KEEP="" if restart else "1")
        assert subprocess.run([probe], env=env, timeout=10).returncode == expected, (code, remaining, folder)
    state = tmp_path / "migration.ini"
    assert not state.exists()  # Neither a failed uninstall nor an invalid Run value creates a marker.
    # Interactive beta.5 upgrade uses the quoted NSIS location before the old uninstaller removes Run.
    upgrade = dict(env, F5_RUN=rf'"{beta}\vitals-desktop.exe" --background', F5_NSIS=f'"{beta}"',
                   F5_MSI="", F5_KEEP="1", F5_RETRY="1")
    assert subprocess.run([probe], env=upgrade, timeout=10).returncode == 0
    state.unlink()
    for code, run_after_restart in [(3010, valid), (1641, "")]:
        env.update(F5_CODE=str(code), F5_RUN=valid, F5_KEEP="1", F5_MSI=old, F5_NSIS="", F5_REMAINING="")
        assert subprocess.run([probe], env=env, timeout=10).returncode == code
        assert rf"Pending={old}\vitals-desktop.exe" in state.read_text().splitlines()
        changed = dict(env, F5_CODE="0", F5_MSI="", F5_RUN=rf"{beta}\vitals-desktop.exe",
                       F5_OLD=str(tmp_path / "removed"), F5_KEEP="")
        assert subprocess.run([probe], env=changed, timeout=10).returncode == 0
        retry = dict(env, F5_CODE="0", F5_MSI="", F5_RUN=run_after_restart, F5_RETRY="1")
        assert subprocess.run([probe], env=retry, timeout=10).returncode == 0
        state.unlink()


def test_mac_release_rejects_ad_hoc_identity_before_build():
    bash = Path(r"C:\Program Files\Git\bin\bash.exe") if os.name == "nt" else shutil.which("bash")
    if not bash or not Path(bash).exists():
        pytest.skip("Bash unavailable")
    script = (DESKTOP / "scripts/build_macos.sh").read_text(encoding="utf-8")
    # Run only the signing policy, with identity lookup simulated.
    policy = script[script.index("if [[ ${APPLE_SIGNING_IDENTITY+x}"):script.index('target="$(rustc')]
    for tag, ref, identity, discovered, expected in [
        ("v3.5.1", "", None, "", 1), ("", "tag", "-", "local-cert", 1),
        ("", "branch", None, "", 0), ("v3.5.1", "", None, "local-cert", 0),
        ("v3.5.1", "", "Developer ID Application", "", 0),
    ]:
        env = dict(os.environ, VITALS_RELEASE_TAG=tag, GITHUB_REF_TYPE=ref, local_identity=discovered)
        env.pop("APPLE_SIGNING_IDENTITY", None)
        if identity is not None:
            env["APPLE_SIGNING_IDENTITY"] = identity
        result = subprocess.run([bash, "-eu", "-c", policy], env=env, capture_output=True)
        assert result.returncode == expected, result.stderr
        if expected:
            assert b"APPLE_SIGNING_IDENTITY" in result.stderr
