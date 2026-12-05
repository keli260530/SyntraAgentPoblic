' Syntra · 100% 靜默無黑框啟動腳本（優先使用內建 runtime 或隔離 .venv，零寫死路徑）
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
currentDir = fso.GetParentFolderName(WScript.ScriptFullName)
localappdata = WshShell.ExpandEnvironmentStrings("%LOCALAPPDATA%")

If fso.FileExists(currentDir & "\Syntra.exe") And fso.FileExists(currentDir & "\runtime\Syntra.exe") Then
    WshShell.Run """" & currentDir & "\Syntra.exe""", 0, False
    WScript.Quit 0
End If

pythonwPath = ""
If fso.FileExists(currentDir & "\.venv\Scripts\pythonw.exe") Then
    pythonwPath = currentDir & "\.venv\Scripts\pythonw.exe"
ElseIf fso.FileExists(currentDir & "\runtime\Syntra.exe") Then
    pythonwPath = currentDir & "\runtime\Syntra.exe"
ElseIf fso.FileExists(currentDir & "\runtime\pythonw.exe") Then
    pythonwPath = currentDir & "\runtime\pythonw.exe"
ElseIf fso.FolderExists(localappdata & "\Programs\Python") Then
    Set pyRoot = fso.GetFolder(localappdata & "\Programs\Python")
    For Each subFolder In pyRoot.SubFolders
        If fso.FileExists(subFolder.Path & "\pythonw.exe") Then
            pythonwPath = subFolder.Path & "\pythonw.exe"
        End If
    Next
End If
If pythonwPath = "" Then
    pythonwPath = "pythonw.exe"
End If

' 0 = 徹底隱藏命令列黑框，完全在背景運行
WshShell.Run """" & pythonwPath & """ """ & currentDir & "\desktop_app.py""", 0, False
