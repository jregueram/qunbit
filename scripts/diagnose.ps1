Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors
Get-CimInstance Win32_ComputerSystem | Select-Object Manufacturer,Model,TotalPhysicalMemory | Format-List
Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,OSArchitecture | Format-List
Get-CimInstance Win32_VideoController | Select-Object Name | Format-List
Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'" | Select-Object Size,FreeSpace | Format-List
foreach ($item in 'git','python','uv','java','javac','gradle','adb','docker','cargo') {
    $cmd=Get-Command $item -ErrorAction SilentlyContinue
    if ($cmd) { Write-Output "$item $($cmd.Source)" } else { Write-Output "$item ausente del PATH" }
}
