Option Explicit
Dim sh, fso, repoDir, backendDir, pythonExe, startedAt, probeCleanupFailed
Dim port, baseUrl, command, launched
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
repoDir = fso.GetParentFolderName(WScript.ScriptFullName)
backendDir = fso.BuildPath(repoDir, "backend")
pythonExe = ResolvePythonW()
If pythonExe = "" Then
    MsgBox "Create backend\.venv or set TRIDEA_PYTHON to an approved Python executable with a pythonw.exe sibling.", vbCritical, "Tridea"
    WScript.Quit 2
End If
port = ConfiguredPort()
If port = 0 Then
    MsgBox "TRIDEA_PORT must be an integer from 1 to 65535.", vbCritical, "Tridea"
    WScript.Quit 2
End If
If Not fso.FileExists(fso.BuildPath(repoDir, "frontend\dist\index.html")) Then
    MsgBox "Build frontend first: npm --prefix frontend ci, then npm --prefix frontend run build.", vbCritical, "Tridea"
    WScript.Quit 2
End If
sh.CurrentDirectory = backendDir
sh.Environment("Process")("TRIDEA_FRONTEND_DIST") = backendDir & "\..\frontend\dist"
If Not HasProcessValue("TRIDEA_PENDING_DELETE_ENV_FILE") Then
    sh.Environment("Process")("TRIDEA_PENDING_DELETE_ENV_FILE") = fso.BuildPath(repoDir, ".env")
End If
baseUrl = "http://127.0.0.1:" & CStr(port)
startedAt = Timer
probeCleanupFailed = False
If Not ProbeHealth(port, "/api/health/live", False) Then
    If PortListening(port) Then
        MsgBox "Port is occupied or its identity is unknown. Existing processes were not touched.", vbCritical, "Tridea"
        WScript.Quit 1
    End If
    command = QuoteArg(pythonExe) & " -c " & QuoteArg("import uvicorn;uvicorn.run('app.main:app',host='127.0.0.1',port=" & CStr(port) & ",log_config=None,use_colors=False)")
    On Error Resume Next
    launched = sh.Run(command, 0, False)
    If Err.Number <> 0 Then
        MsgBox "Backend could not be started.", vbCritical, "Tridea"
        WScript.Quit 1
    End If
    On Error GoTo 0
End If
If Not WaitReady(port) Then
    MsgBox "Readiness deadline expired; backend remains alive for diagnosis. Existing processes were not stopped.", vbCritical, "Tridea"
    WScript.Quit 1
End If
sh.Run baseUrl, 1, False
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

Function HasProcessValue(name)
    Dim entry
    HasProcessValue = False
    For Each entry In sh.Environment("Process")
        If StrComp(Left(entry, Len(name) + 1), name & "=", vbTextCompare) = 0 Then
            HasProcessValue = True
            Exit Function
        End If
    Next
End Function

Function ResolvePythonW()
    Dim selected, candidate, name
    selected = sh.Environment("Process")("TRIDEA_PYTHON")
    ResolvePythonW = ""
    If selected = "" Then
        candidate = fso.BuildPath(backendDir, ".venv\Scripts\pythonw.exe")
    Else
        If InStr(selected, Chr(34)) > 0 Or InStr(selected, vbCr) > 0 Or InStr(selected, vbLf) > 0 Then Exit Function
        If StrComp(fso.GetAbsolutePathName(selected), Replace(selected, "/", "\"), vbTextCompare) <> 0 Then Exit Function
        name = LCase(fso.GetFileName(selected))
        If name <> "python.exe" And name <> "pythonw.exe" Then Exit Function
        candidate = fso.BuildPath(fso.GetParentFolderName(selected), "pythonw.exe")
    End If
    If fso.FileExists(candidate) Then ResolvePythonW = candidate
End Function

Function ConfiguredPort()
    Dim value, i, char
    ConfiguredPort = 0
    value = "8010"
    If HasProcessValue("TRIDEA_PORT") Then value = sh.Environment("Process")("TRIDEA_PORT")
    If Len(value) = 0 Or Len(value) > 5 Then Exit Function
    For i = 1 To Len(value)
        char = AscW(Mid(value, i, 1))
        If char < 48 Or char > 57 Then Exit Function
    Next
    If CLng(value) < 1 Or CLng(value) > 65535 Then Exit Function
    ConfiguredPort = CLng(value)
End Function

Function ProbeCommand(command, ceiling)
    Dim remaining, attempt, exec, status, probeStarted, cleanupStarted, exitCode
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
        MsgBox "Probe cleanup failed; refusing any further startup work.", vbCritical, "Tridea"
        WScript.Quit 1
    End If
End Function

Function ProbeHealth(p, endpoint, ready)
    Dim command
    ProbeHealth = False
    If probeCleanupFailed Then Exit Function
    command = QuoteArg(pythonExe) & " " & QuoteArg(backendDir & "\run_app.py")
    If ready Then
        command = command & " --health-probe ready "
    Else
        command = command & " --health-probe live "
    End If
    command = command & QuoteArg("http://127.0.0.1:" & CStr(p) & endpoint) & " --timeout 1"
    ProbeHealth = ProbeCommand(command, 2)
End Function

Function PortListening(p)
    PortListening = True
    If probeCleanupFailed Then Exit Function
    PortListening = Not ProbeCommand(QuoteArg(pythonExe) & " " & QuoteArg(backendDir & "\run_app.py") & " --port-free " & CStr(p), 2)
End Function

Function WaitReady(p)
    WaitReady = False
    If probeCleanupFailed Then Exit Function
    Do While ElapsedSince(startedAt) < 90
        If ProbeHealth(p, "/api/health/ready", True) Then
            WaitReady = True
            Exit Function
        End If
        If probeCleanupFailed Then Exit Function
        If ElapsedSince(startedAt) < 89.5 Then WScript.Sleep 500
    Loop
End Function
