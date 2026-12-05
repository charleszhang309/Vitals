"""Compile the native upgrade guards without running setup or stopping processes."""

from pathlib import Path
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET

import pytest


TAURI = Path(__file__).resolve().parents[2] / "desktop" / "src-tauri"
HOOK = TAURI / "windows" / "installer-hooks.nsh"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installer toolchains")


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
    assert "!define MUI_CUSTOMFUNCTION_GUIINIT VitalsCheckUpgrade" in header
    commands = re.findall(r'-Command "(.*?)"`', header, re.S)
    assert len(commands) == 3
    for command in commands:
        # NSIS must pass every PowerShell dollar sign literally.
        assert "$" not in command.replace("$$", "")
        script = command.replace("$$", "$").replace("\\\n", " ")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$errors=$null; [void][Management.Automation.Language.Parser]::ParseInput("
            "[Console]::In.ReadToEnd(),[ref]$null,[ref]$errors); exit $errors.Count"],
            input=script, text=True, capture_output=True)
        assert result.returncode == 0


def test_msi_links_guard_before_install_validation(tmp_path):
    wix = Path(os.environ["LOCALAPPDATA"]) / "tauri/WixTools314"
    if not (wix / "candle.exe").exists():
        pytest.skip("WiX is not installed")
    config = json.loads((TAURI / "tauri.windows.conf.json").read_text())["bundle"]["windows"]["wix"]
    fragment = TAURI / config["fragmentPaths"][0]
    group, = config["componentGroupRefs"]
    xml = ET.parse(fragment)
    ns = {"w": "http://schemas.microsoft.com/wix/2006/wi"}
    assert xml.find(".//w:Custom", ns).get("Before") == "InstallValidate"
    assert xml.find(".//w:Property[@Id='MSIRESTARTMANAGERCONTROL']", ns).get("Value") == "DisableShutdown"
    product = tmp_path / "fixture.wxs"
    product.write_text(f'''<Wix xmlns="{ns['w']}"><Product Id="*" Name="Guard test" Language="1033"
        Version="3.5.0" Manufacturer="Vitals" UpgradeCode="25177538-127E-47D1-B6B7-84BEC115E96C">
        <Package InstallerVersion="450" Compressed="yes"/><MediaTemplate/>
        <Directory Id="TARGETDIR" Name="SourceDir"><Directory Id="SystemFolder"/></Directory>
        <Feature Id="Main" Level="1"><ComponentGroupRef Id="{group}"/></Feature></Product></Wix>''')
    subprocess.run([wix / "candle.exe", "-nologo", product, fragment], cwd=tmp_path, check=True)
    subprocess.run([wix / "light.exe", "-nologo", "-sval", "-out", "fixture.msi", "fixture.wixobj", fragment.stem + ".wixobj"],
                   cwd=tmp_path, check=True)
    subprocess.run([wix / "dark.exe", "-nologo", "fixture.msi", "linked.wxs"], cwd=tmp_path, check=True)
    linked = ET.parse(tmp_path / "linked.wxs")
    assert linked.find(".//w:InstallExecuteSequence/w:Custom[@Action='VitalsCheckLegacyDesktop']", ns) is not None
    assert linked.find(".//w:Property[@Id='MSIRESTARTMANAGERCONTROL']", ns).get("Value") == "DisableShutdown"
