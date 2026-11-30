param([switch]$SelfTest)
$ErrorActionPreference = 'Stop'

function Protect-Text([string]$Text) {
    if ($script:ProbeKey) { $Text = $Text.Replace($script:ProbeKey, '[REDACTED]') }
    $Text = $Text -replace '(?i)([?&](?:sig|token|access_token)=)[^&\s"<>]+', '$1[REDACTED]'
    $Text = $Text -replace '(?i)((?:subscription-key|api[_-]?key|authorization|password|secret|access_token)\s*[:=]\s*)[^\r\n,;]+', '$1[REDACTED]'
    return $Text
}

function Get-Meaning([int]$Status) {
    switch ($Status) {
        200 { return '本次查询成功。说明此接口当前可访问，不代表所有合成功能或整个订阅都没有限制。' }
        401 { return '鉴权失败：检查密钥、资源及区域是否对应，也可能涉及资源状态；不能据此认定封号。' }
        403 { return '访问被拒绝：可能涉及资源/订阅限制、权限或网络访问规则；需要结合微软错误正文确认，不能单凭此码认定封号。' }
        404 { return '未找到任务或接口：检查任务是否属于这个资源、区域是否正确、任务是否已过期或删除。不能据此认定封号。' }
        429 { return '请求受限：检查限流、配额及 Retry-After。不能据此认定封号。' }
        0 { return '未获得 HTTP 响应：检查网络、DNS、代理或连接超时；无法判断账号状态。' }
        default {
            if ($Status -ge 500) { return '收到服务端错误；不能仅凭此码判断维护或封号。' }
            return '请结合返回的错误代码和消息判断，当前结果不足以确定账号是否被封。'
        }
    }
}

function Invoke-Probe([string]$Name, [string]$Uri, [string]$Kind) {
    Write-Host "正在检查：$Name"
    $record = [ordered]@{ check = $Name; checked_at_utc = [DateTime]::UtcNow.ToString('o'); http_status = 0 }
    $request = $null
    $response = $null
    try {
        $request = [System.Net.Http.HttpRequestMessage]::new([System.Net.Http.HttpMethod]::Get, $Uri)
        $request.Headers.Add('Ocp-Apim-Subscription-Key', $script:ProbeKey)
        $response = $script:ProbeClient.SendAsync($request).GetAwaiter().GetResult()
        $record.http_status = [int]$response.StatusCode
        $headers = @{}
        foreach ($h in $response.Headers) {
            if ($h.Key -in @('apim-request-id', 'x-ms-request-id', 'request-id', 'Retry-After', 'Date')) {
                $headers[$h.Key] = Protect-Text ($h.Value -join ', ')
            }
        }
        $record.response_headers = $headers
        $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
        $data = $null
        try { $data = $body | ConvertFrom-Json } catch {}
        if ($record.http_status -eq 200) {
            if ($Kind -eq 'voices') { $record.voice_count = @($data).Count }
            elseif ($Kind -eq 'list') { $record.returned_task_count = @($data.value).Count }
            else {
                $record.remote_status = [string]$data.status
                $record.remote_created_at = [string]$data.createdDateTime
                $record.remote_last_action_at = [string]$data.lastActionDateTime
                $record.succeeded_audio_count = $data.properties.succeededAudioCount
                $record.failed_audio_count = $data.properties.failedAudioCount
                if ($data.error) {
                    $record.error_code = Protect-Text ([string]$data.error.code)
                    $record.error_message = Protect-Text ([string]$data.error.message)
                }
                if ($data.properties.error) {
                    $record.job_error = Protect-Text ($data.properties.error | ConvertTo-Json -Depth 6 -Compress)
                }
            }
        } else {
            if ($data.error) {
                $record.error_code = Protect-Text ([string]$data.error.code)
                $record.error_message = Protect-Text ([string]$data.error.message)
            } elseif ($data.message) {
                $record.error_message = Protect-Text ([string]$data.message)
            } else {
                $safeBody = Protect-Text $body
                $record.error_excerpt = $safeBody.Substring(0, [Math]::Min(1200, $safeBody.Length))
            }
        }
    } catch {
        $record.connection_error = Protect-Text $_.Exception.GetBaseException().Message
    } finally {
        if ($response) { $response.Dispose() }
        if ($request) { $request.Dispose() }
    }
    $record.interpretation = Get-Meaning $record.http_status
    Write-Host "  HTTP $($record.http_status)：$($record.interpretation)"
    if ($record.remote_status) { Write-Host "  Azure 任务状态：$($record.remote_status)" }
    return [pscustomobject]$record
}

if ($SelfTest) {
    $script:ProbeKey = 'TEST-SECRET-NOT-A-REAL-KEY'
    $safe = Protect-Text 'TEST-SECRET-NOT-A-REAL-KEY https://example.invalid/?sig=abc&x=1'
    if ($safe.Contains($script:ProbeKey) -or $safe.Contains('sig=abc')) { throw 'Redaction test failed' }
    foreach ($code in @(0, 200, 401, 403, 404, 429, 503)) {
        if (!(Get-Meaning $code)) { throw "Missing classification: $code" }
    }
    if ((Get-Meaning 401) -notmatch '不能' -or (Get-Meaning 403) -notmatch '不能') { throw 'Unsupported ban claim' }
    $script:ProbeKey = $null
    Write-Output 'PASS: secret redaction and seven HTTP classifications. No network requests made.'
    exit 0
}

$secureKey = $null
$script:ProbeClient = $null
try {
    Write-Host 'Azure Speech 账号与 Batch 任务只读检查'
    Write-Host '只查询，不提交合成、不修改账号。密钥不会写入报告。'
    Write-Host '401/403 只能证明访问被拒绝；封禁结论须结合订阅通知或微软支持确认。'
    $region = (Read-Host '输入 Speech 资源区域，直接回车默认 eastus2').Trim().ToLowerInvariant()
    if (!$region) { $region = 'eastus2' }
    if ($region -notmatch '^[a-z][a-z0-9]{1,39}$') { throw '请输入区域代码，如 eastus2，而不是完整网址。' }
    $defaultId = 'supeiyin-83685afc5a1f4a84a4ba8b6a37c7b919'
    $taskId = (Read-Host "Azure Batch ID：回车检查本次故障任务；输入 - 跳过，或粘贴其他 Azure ID").Trim()
    if (!$taskId) { $taskId = $defaultId }
    if ($taskId -ne '-' -and $taskId -notmatch '^[A-Za-z0-9._-]{1,200}$') { throw 'Azure Batch ID 格式不正确。' }
    $secureKey = Read-Host '输入该 Speech 资源的 Key（输入内容隐藏，粘贴后按回车）' -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    try { $script:ProbeKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer).Trim() }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
    if (!$script:ProbeKey -or $script:ProbeKey -match '[\r\n]') { throw '密钥为空或包含换行。' }
    Add-Type -AssemblyName System.Net.Http
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $script:ProbeClient = [System.Net.Http.HttpClient]::new($handler)
    $script:ProbeClient.Timeout = [TimeSpan]::FromSeconds(30)
    $checks = @()
    $checks += Invoke-Probe '音色接口鉴权' "https://$region.tts.speech.microsoft.com/cognitiveservices/voices/list" 'voices'
    $batchBase = "https://$region.api.cognitive.microsoft.com/texttospeech/batchsyntheses"
    $checks += Invoke-Probe 'Batch 列表接口鉴权' "${batchBase}?api-version=2024-04-01" 'list'
    if ($taskId -ne '-') {
        $checks += Invoke-Probe '原 Batch 任务状态' "${batchBase}/${taskId}?api-version=2024-04-01" 'task'
    }
    $desktop = [Environment]::GetFolderPath('Desktop')
    $folder = Join-Path $desktop ('Azure-Speech-Check-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0,6))
    New-Item -ItemType Directory -Path $folder | Out-Null
    $report = [ordered]@{
        generated_at_utc = [DateTime]::UtcNow.ToString('o')
        region = $region
        azure_batch_id = $taskId
        scope = 'Read-only Speech API checks. No synthesis submitted. No subscription/maintenance portal access.'
        ban_status = '未直接核实：接口响应不能单独证明整个账号被封或未被封。'
        checks = $checks
    }
    $json = Protect-Text ($report | ConvertTo-Json -Depth 12)
    [IO.File]::WriteAllText((Join-Path $folder 'report.json'), $json, [Text.UTF8Encoding]::new($true))
    $lines = @('Azure Speech 检查结果', "区域：$region", '此报告不包含密钥。', '')
    foreach ($c in $checks) {
        $lines += "$($c.check)：HTTP $($c.http_status)"
        $lines += $c.interpretation
        if ($c.remote_status) { $lines += "Azure 任务状态：$($c.remote_status)" }
        foreach ($field in @('error_code', 'error_message', 'job_error', 'connection_error', 'error_excerpt')) {
            if ($c.$field) { $lines += "${field}：$($c.$field)" }
        }
        $lines += ''
    }
    $lines += '200：对应查询接口可用，不能保证所有合成功能正常。'
    $lines += '401/403：结合错误正文、资源区域、密钥、网络规则及订阅停用通知判断。'
    $lines += '维护及账号封禁需在 Azure 门户 Service Health、订阅通知或微软支持处确认。'
    [IO.File]::WriteAllText((Join-Path $folder '结果说明.txt'), (Protect-Text ($lines -join "`r`n")), [Text.UTF8Encoding]::new($true))
    Compress-Archive -LiteralPath $folder -DestinationPath "$folder.zip"
    Write-Host "`n检查完成。请把这个 ZIP 发回：$folder.zip" -ForegroundColor Green
} catch {
    $failureText = Protect-Text $_.Exception.Message
    Write-Host $failureText -ForegroundColor Red
    try {
        $failurePath = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Azure-Speech-Check-error.txt'
        [IO.File]::WriteAllText($failurePath, ([DateTime]::Now.ToString('o') + "`r`n" + $failureText), [Text.UTF8Encoding]::new($true))
        Write-Host "错误已保存：$failurePath"
    } catch { Write-Host '无法保存错误文件，请复制窗口里的错误文字。' }
} finally {
    $script:ProbeKey = $null
    if ($secureKey) { $secureKey.Dispose() }
    if ($script:ProbeClient) { $script:ProbeClient.Dispose() }
}
