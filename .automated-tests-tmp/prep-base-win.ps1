$ErrorActionPreference = 'Stop'
Import-Module WebAdministration

# 1. Remove the workshop's own FTP site and temp user: every box spec plants its own.
Get-WebSite | Where-Object { $_.Name -like '*Workshop FTP*' } | ForEach-Object {
    Remove-WebSite -Name $_.Name
    Write-Output "removed site $($_.Name)"
}
Get-WebSite | Where-Object { $_.bindings.Collection.bindingInformation -match ':21:' } | ForEach-Object {
    Remove-WebSite -Name $_.Name
    Write-Output "removed ftp-bound site $($_.Name)"
}
if (Get-LocalUser -Name tzu -ErrorAction SilentlyContinue) {
    Remove-LocalUser -Name tzu
    Write-Output 'removed user tzu'
}

# 2. Edge blocks sysprep generalize with 0x3cf2 (docs/usage-people.md § Windows step 3).
Get-AppxPackage -AllUsers -Name '*MicrosoftEdge*' | ForEach-Object {
    try { Remove-AppxPackage -Package $_.PackageFullName -AllUsers } catch { Write-Output "appx $($_.PackageFullName): $($_.Exception.Message)" }
}
Get-AppxProvisionedPackage -Online | Where-Object { $_.DisplayName -like '*Edge*' } | ForEach-Object {
    try { Remove-AppxProvisionedPackage -Online -PackageName $_.PackageName | Out-Null } catch { Write-Output "prov $($_.PackageName): $($_.Exception.Message)" }
}
$left = @(Get-AppxPackage -AllUsers -Name '*MicrosoftEdge*').Count
Write-Output "edge packages left: $left"

# 3. A clean answer file. The workshop's cached one is marked wasPassProcessed, so Setup skips
#    specialize/oobeSystem and the clone stops at an interactive OOBE screen (IMAGE_STATE_UNDEPLOYABLE).
$unattend = @'
<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
      <ComputerName>*</ComputerName>
      <TimeZone>UTC</TimeZone>
    </component>
  </settings>
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <NetworkLocation>Work</NetworkLocation>
        <ProtectYourPC>3</ProtectYourPC>
        <SkipMachineOOBE>true</SkipMachineOOBE>
        <SkipUserOOBE>true</SkipUserOOBE>
      </OOBE>
    </component>
  </settings>
</unattend>
'@
# Strip any inherited processed markers so Setup runs both passes on the next boot.
Set-Content -Path 'C:\Windows\Panther\unattend.xml' -Value $unattend -Encoding UTF8
Set-Content -Path 'C:\Windows\Panther\unattend-sysprep.xml' -Value $unattend -Encoding UTF8
(Select-String -Path 'C:\Windows\Panther\unattend-sysprep.xml' -Pattern 'wasPassProcessed').Count | ForEach-Object { Write-Output "processed markers: $_" }

# 4. Seal.
$log = 'C:\Windows\System32\Sysprep\Panther\sysprep.log'
Start-Process -FilePath "$env:windir\System32\Sysprep\sysprep.exe" `
    -ArgumentList '/generalize','/oobe','/shutdown','/unattend:C:\Windows\Panther\unattend-sysprep.xml' `
    -Wait -PassThru | ForEach-Object { Write-Output "sysprep exit: $($_.ExitCode)" }
if (Test-Path 'C:\Windows\System32\Sysprep\Sysprep_succeeded.tag') { Write-Output 'sypsrep-succeeded-tag: present' }
if (Test-Path $log) { Get-Content $log -Tail 8 | ForEach-Object { Write-Output "log: $_" } }
