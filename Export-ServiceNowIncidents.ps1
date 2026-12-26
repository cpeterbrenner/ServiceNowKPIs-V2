<#
.SYNOPSIS
    Extracts incidents from ServiceNow to CSV (Chrome session), then upserts into
    local Delta Lake / Parquet for Power BI.

.DESCRIPTION
    Daily mode (default) filters:
      - Assignment Group = AAES - North America - User IT Workplace (configurable)
      - Updated (sys_updated_on) >= current date - 7 days
      - Opened By is not Guest Guest, unless short description contains BSP New Hire Equipment Request
      - Assigned To is one of -AssignedTo, or is empty
      - Company is blank, or the company name does not start with BSI and does not
        contain the excluded company names in scripts/ServiceNowExtractFilter.ps1

    Downloads land in -DownloadDir as incident.csv, are processed into Delta +
    Parquet by scripts/process_servicenow_data.py, then the staging CSV is
    archived under Data/archive/.

    Use -Mode Full for a one-off historical extract (opened_at last 24 months)
    without the 7-day Updated filter; still applies the opened-by, Assigned To,
    and company filters.

.PARAMETER Mode
    Daily (default) or Full.

.EXAMPLE
    .\Export-ServiceNowIncidents.ps1
#>
[CmdletBinding()]
param(
    [ValidateSet('Daily', 'Full')]
    [string]$Mode = 'Daily',

    [string]$InstanceUrl = 'https://assaabloy.service-now.com',

    [string]$AssignmentGroup = 'AAES - North America - User IT Workplace',

    [string[]]$AssignedTo = @(
        'Stephanie Lawler'
        'Marcus Menasce'
        'Horacio Rodriguez'
        'Jor-el Taylor'
        'Jose Gallegos Sanchez'
        'Billy Staton'
        'Rodney Woodson'
    ),

    [string]$DownloadDir = 'C:\Users\pebren\Development\ServiceNow-KPI-V2\Data',

    [string]$PythonExe = 'python',

    [switch]$SkipProcess
)

$ErrorActionPreference = 'Stop'

$fields = @(
    'number'
    'opened_at'
    'incident_state'
    'category'
    'short_description'
    'opened_by'
    'caller_id'
    'assignment_group'
    'active'
    'assigned_to'
    'calendar_duration'
    'business_stc'
    'reopened_time'
    'reopened_by'
    'calendar_stc'
    'u_time_reported'
    'activity_due'
    'u_application'
    'business_duration'
    'u_business_process'
    'contact_type'
    'child_incidents'
    'close_code'
    'closed_at'
    'closed_by'
    'company'
    'u_component'
    'cmdb_ci'
    'u_mi_contact_person'
    'sys_created_on'
    'sys_created_by'
    'u_division'
    'task_effective_number'
    'reassignment_count'
    'u_mi_users_impacted'
    'impact'
    'u_incident_related_to_company'
    'u_mi_business_critical'
    'u_mi_production_environment_affected'
    'location'
    'u_note'
    'u_offering_reassignment_count'
    'u_rpt_open_duration_test'
    'parent_incident'
    'priority'
    'u_received_from'
    'reopen_count'
    'resolved_at'
    'resolved_by'
    'business_service'
    'service_offering'
    'severity'
    'state'
    'subcategory'
    'u_service'
    'u_svc_comp'
    'sys_updated_on'
    'sys_updated_by'
    'sys_mod_count'
    'upon_approval'
    'upon_reject'
    'urgency'
)

$instance = $InstanceUrl.TrimEnd('/')
$repoRoot = $PSScriptRoot
. (Join-Path $repoRoot 'scripts\ServiceNowExtractFilter.ps1')

$assignedToClause = (@('assigned_toISEMPTY') + ($AssignedTo | ForEach-Object { "assigned_to.name=$_" })) -join '^OR'

if ($Mode -eq 'Daily') {
    $updatedOnOrAfter = (Get-Date).Date.AddDays(-7)
    $updatedOnOrAfterStr = $updatedOnOrAfter.ToString('yyyy-MM-dd HH:mm:ss')
    $baseClause = "assignment_group.name=$AssignmentGroup^sys_updated_on>=$updatedOnOrAfterStr"
    $query = [uri]::EscapeDataString((Get-ServiceNowExtractQuery -BaseClause $baseClause -AssignedToClause $assignedToClause))
    Write-Host "Daily filter: assignment_group='$AssignmentGroup'; sys_updated_on >= $updatedOnOrAfterStr; opened_by != Guest Guest unless short description contains BSP New Hire Equipment Request; assigned_to empty or in: $($AssignedTo -join ', '); company blank or name does not start with BSI and does not contain excluded companies"
}
else {
    $currentMonthStart = Get-Date -Year (Get-Date).Year -Month (Get-Date).Month -Day 1 -Hour 0 -Minute 0 -Second 0
    $openedOnOrAfter = $currentMonthStart.AddMonths(-24)
    $openedOnOrAfterStr = $openedOnOrAfter.ToString('yyyy-MM-dd HH:mm:ss')
    $baseClause = "assignment_group.name=$AssignmentGroup^opened_at>=$openedOnOrAfterStr"
    $query = [uri]::EscapeDataString((Get-ServiceNowExtractQuery -BaseClause $baseClause -AssignedToClause $assignedToClause))
    Write-Host "Full filter: assignment_group='$AssignmentGroup'; opened_at >= $openedOnOrAfterStr; opened_by != Guest Guest unless short description contains BSP New Hire Equipment Request; assigned_to empty or in: $($AssignedTo -join ', '); company blank or name does not start with BSI and does not contain excluded companies"
}

$exportUrl = "$instance/incident_list.do?CSV&sysparm_query=$query&sysparm_fields=$($fields -join ',')"

$chromeCandidates = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
    "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
)
$chrome = $chromeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chrome) {
    $chrome = (Get-Command chrome.exe -ErrorAction SilentlyContinue).Source
}
if (-not $chrome) {
    throw 'Google Chrome was not found. Install Chrome or update the paths in this script.'
}

Write-Host 'Opening ServiceNow in Chrome so you can sign in (skip if already signed in)...'
Start-Process -FilePath $chrome -ArgumentList "$instance/sp"
Read-Host 'Once the ServiceNow portal has loaded and you are signed in, press Enter to start the export'

if (-not (Test-Path $DownloadDir)) {
    New-Item -ItemType Directory -Path $DownloadDir -Force | Out-Null
}

$downloadsFolder = Join-Path $env:USERPROFILE 'Downloads'
$destination = Join-Path $DownloadDir 'incident.csv'
$downloaded = Invoke-ServiceNowChromeCsvDownload `
    -ChromePath $chrome `
    -ExportUrl $exportUrl `
    -DownloadsFolder $downloadsFolder `
    -DestinationPath $destination `
    -Label "incident export ($Mode)"

if (-not $downloaded) {
    Write-Warning 'If the download is still running, move the file into the Data folder manually and run process_servicenow_data.py.'
    return
}

if ($SkipProcess) {
    Write-Host 'SkipProcess set; not running Delta/Parquet upsert.'
    return
}

$processor = Join-Path $repoRoot 'scripts\process_servicenow_data.py'
if (-not (Test-Path $processor)) {
    throw "Processor not found: $processor"
}

$filterArgs = @('--assignment-group', $AssignmentGroup)
foreach ($person in $AssignedTo) {
    $filterArgs += @('--assigned-to', $person)
}

if ($Mode -eq 'Full') {
    & $PythonExe $processor --mode full --table incident --data-dir $DownloadDir --csv $destination @filterArgs
    if ($LASTEXITCODE -ne 0) {
        throw "process_servicenow_data.py failed with exit code $LASTEXITCODE"
    }
    Write-Host 'Incident full extract rebuilt Delta Lake and Parquet snapshot.'
    return
}

# Reconcile currently-active tickets in local Delta/Parquet that did not return
# in the 7-day Daily CSV (e.g. reassigned outside the tracked staff/group or closed).
$missingActive = @(& $PythonExe $processor --mode list-missing-active --table incident --data-dir $DownloadDir --csv $destination @filterArgs)
if ($LASTEXITCODE -ne 0) {
    throw "process_servicenow_data.py (list-missing-active) failed with exit code $LASTEXITCODE"
}
$missingActive = @($missingActive | ForEach-Object { "$_".Trim() } | Where-Object { $_ })

$reconcileArgs = @()
if ($missingActive.Count -gt 0) {
    Write-Host "Reconciling $($missingActive.Count) active incident(s) not returned in the 7-day export..."
    $chunkSize = 80
    $batchIndex = 0
    for ($i = 0; $i -lt $missingActive.Count; $i += $chunkSize) {
        $batchIndex++
        $end = [Math]::Min($i + $chunkSize - 1, $missingActive.Count - 1)
        $chunk = $missingActive[$i..$end]
        $reconcileQuery = [uri]::EscapeDataString((Get-ServiceNowReconcileQuery -Numbers $chunk))
        $reconcileUrl = "$instance/incident_list.do?CSV&sysparm_query=$reconcileQuery&sysparm_fields=$($fields -join ',')"
        $reconcileDest = Join-Path $DownloadDir "incident_reconcile_$batchIndex.csv"
        $recFile = Invoke-ServiceNowChromeCsvDownload `
            -ChromePath $chrome `
            -ExportUrl $reconcileUrl `
            -DownloadsFolder $downloadsFolder `
            -DestinationPath $reconcileDest `
            -Label "incident active-ticket reconciliation batch $batchIndex ($($chunk.Count) tickets)"
        if ($recFile) {
            $reconcileArgs += @('--reconcile-csv', $recFile)
        }
    }
}

& $PythonExe $processor --mode daily --table incident --data-dir $DownloadDir --csv $destination @filterArgs @reconcileArgs
if ($LASTEXITCODE -ne 0) {
    throw "process_servicenow_data.py failed with exit code $LASTEXITCODE"
}

Write-Host 'Incident extract processed into Delta Lake and Parquet snapshot.'
