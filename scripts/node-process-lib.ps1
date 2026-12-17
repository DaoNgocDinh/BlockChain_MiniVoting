# Shared process-verification helpers for MiniVoting node lifecycle scripts.
# Designed for strict ownership verification (anti-PID-reuse, anti-wrong-task,
# anti-wrong-checkout) and testability with process doubles.

function Normalize-MiniVotingPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )
    if ([string]::IsNullOrWhiteSpace($Path)) {
        return ''
    }
    return [System.IO.Path]::GetFullPath($Path.Trim()).TrimEnd('\', '/').ToLowerInvariant()
}

function Get-MiniVotingNodeArguments {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Workspace,
        [Parameter(Mandatory = $true)]
        [string]$HostAddress,
        [Parameter(Mandatory = $true)]
        [int]$Port
    )
    $fullWorkspace = [System.IO.Path]::GetFullPath($Workspace).TrimEnd('\', '/')
    return "-m uvicorn src.api.app:app --app-dir `"$fullWorkspace`" --host $HostAddress --port $Port"
}

function Test-MiniVotingCommandLine {
    param(
        [string]$CommandLine,
        [Parameter(Mandatory = $true)]
        [string]$ExpectedWorkspace,
        [Parameter(Mandatory = $true)]
        [string]$ExpectedHost,
        [Parameter(Mandatory = $true)]
        [int]$ExpectedPort
    )

    if ([string]::IsNullOrWhiteSpace($CommandLine)) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'UNREADABLE_COMMAND_LINE' }
    }

    # Require explicit uvicorn invocation targeting src.api.app:app
    if ($CommandLine -notmatch '(?i)(?:^|\s)-m\s+uvicorn\s+src\.api\.app:app(?:\s|$)') {
        return [PSCustomObject]@{ Verified = $false; Reason = 'CMDLINE_NOT_MINIVOTING_NODE' }
    }

    # Require exact normalized --app-dir workspace match (distinguishes separate checkouts)
    $appDirMatch = [regex]::Match($CommandLine, '(?i)--app-dir\s+(?:"([^"]+)"|([^\s"]+))')
    if (-not $appDirMatch.Success) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'MISSING_WORKSPACE_ARG' }
    }
    $actualAppDir = if ($appDirMatch.Groups[1].Success) { $appDirMatch.Groups[1].Value } else { $appDirMatch.Groups[2].Value }
    if ((Normalize-MiniVotingPath $actualAppDir) -ne (Normalize-MiniVotingPath $ExpectedWorkspace)) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'WORKSPACE_MISMATCH' }
    }

    # Require exact --host match
    $hostMatch = [regex]::Match($CommandLine, '(?i)--host\s+(?:"([^"]+)"|([^\s"]+))')
    if (-not $hostMatch.Success) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'MISSING_HOST_ARG' }
    }
    $actualHost = if ($hostMatch.Groups[1].Success) { $hostMatch.Groups[1].Value } else { $hostMatch.Groups[2].Value }
    if ($actualHost.ToLowerInvariant() -ne $ExpectedHost.ToLowerInvariant()) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'HOST_MISMATCH' }
    }

    # Require exact --port match
    $portMatch = [regex]::Match($CommandLine, '(?i)--port\s+(\d+)(?:\s|$)')
    if (-not $portMatch.Success) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'MISSING_PORT_ARG' }
    }
    if ([int]$portMatch.Groups[1].Value -ne $ExpectedPort) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'PORT_MISMATCH' }
    }

    return [PSCustomObject]@{ Verified = $true; Reason = 'VERIFIED' }
}

function ConvertTo-MiniVotingUtcDateTime {
    param(
        $Value
    )

    if ($null -eq $Value) {
        return $null
    }

    if ($Value -is [System.DateTimeOffset]) {
        return $Value.UtcDateTime
    }

    if ($Value -is [System.DateTime]) {
        if ($Value.Kind -eq [System.DateTimeKind]::Unspecified) {
            return $null
        }
        return $Value.ToUniversalTime()
    }

    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text)) {
        return $null
    }
    $trimmed = $text.Trim()
    # Require explicit UTC 'Z' or numeric offset (+HH:MM / -HH:MM) on ISO strings so
    # timezone-less values are never misread under a local timezone offset.
    if ($trimmed -notmatch '(?i)(?:Z|[+-]\d{2}:\d{2})$') {
        return $null
    }

    $parsedOffset = [System.DateTimeOffset]::MinValue
    $ok = [System.DateTimeOffset]::TryParse(
        $trimmed,
        [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind,
        [ref]$parsedOffset
    )
    if (-not $ok) {
        return $null
    }
    return $parsedOffset.UtcDateTime
}

function Test-MiniVotingNodeProcess {
    param(
        [Parameter(Mandatory = $true)]
        $Entry,
        $ProcessInfo,
        [double]$StartTimeToleranceSeconds = 2.0
    )

    if ($null -eq $ProcessInfo) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'UNREADABLE_PROCESS_INFO' }
    }

    # Every required entry field must be present (reject incomplete/legacy entries safely)
    if (
        $null -eq $Entry.pid -or
        $null -eq $Entry.start_time_utc -or
        (($Entry.start_time_utc -is [string]) -and [string]::IsNullOrWhiteSpace($Entry.start_time_utc)) -or
        [string]::IsNullOrWhiteSpace([string]$Entry.interpreter) -or
        [string]::IsNullOrWhiteSpace([string]$Entry.workspace) -or
        [string]::IsNullOrWhiteSpace([string]$Entry.host) -or
        $null -eq $Entry.port
    ) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'INCOMPLETE_PID_ENTRY' }
    }

    # Every live process property must be readable; fail closed if any cannot be inspected
    if (
        $null -eq $ProcessInfo.Id -or
        $null -eq $ProcessInfo.StartTimeUtc -or
        [string]::IsNullOrWhiteSpace([string]$ProcessInfo.ExecutablePath) -or
        [string]::IsNullOrWhiteSpace([string]$ProcessInfo.CommandLine)
    ) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'UNREADABLE_PROCESS_INFO' }
    }

    if ([int]$ProcessInfo.Id -ne [int]$Entry.pid) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'PID_MISMATCH' }
    }

    # Creation time verification defeats PID reuse after process exit.
    # Normalize both timestamps to UTC by concrete type so PowerShell 7's ConvertFrom-Json
    # (which deserializes ISO-8601 strings to DateTime) preserves UTC kind and fractional seconds.
    try {
        $expectedTime = ConvertTo-MiniVotingUtcDateTime -Value $Entry.start_time_utc
        $actualTime = ConvertTo-MiniVotingUtcDateTime -Value $ProcessInfo.StartTimeUtc
    } catch {
        return [PSCustomObject]@{ Verified = $false; Reason = 'UNREADABLE_START_TIME' }
    }

    if ($null -eq $expectedTime -or $null -eq $actualTime) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'UNREADABLE_START_TIME' }
    }

    if ([Math]::Abs(($actualTime - $expectedTime).TotalSeconds) -gt $StartTimeToleranceSeconds) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'START_TIME_MISMATCH' }
    }

    # Normalized interpreter path must match the recorded venv Python executable
    if ((Normalize-MiniVotingPath ([string]$ProcessInfo.ExecutablePath)) -ne (Normalize-MiniVotingPath ([string]$Entry.interpreter))) {
        return [PSCustomObject]@{ Verified = $false; Reason = 'INTERPRETER_MISMATCH' }
    }

    # Strict command line verification: uvicorn + src.api.app:app + workspace + host + port
    return Test-MiniVotingCommandLine `
        -CommandLine ([string]$ProcessInfo.CommandLine) `
        -ExpectedWorkspace ([string]$Entry.workspace) `
        -ExpectedHost ([string]$Entry.host) `
        -ExpectedPort ([int]$Entry.port)
}

function Get-MiniVotingLiveProcessInfo {
    param(
        [Parameter(Mandatory = $true)]
        [int]$ProcessId
    )
    try {
        $wmi = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction Stop
        if ($null -eq $wmi) {
            return $null
        }
        $startUtc = $null
        if ($null -ne $wmi.CreationDate) {
            $startUtc = ([datetime]$wmi.CreationDate).ToUniversalTime()
        } else {
            try {
                $proc = Get-Process -Id $ProcessId -ErrorAction Stop
                $startUtc = $proc.StartTime.ToUniversalTime()
            } catch {
                $startUtc = $null
            }
        }
        return [PSCustomObject]@{
            Id             = [int]$wmi.ProcessId
            StartTimeUtc   = $startUtc
            ExecutablePath = $wmi.ExecutablePath
            CommandLine    = $wmi.CommandLine
        }
    } catch {
        return $null
    }
}

function Stop-MiniVotingRealProcess {
    param(
        [Parameter(Mandatory = $true)]
        [int]$ProcessId,
        [Parameter(Mandatory = $true)]
        $Entry
    )
    # On Windows venv launcher spawns a child python running uvicorn; stop verified matching children first.
    try {
        $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $ProcessId" -ErrorAction SilentlyContinue
        foreach ($child in $children) {
            $cmdCheck = Test-MiniVotingCommandLine `
                -CommandLine ([string]$child.CommandLine) `
                -ExpectedWorkspace ([string]$Entry.workspace) `
                -ExpectedHost ([string]$Entry.host) `
                -ExpectedPort ([int]$Entry.port)
            if ($cmdCheck.Verified) {
                $childProc = Get-Process -Id ([int]$child.ProcessId) -ErrorAction SilentlyContinue
                if ($null -ne $childProc -and -not $childProc.HasExited) {
                    try {
                        $childProc.Kill()
                        $null = $childProc.WaitForExit(3000)
                    } catch [System.InvalidOperationException] {
                        # Child already exited between check and Kill().
                    }
                }
            }
        }
    } catch {
        # Best effort for child cleanup; parent kill below still executes for verified PID.
    }

    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -ne $proc -and -not $proc.HasExited) {
        try {
            $proc.Kill()
            $null = $proc.WaitForExit(3000)
        } catch [System.InvalidOperationException] {
            # Parent venv launcher already exited once its verified uvicorn child terminated.
        }
    }
}

function Stop-MiniVotingNodes {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PidsFile,
        [string[]]$NodeIds = @(),
        [scriptblock]$ProcessExistsFn = {
            param([int]$TargetPid)
            $null -ne (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)
        },
        [scriptblock]$InspectProcessFn = {
            param([int]$TargetPid)
            Get-MiniVotingLiveProcessInfo -ProcessId $TargetPid
        },
        [scriptblock]$KillProcessFn = {
            param([int]$TargetPid, $TargetEntry)
            Stop-MiniVotingRealProcess -ProcessId $TargetPid -Entry $TargetEntry
        }
    )

    $targetSet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($rawId in @($NodeIds)) {
        if (-not [string]::IsNullOrWhiteSpace([string]$rawId)) {
            $null = $targetSet.Add(([string]$rawId).Trim())
        }
    }

    if (-not (Test-Path -LiteralPath $PidsFile)) {
        return [PSCustomObject]@{
            StoppedCount       = 0
            AlreadyExitedCount = 0
            SkippedCount       = 0
            RemainingCount     = 0
            PreservedCount     = 0
            UnmatchedNodeIds   = @($targetSet)
            PidsFileExists     = $false
            Results            = @()
        }
    }

    $runtimeInfo = Get-Content -LiteralPath $PidsFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $entries = @($runtimeInfo.nodes)
    $remainingNodes = @()
    $results = @()
    $stoppedCount = 0
    $alreadyExitedCount = 0
    $skippedCount = 0
    $preservedCount = 0
    $matchedTargets = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)

    foreach ($entry in $entries) {
        $entryId = [string]$entry.id
        if ($targetSet.Count -gt 0 -and -not $targetSet.Contains($entryId)) {
            $preservedCount++
            $remainingNodes += $entry
            continue
        }
        if ($targetSet.Count -gt 0) {
            $null = $matchedTargets.Add($entryId)
        }

        $pidToStop = [int]$entry.pid
        $exists = & $ProcessExistsFn $pidToStop

        if (-not $exists) {
            $alreadyExitedCount++
            $results += [PSCustomObject]@{
                NodeId = $entry.id
                Pid    = $pidToStop
                Action = 'ALREADY_EXITED'
                Reason = 'PROCESS_NOT_FOUND'
            }
            continue
        }

        $procInfo = & $InspectProcessFn $pidToStop
        $check = Test-MiniVotingNodeProcess -Entry $entry -ProcessInfo $procInfo

        if ($check.Verified) {
            & $KillProcessFn $pidToStop $entry
            $stoppedCount++
            $results += [PSCustomObject]@{
                NodeId = $entry.id
                Pid    = $pidToStop
                Action = 'STOPPED'
                Reason = 'VERIFIED'
            }
        } else {
            # Fail closed: NEVER kill unverified processes and KEEP the entry for manual follow-up.
            $skippedCount++
            $remainingNodes += $entry
            $results += [PSCustomObject]@{
                NodeId = $entry.id
                Pid    = $pidToStop
                Action = 'SKIPPED'
                Reason = $check.Reason
            }
        }
    }

    $unmatched = @()
    foreach ($wanted in $targetSet) {
        if (-not $matchedTargets.Contains($wanted)) {
            $unmatched += $wanted
        }
    }

    if ($remainingNodes.Count -eq 0) {
        Remove-Item -LiteralPath $PidsFile -Force -ErrorAction SilentlyContinue
    } else {
        $updatedRuntime = [PSCustomObject]@{
            schema_version = if ($runtimeInfo.schema_version) { $runtimeInfo.schema_version } else { 2 }
            started_at     = $runtimeInfo.started_at
            workspace      = $runtimeInfo.workspace
            interpreter    = $runtimeInfo.interpreter
            nodes          = @($remainingNodes)
        }
        $jsonText = $updatedRuntime | ConvertTo-Json -Depth 5
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($PidsFile, $jsonText + "`n", $utf8NoBom)
    }

    return [PSCustomObject]@{
        StoppedCount       = $stoppedCount
        AlreadyExitedCount = $alreadyExitedCount
        SkippedCount       = $skippedCount
        RemainingCount     = $remainingNodes.Count
        PreservedCount     = $preservedCount
        UnmatchedNodeIds   = @($unmatched)
        PidsFileExists     = (Test-Path -LiteralPath $PidsFile)
        Results            = $results
    }
}
