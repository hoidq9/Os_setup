# 1. Lấy phiên bản Rublon đang cài trên máy từ Registry
$InstalledApp = Get-ItemProperty "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*" -ErrorAction SilentlyContinue | 
                Where-Object { $_.DisplayName -like "*Rublon*" } | 
                Select-Object -First 1

if (-not $InstalledApp) {
    Write-Output "Không tìm thấy Rublon MFA trên máy này."
    exit
}

$CurrentVersion = [version]$InstalledApp.DisplayVersion

# 2. Cào dữ liệu từ trang Release Notes của Rublon
$Url = "https://rublon.com/doc/rdp-notes/"
try {
    # Ép dùng TLS 1.2 để tránh lỗi kết nối trên một số bản Windows
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $Response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 15
    
    # Dùng Regex tìm tất cả chuỗi dạng "Version X.Y.Z" trên trang
    $Matches = [regex]::Matches($Response.Content, "Version\s+(\d+\.\d+\.\d+)")
    
    if ($Matches.Count -gt 0) {
        # Lấy danh sách các phiên bản tìm thấy và chọn bản cao nhất
        $LatestVersion = $Matches | ForEach-Object { [version]$_.Groups[1].Value } | Sort-Object -Descending | Select-Object -First 1
        
        # 3. So sánh và hiện thông báo nếu có bản mới
        if ($LatestVersion -gt $CurrentVersion) {
            Add-Type -AssemblyName PresentationFramework
            [System.Windows.MessageBox]::Show(
                "Rublon MFA for Windows Logon đã có phiên bản mới: $LatestVersion`nPhiên bản hiện tại của bạn: $CurrentVersion`n`nVui lòng truy cập rublon.com/downloads để tải về.",
                "Cập nhật Rublon MFA",
                "OK",
                "Information"
            )
        }
    }
}
catch {
    Write-Error "Lỗi khi kiểm tra cập nhật: $_"
}
