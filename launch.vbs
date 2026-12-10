Option Explicit

Dim shell, fso, appDir, scriptPath, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

appDir = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = appDir & "\bootstrap.pyw"
shell.CurrentDirectory = appDir

On Error Resume Next
command = "pyw.exe -3 """ & scriptPath & """"
shell.Run command, 1, False
If Err.Number <> 0 Then
    Err.Clear
    command = "pythonw.exe """ & scriptPath & """"
    shell.Run command, 1, False
End If
If Err.Number <> 0 Then
    MsgBox "Python was not found. Install Python 3 and run Dark Mulling System again.", 48, "Dark Mulling System"
End If
