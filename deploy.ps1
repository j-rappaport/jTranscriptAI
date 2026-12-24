# Deploys the last COMMITTED version to the AWS server (uncommitted changes are not included).
# Usage: .\deploy.ps1
$ErrorActionPreference = "Stop"
$aws = "C:\Program Files\Amazon\AWSCLIV2\aws.exe"
$env:AWS_PROFILE = "crp-deploy"  # deploy-only key; admin work uses "aws login"
$env:AWS_REGION = "us-east-2"
# Docker's build output has Unicode arrows that the Windows console codepage can't print
$env:AWS_CLI_OUTPUT_ENCODING = "UTF-8"
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$bucket = "crp-backups-597078796282"
$bundle = Join-Path $env:TEMP "crp-app.tar.gz"

git -C $PSScriptRoot archive --format=tar.gz -o $bundle HEAD
if ($LASTEXITCODE -ne 0) { throw "git archive failed" }
& $aws s3 cp $bundle "s3://$bucket/deploy/app.tar.gz" --only-show-errors
if ($LASTEXITCODE -ne 0) { throw "upload failed" }

$instance = & $aws ec2 describe-instances --filters "Name=tag:Name,Values=crp-web" "Name=instance-state-name,Values=running" --query "Reservations[0].Instances[0].InstanceId" --output text
if (-not $instance -or $instance -eq "None") { throw "No running crp-web server" }

$script = "set -e; aws s3 cp s3://$bucket/deploy/app.tar.gz /tmp/app.tar.gz --region us-east-2 --only-show-errors; tar -xzOf /tmp/app.tar.gz deploy/aws/server-deploy.sh | bash"
$params = @{ commands = @($script); executionTimeout = @("1800") } | ConvertTo-Json -Compress
$paramsFile = Join-Path $env:TEMP "crp-deploy-params.json"
[IO.File]::WriteAllText($paramsFile, $params)
$commandId = & $aws ssm send-command --instance-ids $instance --document-name AWS-RunShellScript --parameters "file://$paramsFile" --timeout-seconds 1800 --query Command.CommandId --output text
Write-Host "Deploying $(git -C $PSScriptRoot rev-parse --short HEAD) to $instance (command $commandId)..."

do {
    Start-Sleep -Seconds 5
    $status = & $aws ssm get-command-invocation --command-id $commandId --instance-id $instance --query Status --output text 2>$null
} while ($status -in @("Pending", "InProgress", "Delayed", $null, ""))

# Session Manager keeps only the end of long output, which is the part that matters
& $aws ssm get-command-invocation --command-id $commandId --instance-id $instance --query "[StandardOutputContent,StandardErrorContent]" --output text |
    Select-Object -Last 15
Write-Host "Status: $status"
if ($status -ne "Success") { exit 1 }
