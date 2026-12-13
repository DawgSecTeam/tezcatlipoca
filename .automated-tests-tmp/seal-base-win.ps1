$ErrorActionPreference = 'Stop'
Remove-Item 'C:\Windows\System32\Sysprep\Sysprep_succeeded.tag' -ErrorAction SilentlyContinue
Start-Process -FilePath "$env:windir\System32\Sysprep\sysprep.exe" -ArgumentList '/generalize','/oobe','/shutdown','/unattend:C:\Windows\Panther\unattend-sysprep.xml'
Write-Output 'sysprep launched'
