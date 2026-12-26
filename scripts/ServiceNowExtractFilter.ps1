# Shared ServiceNow encoded-query fragments for incident and requested-item extracts.
# Date / assignment-group / assigned-to clauses stay in the caller scripts.

$script:BspNewHireShortDescription = 'BSP New Hire Equipment Request'
$script:ExcludeCompanyContains = @(
    'M.C.F. Equipment'
    'Lenworth Building Services'
    'Nex Industries Supplies'
    'Dock & Door Holding'
    'Mar-Lin Distributing'
    'SDA Sales US'
    'J. H. Enterprises'
)

function Get-ServiceNowOpenedByClause {
    # Keep non-Guest tickets, plus Guest Guest rows whose short description is a BSP new-hire request.
    return "opened_by.name!=Guest Guest^ORshort_descriptionLIKE$script:BspNewHireShortDescription"
}

function Get-ServiceNowCompanyNameExclusions {
    # Encoded queries have no reliable NOT STARTSWITH operator. Named-company
    # contains exclusions are applied here; startswith BSI is enforced in
    # process_servicenow_data.py and the Power Query model filters.
    $parts = @()
    foreach ($name in $script:ExcludeCompanyContains) {
        $parts += "company.nameNOT LIKE$name"
    }
    return ($parts -join '^')
}

function Get-ServiceNowExtractQuery {
    param(
        [Parameter(Mandatory = $true)]
        [string]$BaseClause,

        [Parameter(Mandatory = $true)]
        [string]$AssignedToClause
    )

    $openedByClause = Get-ServiceNowOpenedByClause
    $companyExclusions = Get-ServiceNowCompanyNameExclusions

    # ^OR binds tighter than ^, so keep the Guest/BSP pair adjacent.
    # Blank companies skip name exclusions; named companies must pass startswith + contains rules.
    $blankCompanyQuery = "$BaseClause^$openedByClause^$AssignedToClause^companyISEMPTY^ORDERBYnumber"
    $namedCompanyQuery = "$BaseClause^$openedByClause^$AssignedToClause^companyISNOTEMPTY^$companyExclusions^ORDERBYnumber"
    return "$blankCompanyQuery^NQ$namedCompanyQuery"
}

function Get-ServiceNowReconcileQuery {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Numbers
    )

    $cleaned = @($Numbers | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($cleaned.Count -eq 0) {
        throw 'Get-ServiceNowReconcileQuery requires at least one ticket number.'
    }
    return "numberIN$($cleaned -join ',')^ORDERBYnumber"
}

function Invoke-ServiceNowChromeCsvDownload {
    param(
        [Parameter(Mandatory = $true)]
        [string]$ChromePath,

        [Parameter(Mandatory = $true)]
        [string]$ExportUrl,

        [Parameter(Mandatory = $true)]
        [string]$DownloadsFolder,

        [Parameter(Mandatory = $true)]
        [string]$DestinationPath,

        [Parameter(Mandatory = $true)]
        [string]$Label,

        [int]$TimeoutSeconds = 600
    )

    $before = @{}
    Get-ChildItem -Path $DownloadsFolder -Filter '*.csv' -File -ErrorAction SilentlyContinue |
        ForEach-Object { $before[$_.FullName] = $true }
    $startTime = (Get-Date).AddSeconds(-1)

    Write-Host "Opening $Label in Chrome..."
    Start-Process -FilePath $ChromePath -ArgumentList $ExportUrl

    Write-Host 'Waiting for the download to complete...'
    $newFile = $null

    while (((Get-Date) - $startTime).TotalSeconds -lt $TimeoutSeconds) {
        Start-Sleep -Seconds 2

        $inProgress = Get-ChildItem -Path $DownloadsFolder -Filter '*.crdownload' -File -ErrorAction SilentlyContinue
        if ($inProgress) { continue }

        $candidate = Get-ChildItem -Path $DownloadsFolder -Filter '*.csv' -File -ErrorAction SilentlyContinue |
            Where-Object { -not $before.ContainsKey($_.FullName) -and $_.LastWriteTime -ge $startTime } |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1

        if ($candidate) {
            $size1 = $candidate.Length
            Start-Sleep -Seconds 1
            $size2 = (Get-Item $candidate.FullName).Length
            if ($size1 -eq $size2) {
                $newFile = $candidate
                break
            }
        }
    }

    if (-not $newFile) {
        Write-Warning "No new CSV detected in '$DownloadsFolder' within $TimeoutSeconds seconds for $Label."
        return $null
    }

    Move-Item -Path $newFile.FullName -Destination $DestinationPath -Force
    Write-Host "Staging CSV saved to $DestinationPath"
    return $DestinationPath
}
