' Silent launcher: starts run.bat completely hidden (no console window at all).
' Double-click this file for daily use.
' Startup failure? Use run_debug.bat to see console errors.
Option Explicit
Dim shell, fso, dirPath
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dirPath = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = dirPath
shell.Environment("PROCESS")("BMS_HIDDEN") = "1"
shell.Run "cmd /c """ & dirPath & "\run.bat""", 0, False
