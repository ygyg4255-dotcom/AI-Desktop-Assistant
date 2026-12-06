"""Re-audit R-1 / R-4: terminal_execute must ask for script write-and-run, persistence, installs,
process command lines, local-API calls, UNC paths and home-anchored wildcard/variable paths."""
import pytest

from src.agent import permissions as perm

ASK = [
    "Get-CimInstance Win32_Process | select CommandLine", "New-Item x.bat -Value hi", "git clean -fdx",
    "git reset --hard", "cp a b", "kill 123", "sp HKCU:\\x a b", "ii x.txt", "cscript x.vbs", "Start x.bat",
    ".\\x.bat", "pip install x", "npm i x", "Add-Type foo", "[Diagnostics.Process]::Start('calc')",
    "powershell -w hidden -nop -c hi", "curl http://127.0.0.1:5000/approvals", "iwr http://localhost:5000/x",
    # R-4: UNC behind -Param: / Provider:: prefixes, wildcard and variable-assembled secret paths
    "dir -Path:\\\\evil\\s", "gc -Path:\\\\evil@80\\x", "Get-Item FileSystem::\\\\evil\\x",
    "gc ~\\.s*h\\*", "$p='.ss'+'h'; gc ~\\$p\\config", "gc ('~\\.s'+'sh\\config')",
    # A-1: computed command names and fully-qualified .NET/COM delete / move / process start
    "$a='Rem';$b='ove-Item';&($a+$b) -Recurse C:/x", "$s='shut';& ($s+'down') /s /t 0", ".($a+$b) C:/x",
    "& (gcm R*-It*) C:/x -Recurse", "& (gcm Stop-Comp*)", "$ExecutionContext.InvokeCommand.InvokeScript('calc')",
    "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('C:/x','DeleteAllContents','DeletePermanently')",
    "(New-Object -ComObject Scripting.FileSystemObject).DeleteFolder('C:/x')",
    "[System.Diagnostics.Process]::Start('cmd','/c calc')", "[System.IO.Directory]::Delete('C:/x',$true)",
    # A-2: sc / ac aliases write a script, an interpreter or cmd /c then runs it
    "sc a.ps1 'calc'", "ac x.bat calc; cmd /c x.bat", "cmd /c a.bat", "pwsh -f a.ps1", "python a.py", "node a.js",
    "sc C:/Users/bob/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/a.bat calc", "sc stop spooler",
]
RUN = ["ipconfig", "dir", "Get-Process", "whoami", "ping 8.8.8.8", "python --version", "echo hi", "git status",
       "tasklist", "systeminfo", "Get-Date", "Get-ChildItem C:\\Users\\x\\Desktop", "type notes.txt",
       "sc query spooler", "node --version", "py -3 --version"]


@pytest.mark.parametrize("cmd", ASK)
def test_risky_commands_ask(cmd):
    assert perm.needs_approval_terminal_command(cmd)


@pytest.mark.parametrize("cmd", RUN)
def test_readonly_commands_still_run(cmd):
    assert not perm.needs_approval_terminal_command(cmd)
