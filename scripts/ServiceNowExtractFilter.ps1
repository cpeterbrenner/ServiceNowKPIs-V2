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
