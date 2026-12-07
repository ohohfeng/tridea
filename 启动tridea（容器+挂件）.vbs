Option Explicit
Dim sh, fso, repoDir, widgetDir, electron, composeFile, startedAt, probeCleanupFailed
Dim ok, result, launchError, configured
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
repoDir = fso.GetParentFolderName(WScript.ScriptFullName)
widgetDir = fso.BuildPath(repoDir, "widget")
electron = fso.BuildPath(widgetDir, "node_modules\electron\dist\electron.exe")
composeFile = fso.BuildPath(repoDir, "compose.yml")
If Not fso.FileExists(composeFile) Or Not fso.FileExists(electron) Or Not fso.FileExists(fso.BuildPath(widgetDir, "electron\main.cjs")) Or Not fso.FileExists(fso.BuildPath(widgetDir, "dist\index.html")) Then
    MsgBox "Prepare public compose.yml and build the widget with npm --prefix widget ci and npm --prefix widget run build.", vbCritical, "Tridea"
    WScript.Quit 2
End If
configured = sh.Environment("Process")("TRIDEA_PORT")
If configured <> "" And configured <> "8010" Then
    MsgBox "compose.yml publishes loopback port 8010. Review that file before selecting another port.", vbCritical, "Tridea"
    WScript.Quit 2
End If
sh.CurrentDirectory = repoDir
startedAt = Timer
probeCleanupFailed = False
ok = ProbeReady()
If Not ok Then
    ' This uses the public same-tree Compose file and its own project/volume.
    ' No existing process or container is stopped. Docker errors surface in ps.
    On Error Resume Next
    result = sh.Run("docker compose -p tridea-preview -f " & QuoteArg(composeFile) & " up --build -d", 0, False)
    launchError = Err.Number
    Err.Clear
    On Error GoTo 0
    If launchError <> 0 Then
        MsgBox "Docker Compose could not be started. Check Docker and the public compose.yml.", vbCritical, "Tridea"
        WScript.Quit 1
    End If
    Do While ElapsedSince(startedAt) < 90
        ok = ProbeReady()
        If ok Then Exit Do
        If ElapsedSince(startedAt) < 89.5 Then WScript.Sleep 500
    Loop
End If
If Not ok Then
    MsgBox "Tridea is not structurally ready. Widget startup is blocked; inspect docker compose -p tridea-preview ps.", vbCritical, "Tridea"
    WScript.Quit 1
End If
sh.Environment("Process")("TRIDEA_UI_URL") = "http://127.0.0.1:8010"
sh.Run """" & electron & """ " & QuoteArg(widgetDir), 1, False
WScript.Quit 0

Function ElapsedSince(started)
    Dim elapsed
    elapsed = Timer - started
    If elapsed < 0 Then elapsed = elapsed + 86400
    ElapsedSince = elapsed
End Function

Function QuoteArg(value)
    QuoteArg = Chr(34) & Replace(CStr(value), Chr(34), Chr(34) & Chr(34)) & Chr(34)
End Function

Function ReadyPredicate()
    ReadyPredicate = "($j -is [System.Management.Automation.PSCustomObject] -and " & _
        "$j.app -is [string] -and $j.app -ceq 'Tridea' -and " & _
        "$j.status -is [string] -and $j.status -ceq 'ok' -and " & _
        "$j.ready -is [bool] -and $j.ready -eq $true -and " & _
        "$j.db -is [System.Management.Automation.PSCustomObject] -and " & _
        "$j.db.state -is [string] -and $j.db.state -ceq 'ok')"
End Function

Function ProbeReady()
    Dim script, command
    ProbeReady = False
    If probeCleanupFailed Then Exit Function
    script = "$ErrorActionPreference='Stop';Add-Type -AssemblyName System.Net.Http;" & _
        "$handler=New-Object System.Net.Http.HttpClientHandler;$handler.UseProxy=$false;" & _
        "$client=New-Object System.Net.Http.HttpClient($handler);" & _
        "$cts=New-Object System.Threading.CancellationTokenSource;$cts.CancelAfter(1500);$response=$null;" & _
        "try{$response=$client.GetAsync('http://127.0.0.1:8010/api/health/ready'," & _
        "[System.Net.Http.HttpCompletionOption]::ResponseContentRead,$cts.Token).GetAwaiter().GetResult();" & _
        "$body=$response.Content.ReadAsStringAsync().GetAwaiter().GetResult();" & _
        "$j=ConvertFrom-Json -InputObject $body -ErrorAction Stop;" & _
        "if($response.StatusCode -eq 200 -and " & ReadyPredicate() & "){exit 0};exit 1" & _
        "}catch{exit 1}finally{if($null -ne $response){$response.Dispose()};$cts.Dispose();$client.Dispose();$handler.Dispose()}"
    command = "powershell.exe -NoProfile -NonInteractive -Command " & QuoteArg(script)
    ProbeReady = ProbeCommand(command, 2)
End Function

Function ProbeCommand(command, ceiling)
    Dim exec, remaining, attempt, probeStarted, status, cleanupStarted, exitCode
    ProbeCommand = False
    If probeCleanupFailed Then Exit Function
    remaining = 90 - ElapsedSince(startedAt)
    If remaining <= 0 Then Exit Function
    attempt = ceiling
    If attempt > remaining Then attempt = remaining
    On Error Resume Next
    Set exec = sh.Exec(command)
    If Err.Number <> 0 Then
        Err.Clear
        On Error GoTo 0
        Exit Function
    End If
    probeStarted = Timer
    status = exec.Status
    Do While status = 0 And ElapsedSince(probeStarted) < attempt
        WScript.Sleep 10
        status = exec.Status
        If Err.Number <> 0 Then Exit Do
    Loop
    If status = 1 And Err.Number = 0 Then
        exitCode = exec.ExitCode
        If Err.Number = 0 Then ProbeCommand = (exitCode = 0)
        On Error GoTo 0
        Exit Function
    End If
    Err.Clear
    exec.Terminate
    If Err.Number <> 0 Then probeCleanupFailed = True
    Err.Clear
    cleanupStarted = Timer
    status = exec.Status
    Do While status = 0 And ElapsedSince(cleanupStarted) < 0.5
        If Err.Number <> 0 Then
            probeCleanupFailed = True
            Exit Do
        End If
        WScript.Sleep 10
        status = exec.Status
    Loop
    If Err.Number <> 0 Or status <> 1 Then probeCleanupFailed = True
    Err.Clear
    On Error GoTo 0
    If probeCleanupFailed Then
        MsgBox "Probe cleanup failed; widget startup is blocked.", vbCritical, "Tridea"
        WScript.Quit 1
    End If
End Function
