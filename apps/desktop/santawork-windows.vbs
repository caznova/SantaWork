' SantaWork windowless launcher (double-click / Start Menu / shell:startup shortcut target).
' Runs santawork_desktop.py under pythonw.exe with window style 0 so no cmd.exe window ever appears.
Option Explicit
Dim fso, shell, here, root, pyw
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetParentFolderName(fso.GetParentFolderName(here))
pyw = root & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pyw) Then pyw = "pythonw.exe"
If shell.Environment("PROCESS")("SANTAWORK_ROOT") = "" Then shell.Environment("PROCESS")("SANTAWORK_ROOT") = root
shell.Run Chr(34) & pyw & Chr(34) & " " & Chr(34) & here & "\santawork_desktop.py" & Chr(34), 0, False
