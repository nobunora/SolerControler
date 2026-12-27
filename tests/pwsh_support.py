"""PowerShellを子プロセスで起動するテストの共通部品。"""
from __future__ import annotations

# 対象scriptに実時間の待ちはなく、この上限は停止しない子プロセスを打ち切るためだけのもの。
# 所要時間はプロセス起動(CPU)で決まり、CPU使用率100%の実測でpwsh起動が0.6〜3.2秒、
# python起動が1回2.5〜3.3秒だった。10〜30秒の上限は、混んだ端末で正常な実行を失敗にする。
PWSH_HANG_GUARD_SECONDS = 120

# 同じ引数・同じ入力のpython呼出しは結果が変わらないので、1つのpwsh内では一度だけ起動する。
# 実行するのは本物のpythonで、失敗した結果は保存しない。
MEMOIZE_PYTHON_PS = r"""
$global:realPython = (Get-Command python -CommandType Application | Select-Object -First 1).Source
$global:pythonResults = [System.Collections.Generic.Dictionary[string,object]]::new([System.StringComparer]::Ordinal)
function global:python {
    $text = @($input) -join "`n"
    $key = (@($args) -join [char]0) + [char]1 + $text
    if (-not $global:pythonResults.ContainsKey($key)) {
        $output = if ($text) { $text | & $global:realPython @args } else { & $global:realPython @args }
        if ($LASTEXITCODE -ne 0) { return $output }
        $global:pythonResults[$key] = $output
    }
    $global:LASTEXITCODE = 0
    $global:pythonResults[$key]
}
"""
