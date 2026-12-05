try {
    $desktop = Join-Path $env:VITALS_NSIS_INSTALL_DIR 'vitals-desktop.exe'
    $hub = Join-Path $env:VITALS_NSIS_INSTALL_DIR 'vitals-hub.exe'
    $filter = "Name = 'vitals-desktop.exe' OR Name = 'vitals-hub.exe'"
    $installed = {
        Get-CimInstance Win32_Process -Filter $filter -ErrorAction Stop |
            Where-Object { $_.ExecutablePath -eq $desktop -or $_.ExecutablePath -eq $hub }
    }

    foreach ($process in (& $installed | Sort-Object Name)) {
        $p = Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue
        if ($p) {
            try {
                $null = $p.Handle
                # A 32-bit PowerShell process needs CIM to read a 64-bit executable's path.
                $path = (Get-CimInstance Win32_Process -Filter ("ProcessId = " + $process.ProcessId) -ErrorAction SilentlyContinue).ExecutablePath
                if ($path -eq $desktop -or $path -eq $hub) {
                    $p.Kill()
                }
            } catch {
                # The process may have exited. The poll below checks what remains.
            } finally {
                $p.Dispose()
            }
        }
    }

    for ($i = 0; $i -lt 10; $i++) {
        if (-not (& $installed)) { exit 0 }
        Start-Sleep -Milliseconds 500
    }
    if (& $installed) { throw 'Vitals is still running in the install directory.' }
    exit 0
} catch {
    Write-Output $_.Exception.Message
    exit 1
}
