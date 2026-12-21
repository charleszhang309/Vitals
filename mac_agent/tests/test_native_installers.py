"""Compile the native upgrade guards without running setup or stopping processes."""

from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest


TAURI = Path(__file__).resolve().parents[2] / "desktop" / "src-tauri"
HOOK = TAURI / "windows" / "installer-hooks.nsh"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installer toolchains")
UPGRADE_VERSIONS = (
    ("3.4.0", True),
    ("3.5.0-beta.6", True),
    ("3.5.0", False),
    ("3.5.1-beta.1", False),
    ("3.5.1-beta.2", False),
    ("3.5.1-beta.5", False),
    ("3.5.1", False),
    ("3.6.0-beta.1", False),
    ("3.6.0-beta.3", False),
    ("garbage", True),
)


def nsis_inline_commands(header):
    commands = re.findall(r'-Command "(.*?)"`', header, re.S)
    assert len(commands) == 2
    for command in commands:
        command = command.replace("${legacyMsi}", "0")
        # NSIS must pass every PowerShell dollar sign literally.
        assert "$" not in command.replace("$$", "")
        yield command.replace("$$", "$").replace("\\\n", " ")


def test_msi_checks_version_only_for_the_upgraded_executable():
    action = ET.parse(TAURI / "windows/upgrade-guard.wxs").find(".//{*}CustomAction").text
    # Run the packaged action body with simulated MSI/WMI results. No process
    # lookup, version read, or installer action touches the operating system.
    harness = r"""
const assert = require('node:assert/strict');
const run = new Function('Session', 'GetObject', 'Enumerator', 'ActiveXObject', ACTION);
function check(path, version, upgrading) {
  const props = {INSTALLDIR: 'C:\\Target\\', WIX_UPGRADE_DETECTED: upgrading ? 'product' : ''};
  const session = {Property: key => props[key], Installer: {ComponentPath: () => 'C:\\Old\\vitals-desktop.exe'}};
  const wmi = () => ({ExecQuery: () => [{ExecutablePath: path}]});
  function Enumerator(rows) {
    let i = 0;
    this.atEnd = () => i === rows.length;
    this.moveNext = () => i++;
    this.item = () => rows[i];
  }
  function Shell() {
    this.NameSpace = () => ({ParseName: () => ({ExtendedProperty: () => version})});
  }
  run(session, wmi, Enumerator, Shell);
}
check('C:\\Portable\\vitals-desktop.exe', '3.5.0-beta.6', true);
check('C:\\Old\\vitals-desktop.exe', '3.4.0', false);
assert.throws(() => check('C:\\Old\\vitals-desktop.exe', '3.4.0', true));
for (const [version, blocked] of VERSIONS) {
  const upgrade = () => check('c:\\TARGET\\vitals-desktop.exe', version, true);
  if (blocked) assert.throws(upgrade, /quit the older Vitals desktop/, version);
  else assert.doesNotThrow(upgrade, version);
}
"""
    harness = harness.replace("ACTION", json.dumps(action)).replace("VERSIONS", json.dumps(UPGRADE_VERSIONS))
    subprocess.run(["node", "-"], input=harness, text=True, check=True)


def test_nsis_preserves_existing_launch_at_login():
    installer = (TAURI / "windows/installer.nsi").read_text(encoding="utf-8")
    header = HOOK.read_text(encoding="utf-8")
    autostart = (TAURI / "src/autostart.rs").read_text(encoding="utf-8")
    run_value = r'HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "${PRODUCTNAME}"'
    read = f"ReadRegStr $VitalsAutostart {run_value}"
    init = installer.split("Function .onInit\n", 1)[1].split("FunctionEnd", 1)[0]
    # .onInit runs before any page or section, including when /S skips the pages.
    # Passive setup and WiX migration can both reach the old uninstaller.
    instructions = [
        line.strip() for line in init.splitlines() if line.strip() and not line.lstrip().startswith(";")
    ]
    assert instructions[:2] == [read, "ClearErrors"]
    assert (installer + header).count(read) == 1
    assert "Var VitalsAutostart\n" in installer

    install = installer.split("Section Install\n", 1)[1].split("SectionEnd", 1)[0]
    copy_binary = 'File "${MAINBINARYSRCPATH}"'
    postinstall = "\n".join((
        "  !ifmacrodef NSIS_HOOK_POSTINSTALL",
        "    !insertmacro NSIS_HOOK_POSTINSTALL",
        "  !endif",
    ))
    assert install.index(copy_binary) < install.index(postinstall)
    assert f"  ${{EndIf}}\n\n{postinstall}\n\n  ; Auto close" in install
    assert installer.count("!insertmacro NSIS_HOOK_POSTINSTALL") == 1

    hook = header.split("!macro NSIS_HOOK_POSTINSTALL\n", 1)[1].split("!macroend", 1)[0]
    background_arg = re.search(r'pub const BACKGROUND_ARG: &str = "([^"]+)";', autostart)[1]
    command = rf'"$INSTDIR\${{MAINBINARYNAME}}.exe" {background_arg}'
    write = f"WriteRegStr {run_value} '{command}'"
    assert f'${{If}} $VitalsAutostart != ""\n    ClearErrors\n    {write}\n    ${{If}} ${{Errors}}' in hook
    warning = header.split("!macro VitalsWarnAutostart\n", 1)[1].split("!macroend", 1)[0]
    assert "!insertmacro VitalsWarnAutostart" in hook
    assert 'DetailPrint "$(VitalsAutostartFailed)"' in warning
    assert 'MessageBox MB_OK|MB_ICONEXCLAMATION "$(VitalsAutostartFailed)"' in warning
    assert hook.index(write) < hook.index(r'DeleteRegValue HKCU "Software\Vitals" "PendingAutostart"')
    assert "Abort" not in hook and "Quit" not in hook
    assert hook.rindex("ClearErrors") > hook.index(write)
    assert (installer + header).count(f"WriteRegStr {run_value}") == 1
    assert not re.search(r"^\s*(?:WriteReg\w+|DeleteReg\w+).*StartupApproved", installer + header, re.M | re.I)

    uninstall = installer.split("Section Uninstall\n", 1)[1].split("SectionEnd", 1)[0]
    assert f"  ${{If}} $UpdateMode <> 1\n    DeleteRegValue {run_value}\n  ${{EndIf}}" in uninstall


def test_nsis_guards_expand_to_valid_powershell(tmp_path):
    tool = Path(os.environ["LOCALAPPDATA"]) / "tauri/NSIS/makensis.exe"
    if not tool.exists():
        pytest.skip("NSIS is not installed")
    fixture = tmp_path / "fixture.nsi"
    fixture.write_text(f'''Unicode true
!include MUI2.nsh
!include LogicLib.nsh
Var PassiveMode
!include "{HOOK}"
Name "Hook test"
OutFile "{tmp_path / 'test.exe'}"
RequestExecutionLevel user
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"
Section
  !insertmacro VitalsCheckUpgrade "$INSTDIR" "1"
  !insertmacro NSIS_HOOK_PREINSTALL
  WriteUninstaller "$TEMP\\fixture-unused.exe"
SectionEnd
Section "Uninstall"
  !insertmacro NSIS_HOOK_PREUNINSTALL
SectionEnd
''', encoding="utf-8-sig")
    result = subprocess.run([tool, "/V4", fixture], capture_output=True, check=True)
    assert b"warning 7025" not in result.stdout and b"warning 6030" not in result.stdout
    header = HOOK.read_text(encoding="utf-8")
    maintenance = (TAURI / "windows/installer.nsi").read_text(encoding="utf-8").split("  reinst_uninstall:", 1)[1]
    assert maintenance.index("!insertmacro VitalsCheckUpgrade") < maintenance.index("ExecWait")
    check = header.split("!macro VitalsCheckUpgrade", 1)[1].split("!macroend", 1)[0]
    assert "ExecutablePath -eq $$desktop" in check
    assert check.index("$PassiveMode != 1") < check.index("MessageBox") < check.index("Quit")
    stop = header.split("!macro VitalsStopInstalledProcesses", 1)[1].split("!macroend", 1)[0]
    extract = re.search(r'^\s*File "/oname=\$PLUGINSDIR\\vitals-stop\.ps1"', stop, re.M)
    run = re.search(r'^\s*nsExec::\w+ .*powershell\.exe".* -File "\$PLUGINSDIR\\vitals-stop\.ps1"', stop, re.M)
    assert extract and run and extract.end() < run.start()

    for _, argument in re.findall(r"""^\s*nsExec::\w+ (['"\x60])(.*?)\1[ \t]*$""", header, re.M | re.S):
        assert len(argument.replace("$$", "$").replace("\\\n", " ")) < 1024  # NSIS_MAX_STRLEN

    scripts = [HOOK.with_name("vitals-stop.ps1").read_text(encoding="utf-8")]
    scripts.extend(nsis_inline_commands(header))
    for script in scripts:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$errors=$null; [void][Management.Automation.Language.Parser]::ParseInput("
            "[Console]::In.ReadToEnd(),[ref]$null,[ref]$errors); exit $errors.Count"],
            input=script, text=True, capture_output=True)
        assert result.returncode == 0


def test_nsis_version_gates_in_windows_powershell():
    header = HOOK.read_text(encoding="utf-8")
    versions = ", ".join(f"'{version}'" for version, _ in UPGRADE_VERSIONS)
    expected = {version: str(blocked) for version, blocked in UPGRADE_VERSIONS}
    powershell_32 = Path(os.environ["SystemRoot"]) / "SysWOW64/WindowsPowerShell/v1.0/powershell.exe"
    powershell = powershell_32 if powershell_32.is_file() else "powershell.exe"
    for gate, command in zip(("upgrade check", "stop precheck"), nsis_inline_commands(header)):
        # Evaluate the shipped condition without querying or stopping any process.
        condition = re.search(r"\.ProductVersion;\s*if \((.*?)\) \{ exit 1 \}", command)
        assert condition is not None, gate
        script = (
            "$ErrorActionPreference = 'Stop'; "
            f"foreach ($v in @({versions})) {{ [bool]({condition[1]}) }}"
        )
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                                text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        actual = dict(zip(expected, result.stdout.splitlines(), strict=True))
        assert actual == expected, gate


def test_msi_links_guard_before_install_validation(tmp_path):
    wix = Path(os.environ["LOCALAPPDATA"]) / "tauri/WixTools314"
    if not (wix / "candle.exe").exists():
        pytest.skip("WiX is not installed")
    config = json.loads((TAURI / "tauri.windows.conf.json").read_text())["bundle"]["windows"]["wix"]
    fragment = TAURI / config["fragmentPaths"][0]
    # Bundle a tiny binary through the installed CLI. Tauri renders its actual
    # product and resolves the configured fragment and group itself.
    cli = TAURI.parent / "node_modules/@tauri-apps/cli/tauri.js"
    if not cli.is_file():
        pytest.skip("Desktop Tauri CLI is not installed")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/main.rs").write_text("fn main() {}")
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname="vitals-desktop"\nversion="3.5.0"\nedition="2021"\n')
    binary = tmp_path / "target/release/vitals-desktop.exe"
    binary.parent.mkdir(parents=True)
    shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32/where.exe", binary)
    shutil.copyfile(TAURI / "icons/icon.ico", tmp_path / "icon.ico")
    wix_config = {**config, "fragmentPaths": [str(fragment)]}
    nsis_config = {"template": str(TAURI / "windows/installer.nsi"), "installerHooks": str(HOOK),
                   "languages": ["English", "SimpChinese"]}
    (tmp_path / "tauri.conf.json").write_text(json.dumps({
        "productName": "Vitals", "version": "3.5.0", "identifier": "org.vitals.desktop",
        "bundle": {"active": True, "icon": ["icon.ico"], "windows": {
            "webviewInstallMode": {"type": "skip"}, "wix": wix_config, "nsis": nsis_config}},
    }))
    bundle = ["node", cli, "bundle", "--ci", "--no-sign", "--no-binary-patching", "--bundles"]
    env = {**os.environ, "CARGO_TARGET_DIR": str(binary.parent.parent), "CARGO_NET_OFFLINE": "true"}
    result = subprocess.run([*bundle, "msi"], cwd=tmp_path, env=env, capture_output=True)
    if result.returncode and b"LGHT0217" in result.stderr and b"Installer Service could not be accessed" in result.stderr:
        # Restricted Windows runners cannot run ICEs. Still link the actual
        # Tauri objects and UI, then inspect the resulting MSI below.
        source = binary.parent / "wix/x64"
        msi = tmp_path / "linked.msi"
        subprocess.run([wix / "light.exe", "-nologo", "-sval", "-ext", wix / "WixUIExtension.dll",
                        "-ext", wix / "WixUtilExtension.dll", "-cultures:en-us", "-loc", "locale.wxl",
                        "-out", msi, "main.wixobj", "upgrade-guard.wixobj"], cwd=source, check=True)
    else:
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        msi, = binary.parent.glob("bundle/msi/*.msi")
    subprocess.run([*bundle, "nsis"], cwd=tmp_path, env=env, check=True)
    assert list(binary.parent.glob("bundle/nsis/*.exe"))
    subprocess.run([wix / "dark.exe", "-nologo", msi, "linked.wxs"], cwd=tmp_path, check=True)
    ns = {"w": "http://schemas.microsoft.com/wix/2006/wi"}
    linked = ET.parse(tmp_path / "linked.wxs")
    component = linked.find(".//w:Component[@Id='Path']", ns).get("Guid").strip("{}").upper()
    assert component in fragment.read_text() and component in (TAURI / "windows/installer.nsi").read_text()
    assert linked.find(".//w:InstallExecuteSequence/w:Custom[@Action='VitalsCheckLegacyDesktop']", ns) is not None
    assert linked.find(".//w:Property[@Id='MSIRESTARTMANAGERCONTROL']", ns).get("Value") == "DisableShutdown"
