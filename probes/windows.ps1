$ProgressPreference = 'SilentlyContinue'
$int_cores = [int]$env:NUMBER_OF_PROCESSORS
$int_load = [int](Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
$object_system = Get-CimInstance Win32_OperatingSystem
"cores`t$int_cores"
"busy_cores`t$([math]::Round($int_cores * $int_load / 100, 2))"
"free_memory_gb`t$([math]::Round($object_system.FreePhysicalMemory / 1MB, 2))"
"total_memory_gb`t$([math]::Round($object_system.TotalVisibleMemorySize / 1MB, 2))"
"free_disk_gb`t$([math]::Floor((Get-PSDrive $HOME.Substring(0, 1)).Free / 1GB))"
"now_local`t$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
foreach ($str_queue in $list_rq_queue_dirs) {
    foreach ($item_ticket in @(Get-ChildItem -File (Join-Path $HOME $str_queue) -ErrorAction SilentlyContinue)) {
        "ticket`t$str_queue`t$($item_ticket.Name)`t$(Get-Content $item_ticket.FullName -TotalCount 1 -ErrorAction SilentlyContinue)"
    }
}
if ($str_rq_slot_root) {
    foreach ($item_slot in @(Get-ChildItem -Directory (Join-Path $HOME $str_rq_slot_root) -ErrorAction SilentlyContinue)) {
        if (Test-Path (Join-Path $item_slot.FullName 'lock')) {
            "slot`t$($item_slot.Name)`t$(Get-Content (Join-Path $item_slot.FullName 'kind') -TotalCount 1 -ErrorAction SilentlyContinue)`t$(Get-Content (Join-Path $item_slot.FullName 'owner') -TotalCount 1 -ErrorAction SilentlyContinue)"
        }
    }
}
