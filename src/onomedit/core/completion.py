"""为各主流 shell 生成 onomedit 补全脚本。

单一数据源 COMMANDS 描述全部子命令、选项与取值，由各 shell 模板消费，
避免脚本与 CLI 实现漂移；新增参数时改这里并跑测试守卫即可。
"""

from __future__ import annotations

from onomedit.core import config as config_mod
from onomedit.i18n import EN_US, choose, get_language, tr

# 值型选项的补全取值（flag -> 候选）；行内末尾加 = 让 shell 补 `=`.
_VALUE_CHOICES: dict[str, list[str]] = {
    "--path-type": ["full", "name", "stem", "ext"],
    "--sort-by": ["default", "name", "path", "mtime", "ctime", "size"],
    "--exclude": [
        "f",
        "file",
        "d",
        "dir",
        "l",
        "link",
        "r",
        "readonly",
        "h",
        "hidden",
        "s",
        "system",
    ],
}

# 子命令 -> 布尔选项（无取值）。config 的子操作在 {config} 里单独处理。
_BOOL_FLAGS: dict[str, list[str]] = {
    "rename": [
        "--dry-run",
        "--no-editor",
        "--no-gitignore",
        "--absolute",
        "--multi-tab",
        "--reverse",
        "-r",
        "--recursive",
        "--debug",
    ],
    "restore": ["--all", "--partial", "--yes", "--debug"],
    "history": ["--all", "--debug"],
}
_VALUE_FLAGS: dict[str, list[str]] = {
    "rename": [
        "--timeout",
        "--depth",
        "--sort-by",
        "--exclude",
        "--path-type",
    ],
}
_CONFIG_ACTIONS = ["set", "set-editor", "reset"]

# 全部子命令（含 completion 自身），作为各级补全顶层的候选顺序。
SUBCOMMANDS = [
    "completion",
    "config",
    "gui",
    "help",
    "history",
    "rename",
    "restore",
    "version",
]

# 面向 PSCompletions 自定义补全的中文提示（子命令 / 选项 / 取值）。
_SUB_TIPS: dict[str, str] = {
    "completion": "生成 shell 补全脚本",
    "config": "查看/设置配置",
    "gui": "启动图形界面",
    "help": "显示帮助信息",
    "history": "查看重命名日志",
    "rename": "编辑器模式批量重命名",
    "restore": "恢复重命名",
    "version": "版本信息",
}
_FLAG_TIPS: dict[str, str] = {
    "--dry-run": "预览不执行",
    "--no-editor": "跳过编辑器直接重命名",
    "--absolute": "使用绝对路径编辑（仅适用于 full）",
    "--multi-tab": "多标签编辑器适配",
    "--reverse": "反转排序顺序",
    "-r": "递归匹配通配符",
    "--recursive": "递归匹配通配符",
    "--timeout": "编辑器等待超时（秒）",
    "--depth": "目录搜索深度（层级）",
    "--sort-by": "重命名顺序",
    "--exclude": "排除的类型",
    "--path-type": "路径类型",
    "--all": "作用于全部历史",
    "--partial": "用编辑器筛选日志行",
    "--yes": "跳过恢复确认",
    "--debug": "启用调试日志",
}
_VALUE_TIPS: dict[str, dict[str, str]] = {
    "--path-type": {
        "full": "相对当前位置的完整路径",
        "name": "完整文件名",
        "stem": "不含扩展名",
        "ext": "仅扩展名",
    },
    "--sort-by": {
        "default": "默认",
        "name": "名称",
        "path": "路径",
        "mtime": "修改时间",
        "ctime": "创建时间",
        "size": "大小",
    },
    "--exclude": {
        "f": "文件",
        "file": "文件",
        "d": "目录",
        "dir": "目录",
        "l": "链接",
        "link": "链接",
        "r": "只读",
        "readonly": "只读",
        "h": "隐藏",
        "hidden": "隐藏",
        "s": "系统",
        "system": "系统",
    },
}

_SUPPORTED_SHELLS = ("bash", "zsh", "pwsh", "fish", "psc")


def supported_shells() -> tuple[str, ...]:
    return _SUPPORTED_SHELLS


def _flag_tip(flag: str) -> str:
    if flag == "--no-gitignore":
        return choose(
            "本次不按 Git 忽略规则过滤路径",
            "Disable Git ignore filtering for this run",
        )
    return tr(_FLAG_TIPS.get(flag, flag))


def completion_for(shell: str) -> str:
    """返回指定 shell 的补全脚本；未知 shell 抛 ValueError。"""
    key = shell.lower()
    if key in ("powershell", "powershell7"):
        key = "pwsh"
    if key not in _SUPPORTED_SHELLS:
        raise ValueError(
            choose(
                f"未知 shell: {shell!r}（支持: {', '.join(_SUPPORTED_SHELLS)}）",
                f"Unknown shell: {shell!r} (supported: {', '.join(_SUPPORTED_SHELLS)})",
            )
        )
    script = _GENERATORS[key]()
    if get_language() != EN_US:
        return script
    script_text = (
        "生成 shell 补全脚本",
        "查看/设置配置",
        "启动图形界面",
        "显示帮助信息",
        "查看重命名日志",
        "编辑器模式批量重命名",
        "恢复重命名",
        "跳过恢复确认",
        "版本信息",
        "相对当前位置的完整路径",
        "完整文件名",
        "不含扩展名",
        "仅扩展名",
        "预览不执行",
        "跳过编辑器直接重命名",
        "使用绝对路径编辑（仅适用于 full）",
        "多标签编辑器适配",
        "反转排序顺序",
        "递归匹配通配符",
        "编辑器等待超时（秒）",
        "目录搜索深度（层级）",
        "重命名顺序",
        "排除的类型",
        "路径类型",
        "作用于全部历史",
        "用编辑器筛选日志行",
        "启用调试日志",
        "设置配置项",
        "设置编辑器",
        "重置默认配置",
        "生成 {shell} 补全",
        "生成:",
        "安装到",
        "安装:",
        "用法:",
        "配合 PSCompletions 模块（候选带 tip 提示）。把本脚本存为独立文件后在",
        "$PROFILE 中 . 加载，或按 PSCompletions 的做法放置为补全文件。",
        "已敲入的参数（不含最后一个补全中的词）",
        "已知子命令；只有完整命中才视为子命令。否则视为第一级补全——CommandElements",
        "会把正在补全的半截词也算作元素，直接取 $tokens[1] 会让一级子命令补全失效。",
        "值型选项的取值补全",
        "当前补全目标前一个参数（用于值型选项）",
        "值型选项的取值",
        "子命令",
        "子命令候选（带 tip）",
        "值型选项 -> 取值候选（带 tip）",
        "rename 子命令的选项候选（带 tip）；布尔选项与值型选项",
        "值型选项判断：末位已是完成选项看末位；末位是正补的取值则看前一个。",
        "临时重命名顺序：",
        "default 原顺序、name 名称、path 路径、mtime 修改时间、ctime 创建时间、size 大小",
        "安装到 ~/.bashrc:  source /path/to/onomedit.bash",
        "放到 fpath, 如 ~/.zfunc/_onomedit, 并确保 ~/.zfunc 在 fpath 中",
        "然后 compinit.",
        "把下面内容写入 $PROFILE (或单独文件后在 profile 中 . 或 Import)",
        "安装到 ~/.config/fish/completions/onomedit.fish",
        "恢复全部历史",
        "编辑器筛选日志行",
        "查看全部历史",
        "操作",
        "简体中文",
        "默认",
        "名称",
        "路径",
        "修改时间",
        "创建时间",
        "大小",
        "链接",
        "文件",
        "目录",
        "秒",
        "层级",
        "类型",
        "键",
        "预览不执行",
        "跳过编辑器",
        "多标签编辑器",
        "反转顺序",
        "编辑器等待超时",
        "目录搜索深度",
        "排除类型",
        "全部历史",
        "恢复全部剩余撤销记录",
        "部分恢复",
        "全部剩余历史",
        "候选带 tip 提示",
        "配置项",
        "已敲入的完成参数；不含正在补全的半截词，由 prevIdx 处理。",
        "仅当 $tokens[1] 完整命中已知子命令才视为子命令；否则视为第一级补全——",
        "CommandElements 会把正在补全的半截词也算作元素，直接取 $tokens[1] 会让",
        "一级子命令补全失效。",
    )
    for source in sorted(script_text, key=len, reverse=True):
        script = script.replace(source, tr(source))
    return script


def completion_usage() -> str:
    """stdout 安装提示（按 shell 给出对应写入命令）。"""
    return choose(
        "示例:\n"
        "  onomedit completion bash > ~/.local/share/bash-completion/completions/onomedit\n"
        "  onomedit completion zsh  > ~/.zfunc/_onomedit\n"
        '  onomedit completion pwsh > "$HOME\\Documents\\PowerShell\\onomedit.ps1"\n'
        "  onomedit completion fish > ~/.config/fish/completions/onomedit.fish\n"
        '  onomedit completion psc  > "$HOME\\Documents\\PowerShell\\onomedit.psc.ps1"',
        "Examples:\n"
        "  onomedit completion bash > ~/.local/share/bash-completion/completions/onomedit\n"
        "  onomedit completion zsh  > ~/.zfunc/_onomedit\n"
        '  onomedit completion pwsh > "$HOME\\Documents\\PowerShell\\onomedit.ps1"\n'
        "  onomedit completion fish > ~/.config/fish/completions/onomedit.fish\n"
        '  onomedit completion psc  > "$HOME\\Documents\\PowerShell\\onomedit.psc.ps1"',
    )


def _sub_list() -> str:
    return " ".join(SUBCOMMANDS)


def _shell_list() -> str:
    """空格分隔的 shells（供 zsh 取值候选；单一数据源）。"""
    return " ".join(_SUPPORTED_SHELLS)


def _ps_shell_array() -> str:
    """pwsh 风格 shell 数组字面量（单一数据源）。"""
    return ",".join(f"'{s}'" for s in _SUPPORTED_SHELLS)


def _config_keys() -> tuple[str, ...]:
    """Return valid dotted configuration paths for config set completion."""

    def flatten(prefix: str, value: dict) -> list[str]:
        result = []
        for key, item in value.items():
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(item, dict):
                result.extend(flatten(name, item))
            else:
                result.append(name)
        return result

    return tuple(flatten("", config_mod.to_dict(config_mod.default_config())))


def _config_key_list() -> str:
    return " ".join(_config_keys())


def _gen_bash() -> str:
    words = _sub_list()
    # 每个子命令的选项（含值型）与取值补全，写进 case 分支。
    rename_opts = " ".join(_BOOL_FLAGS["rename"] + _VALUE_FLAGS["rename"])
    exclude_vals = " ".join(_VALUE_CHOICES["--exclude"])
    rename_case = f"""\
        rename)
            case "$prev" in
{_bash_value_case(indent=16)}
                --timeout|--depth) return 0 ;;
                *) ;;
            esac
            if [[ "$cur" != -* ]]; then
                local i
                for (( i=COMP_CWORD-1; i>cmd_idx; i-- )); do
                    if [[ "${{COMP_WORDS[i]}}" == -* ]]; then
                        if [ "${{COMP_WORDS[i]}}" = "--exclude" ]; then
                            COMPREPLY=( $(compgen -W "{exclude_vals}" -- "$cur") )
                            return 0
                        fi
                        break
                    fi
                done
            fi
            comps="{rename_opts}"
            ;;
"""
    restore_case = _bash_case("restore", _BOOL_FLAGS["restore"], [])
    history_case = """        history)
            local act_idx=$((cmd_idx + 1))
            while [ "$act_idx" -lt "$COMP_CWORD" ] && [ "${COMP_WORDS[act_idx]}" = "--debug" ]; do
                act_idx=$((act_idx + 1))
            done
            if [ "$act_idx" -eq "$COMP_CWORD" ]; then
                comps="clear --all --debug"
            elif [ "${COMP_WORDS[act_idx]}" = "clear" ]; then
                comps="--yes --debug"
            elif [[ "$cur" == -* ]]; then
                comps="--debug"
            else
                comps=""
            fi
            ;;
"""
    config_case = f"""\
        config)
            local act_idx=$((cmd_idx + 1))
            while [ "$act_idx" -lt "$COMP_CWORD" ] && [ "${{COMP_WORDS[act_idx]}}" = "--debug" ]; do
                act_idx=$((act_idx + 1))
            done
            if [ "$act_idx" -eq "$COMP_CWORD" ]; then
                if [[ "$cur" == -* ]]; then
                    comps="--debug"
                else
                    comps="set set-editor reset"
                fi
            elif [ "${{COMP_WORDS[act_idx]}}" = "set" ]; then
                if [ "$COMP_CWORD" -eq $((act_idx + 1)) ]; then
                    if [[ "$cur" == -* ]]; then
                        comps="--debug"
                    else
                        comps="{_config_key_list()}"
                    fi
                elif [ "$COMP_CWORD" -eq $((act_idx + 2)) ] && [ "${{COMP_WORDS[act_idx+1]}}" = "language" ]; then
                    comps="zh-CN en-US"
                elif [[ "$cur" == -* ]]; then
                    comps="--debug"
                else
                    comps=""
                fi
            elif [ "${{COMP_WORDS[act_idx]}}" = "reset" ]; then
                if [[ "$cur" == -* ]]; then
                    comps="--debug"
                else
                    comps=""
                fi
            elif [ "${{COMP_WORDS[act_idx]}}" = "set-editor" ]; then
                comps=""
            else
                comps=""
            fi
            ;;
"""
    return f"""# bash completion for onomedit
# 生成: onomedit completion bash
# 安装到 ~/.bashrc:  source /path/to/onomedit.bash
_onomedit()
{{
    local cur prev cmd cmd_idx sub_cword
    COMPREPLY=()
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    prev="${{COMP_WORDS[COMP_CWORD-1]}}"

    cmd=""
    cmd_idx=1
    while [ "$cmd_idx" -lt "$COMP_CWORD" ] && [ "${{COMP_WORDS[cmd_idx]}}" = "--debug" ]; do
        cmd_idx=$((cmd_idx + 1))
    done
    if [ "$cmd_idx" -lt "$COMP_CWORD" ]; then
        cmd="${{COMP_WORDS[cmd_idx]}}"
    fi
    sub_cword=$((COMP_CWORD - cmd_idx))

    local comps
    if [ -z "$cmd" ]; then
        comps="{words} --debug"
    else
        case "$cmd" in
{rename_case}
{restore_case}
{history_case}
        completion)
            if [[ "$cur" == -* ]]; then
                comps="--debug"
            elif [ "$sub_cword" -eq 1 ]; then
                comps="{_shell_list()}"
            fi
            ;;
        help)
            if [[ "$cur" == -* ]]; then
                comps="--debug"
            elif [ "$sub_cword" -eq 1 ]; then
                comps="{words}"
            fi
            ;;
{config_case}
        gui|version)
            if [[ "$cur" == -* ]]; then
                comps="--debug"
            fi
            ;;
            *) comps="" ;;
        esac
    fi

    if [ -n "$comps" ]; then
        COMPREPLY=( $(compgen -W "$comps" -- "$cur") )
    fi
    return 0
}}

complete -o default -F _onomedit onomedit onomedit.exe onomedit-cli onomedit-cli.exe
"""


def _bash_case(name: str, bools: list[str], values: list[str]) -> str:
    opts = bools + values
    return f'        {name})\n            comps="{" ".join(opts)}"\n            ;;\n'


def _bash_value_case(indent: int = 8) -> str:
    pad = " " * indent
    lines = []
    for flag, vals in _VALUE_CHOICES.items():
        lines.append(
            f'{pad}{flag}) COMPREPLY=( $(compgen -W "{" ".join(vals)}" -- "$cur") ); return 0 ;;'
        )
    return "\n".join(lines)


def _gen_zsh() -> str:
    debug_tip = tr(_FLAG_TIPS["--debug"])
    return f"""#compdef onomedit onomedit.exe onomedit-cli onomedit-cli.exe
# zsh completion for onomedit
# 生成: onomedit completion zsh
# 安装: 放到 fpath, 如 ~/.zfunc/_onomedit, 并确保 ~/.zfunc 在 fpath 中
#       然后 compinit.

_onomedit() {{
    local -a commands
    commands=(
        'completion:生成 shell 补全脚本'
        'config:查看/设置配置'
        'gui:启动图形界面'
        'help:显示帮助信息'
        'history:查看重命名日志'
        'rename:编辑器模式批量重命名'
        'restore:恢复重命名'
        'version:版本信息'
    )

    while (( CURRENT > 2 )) && [[ "$words[2]" == --debug ]]; do
        shift words
        (( CURRENT-- ))
    done

    if (( CURRENT == 2 )); then
        _describe -t commands 'onomedit 子命令' commands
        _arguments -s '--debug[{debug_tip}]'
        return
    fi

    case "$words[2]" in
        rename)
            _arguments -s \\
{_zsh_rename_args()}
            ;;
        restore)
            _arguments -s '--all[恢复全部历史]' '--partial[编辑器筛选日志行]' '--yes[跳过恢复确认]' '--debug[{debug_tip}]'
            ;;
        history)
            if (( CURRENT == 3 )); then
                local -a history_actions
                history_actions=(
                    'clear:{tr("清空历史")}'
                )
                _describe -t actions '{tr("操作")}' history_actions
                _arguments -s '--all[{tr("查看全部历史")}]' '--debug[{debug_tip}]'
            elif [[ "$words[3]" == clear ]]; then
                _arguments -s '--yes[{tr("跳过清空确认")}]' '--debug[{debug_tip}]'
            else
                _arguments -s '--debug[{debug_tip}]'
            fi
            ;;
        config)
            if (( CURRENT == 5 )) && [[ "$words[3]" == set && "$words[4]" == language ]]; then
                _values 'language' zh-CN en-US
            elif (( CURRENT == 4 )) && [[ "$words[3]" == set ]]; then
                _values 'key' {_config_key_list()}
            elif (( CURRENT == 3 )); then
                local -a config_actions
                config_actions=(
                    'set:设置配置项'
                    'set-editor:设置编辑器'
                    'reset:重置默认配置'
                )
                _describe -t actions 'config {tr("操作")}' config_actions
                _arguments -s '--debug[{debug_tip}]'
            elif [[ "$words[3]" != set-editor ]]; then
                _arguments -s '--debug[{debug_tip}]'
            fi
            ;;
        completion)
            if (( CURRENT == 3 )); then
                _values 'shell' {_shell_list()}
                _arguments -s '--debug[{debug_tip}]'
            else
                _arguments -s '--debug[{debug_tip}]'
            fi
            ;;
        help)
            if (( CURRENT == 3 )); then
                _values 'topic' completion config gui help history rename restore version
                _arguments -s '--debug[{debug_tip}]'
            else
                _arguments -s '--debug[{debug_tip}]'
            fi
            ;;
        gui|version)
            _arguments -s '--debug[{debug_tip}]'
            ;;
    esac
}}

_onomedit
"""


def _zsh_rename_args() -> str:
    lines = [
        f"                '--debug[{tr(_FLAG_TIPS['--debug'])}]'",
        "                '--dry-run[预览不执行]'",
        "                '--no-editor[跳过编辑器]'",
        f"                '--no-gitignore[{_flag_tip('--no-gitignore')}]'",
        f"                '--absolute[{tr(_FLAG_TIPS['--absolute'])}]'",
        "                '--multi-tab[多标签编辑器]'",
        "                '--reverse[反转顺序]'",
        "                '(-r --recursive)'{-r,--recursive}'[递归匹配通配符]'",
        "                '--timeout=[编辑器等待超时]:秒'",
        "                '--depth=[目录搜索深度]:层级'",
        "                '--path-type=[路径类型]:类型:(full name stem ext)'",
        "                '--sort-by=[重命名顺序]:键:(default name path mtime ctime size)'",
        "                '*--exclude=[排除类型]:类型:(f file d dir l link r readonly h hidden s system)'",
        "                '*:文件:_files'",
    ]
    return " \\\n".join(lines)


def _gen_pwsh() -> str:
    words = _sub_list()
    return f"""# PowerShell completion for onomedit
# 生成: onomedit completion pwsh
# 安装: 把下面内容写入 $PROFILE (或单独文件后在 profile 中 . 或 Import)

Register-ArgumentCompleter -Native -CommandName onomedit, onomedit.exe, onomedit-cli, onomedit-cli.exe -ScriptBlock {{
    param($wordToComplete, $commandAst, $cursorPosition)

    # 已敲入的参数（不含最后一个补全中的词）
    $tokens = $commandAst.CommandElements | ForEach-Object {{ $_.Extent.Text }}
    # 已知子命令；只有完整命中才视为子命令。否则视为第一级补全——CommandElements
    # 会把正在补全的半截词也算作元素，直接取 $tokens[1] 会让一级子命令补全失效。
    $cmds = '{words}'.Split(' ')

    # 值型选项的取值
    $valueMap = @{{
        '--path-type' = 'full','name','stem','ext'
        '--sort-by'   = 'default','name','path','mtime','ctime','size'
        '--exclude'   = 'f','file','d','dir','l','link','r','readonly','h','hidden','s','system'
    }}
    $configKeys = '{_config_key_list()}'.Split(' ')

    {_pwsh_main_body(words)}
}}
"""


def _pwsh_main_body(words: str) -> str:
    # 在命令字面上构造完整脚本体；每行缩进对齐到 scriptblock 内
    body = f"""    # 当前补全目标前一个参数（用于值型选项）
    $prevIdx = if ($tokens.Count -gt 1 -and $tokens[-1] -eq $wordToComplete -and $wordToComplete -ne '') {{
        $tokens.Count - 2
    }} else {{
        $tokens.Count - 1
    }}
    $argIdx = $prevIdx + 1
    $last = if ($prevIdx -ge 0) {{ $tokens[$prevIdx] }} else {{ '' }}
    $cmdIdx = 1
    while ($cmdIdx -le $prevIdx -and $tokens[$cmdIdx] -eq '--debug') {{
        $cmdIdx++
    }}
    $cmd = if ($cmdIdx -le $prevIdx -and $cmds -contains $tokens[$cmdIdx]) {{ $tokens[$cmdIdx] }} else {{ '' }}
    $subArgIdx = $argIdx - $cmdIdx

    if ($cmd -eq 'config') {{
        $actIdx = $cmdIdx + 1
        while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
            $actIdx++
        }}
        if ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'set') {{
            if ($argIdx -eq ($actIdx + 2) -and $tokens.Count -gt ($actIdx + 1) -and $tokens[$actIdx + 1] -eq 'language') {{
                'zh-CN','en-US' | Where-Object {{ $_ -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
                return
            }}
            if ($argIdx -eq ($actIdx + 1)) {{
                $setCandidates = if ($wordToComplete.StartsWith('-')) {{ @('--debug') }} else {{ $configKeys }}
                $setCandidates | Where-Object {{ $_ -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
                return
            }}
            if ($wordToComplete.StartsWith('-')) {{
                @('--debug') | Where-Object {{ $_ -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
            }}
            return
        }}
    }}
    if ($cmd -eq 'rename') {{
        $valueFlag = $last
        if (-not $valueMap.ContainsKey($valueFlag) -and -not $wordToComplete.StartsWith('-')) {{
            for ($i = $prevIdx; $i -gt $cmdIdx; $i--) {{
                if ($tokens[$i].StartsWith('-')) {{
                    if ($tokens[$i] -eq '--exclude') {{ $valueFlag = '--exclude' }}
                    break
                }}
            }}
        }}
        if ($valueMap.ContainsKey($valueFlag)) {{
            $valueMap[$valueFlag] | Where-Object {{ $_ -like "$wordToComplete*" }} |
                ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
            return
        }}
    }}

    $candidates = @()
    switch ($cmd) {{
        '' {{ $candidates = @($cmds) + '--debug' }}
        'rename' {{
            $candidates = {",".join(repr(flag) for flag in _BOOL_FLAGS["rename"])},
                '--timeout','--depth','--sort-by','--exclude','--path-type'
        }}
        'restore' {{ $candidates = '--all','--partial','--yes','--debug' }}
        'history' {{
            $actIdx = $cmdIdx + 1
            while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
                $actIdx++
            }}
            if ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'clear') {{
                $candidates = '--yes','--debug'
            }} elseif ($argIdx -eq $actIdx) {{
                $candidates = 'clear','--all','--debug'
            }} elseif ($wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }}
        }}
        'config'  {{
            $actIdx = $cmdIdx + 1
            while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
                $actIdx++
            }}
            if ($argIdx -eq $actIdx) {{
                $candidates = if ($wordToComplete.StartsWith('-')) {{ @('--debug') }} else {{ 'set','set-editor','reset' }}
            }} elseif ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'reset' -and $wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }}
        }}
        'completion' {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }} elseif ($subArgIdx -eq 1) {{
                $candidates = {_ps_shell_array()}
            }}
        }}
        'help'    {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }} elseif ($subArgIdx -eq 1) {{
                $candidates = '{words}'.Split(' ')
            }}
        }}
        'gui'     {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }}
        }}
        'version' {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = @('--debug')
            }}
        }}
        default   {{ $candidates = @() }}
    }}

    $candidates | Where-Object {{ $_ -like "$wordToComplete*" }} |
        ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }}
"""
    # 缩进两格，使其落在 Register-ArgumentCompleter 的 scriptblock 内
    return "\n".join("  " + ln for ln in body.splitlines())


def _gen_fish() -> str:
    debug_tip = tr(_FLAG_TIPS["--debug"])
    lines = [
        "# fish completion for onomedit",
        "# 生成: onomedit completion fish",
        "# 安装到 ~/.config/fish/completions/onomedit.fish",
        "",
    ]
    for sub in SUBCOMMANDS:
        lines.append(f"complete -c onomedit -f -n '__fish_use_subcommand' -a '{sub}'")
    lines.append(
        f"complete -c onomedit -f -n '__fish_use_subcommand' -l debug -d '{debug_tip}'"
    )
    lines.append("")
    lines.extend(
        _fish_sub(
            "rename",
            [flag for flag in _BOOL_FLAGS["rename"] if flag.startswith("--")],
            {
                "--path-type": "full name stem ext",
                "--sort-by": "default name path mtime ctime size",
                "--exclude": "f file d dir l link r readonly h hidden s system",
                "--timeout": "",
                "--depth": "",
            },
            no_files=False,
        )
    )
    lines.append(
        f"complete -c onomedit -n '__fish_seen_subcommand_from rename' -s r -d '{tr(_FLAG_TIPS['-r'])}'"
    )
    lines.extend(_fish_sub("restore", ["--all", "--partial", "--yes", "--debug"], {}))
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from history; and not __fish_seen_subcommand_from clear; and __fish_is_nth_token 2' -a 'clear' -d '{tr('清空历史')}'"
    )
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from history; and not __fish_seen_subcommand_from clear' -l all -d '{tr('查看全部历史')}'"
    )
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from history; and __fish_seen_subcommand_from clear' -l yes -d '{tr('跳过清空确认')}'"
    )
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from history completion help gui version' -l debug -d '{debug_tip}'"
    )
    lines.extend(_fish_sub("config", [], {}))
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from config; and not __fish_seen_subcommand_from set-editor' -l debug -d '{debug_tip}'"
    )
    lines.append(
        "complete -c onomedit -f -n '__fish_seen_subcommand_from config; and __fish_is_nth_token 2' -a 'set set-editor reset'"
    )
    lines.append(
        f"complete -c onomedit -f -n '__fish_seen_subcommand_from config; and __fish_seen_subcommand_from set; and __fish_is_nth_token 3' -a '{_config_key_list()}'"
    )
    lines.append(
        "complete -c onomedit -f -n '__fish_seen_subcommand_from config; and __fish_seen_subcommand_from set; and __fish_seen_subcommand_from language; and __fish_is_nth_token 4' -a 'zh-CN en-US'"
    )
    lines.append(
        "complete -c onomedit -f -n '__fish_seen_subcommand_from completion; and __fish_is_nth_token 2' -a 'bash zsh pwsh fish psc'"
    )
    lines.append(
        "complete -c onomedit -f -n '__fish_seen_subcommand_from help; and __fish_is_nth_token 2' -a 'completion config gui help history rename restore version'"
    )
    lines.append("complete -c onomedit.exe -w onomedit")
    lines.append("complete -c onomedit-cli -w onomedit")
    lines.append("complete -c onomedit-cli.exe -w onomedit")
    return "\n".join(lines) + "\n"


def _fish_sub(
    sub: str, bools: list[str], value_flags: dict[str, str], *, no_files: bool = True
) -> list[str]:
    lines = []
    cond = f"__fish_seen_subcommand_from {sub}"
    file_flag = " -f" if no_files else ""
    for flag in bools:
        lines.append(
            f"complete -c onomedit{file_flag} -n '{cond}' -l {flag[2:]} -d '{_flag_tip(flag)}'"
        )
    for flag, vals in value_flags.items():
        name = flag[2:]
        if vals:
            lines.append(
                f"complete -c onomedit{file_flag} -n '{cond}' -l {name} -x -a '{vals}' -d '{tr(_FLAG_TIPS.get(flag, flag))}'"
            )
        else:
            lines.append(
                f"complete -c onomedit{file_flag} -n '{cond}' -l {name} -r -d '{name}'"
            )
    lines.append("")
    return lines


def _ps_item(name: str, tip: str, indent: int = 8) -> str:
    """生成 PSCompletions 候选行 `@{ name='..'; tip='..' }`（带缩进）。"""
    return f"{' ' * indent}@{{ name='{name}'; tip='{tip}' }}"


def _ps_value_block(flag: str) -> str:
    """生成 valueMap 中一个值型选项的候选块（键 + 各取值候选，同行逗号分隔）。"""
    pad = " " * 12
    lines = [f"        '{flag}' = @("]
    vals = _VALUE_TIPS[flag]
    for i, v in enumerate(vals):
        comma = "," if i < len(vals) - 1 else ""
        lines.append(f"{pad}@{{ name='{v}'; tip='{tr(_VALUE_TIPS[flag][v])}' }}{comma}")
    lines.append("        )")
    return "\n".join(lines)


def _gen_psc() -> str:
    """PSCompletions 自定义补全器：候选带中文 tip，注册为 -CommandName 普通补全。"""
    words = _sub_list()
    debug_tip = tr(_FLAG_TIPS["--debug"])
    subs = "\n".join(_ps_item(s, tr(_SUB_TIPS[s])) for s in SUBCOMMANDS)
    rename_opts = "\n".join(
        _ps_item(f, _flag_tip(f))
        for f in _BOOL_FLAGS["rename"] + _VALUE_FLAGS["rename"]
    )
    history_clear_opts = (
        _ps_item("clear", tr("清空历史")),
        _ps_item("--all", tr("查看全部历史")),
        _ps_item("--debug", debug_tip),
    )
    value = "\n".join(_ps_value_block(f) for f in _VALUE_TIPS)
    shells = "\n".join(
        _ps_item(s, tr("生成 {shell} 补全", shell=s), indent=12)
        for s in supported_shells()
    )
    return f"""# PSCompletions completion for onomedit
# 生成: onomedit completion psc
# 用法: 配合 PSCompletions 模块（候选带 tip 提示）。把本脚本存为独立文件后在
#       $PROFILE 中 . 加载，或按 PSCompletions 的做法放置为补全文件。

Register-ArgumentCompleter -CommandName onomedit, onomedit.exe, onomedit-cli, onomedit-cli.exe -ScriptBlock {{
    param($wordToComplete, $commandAst, $cursorPosition)

    # 已敲入的完成参数；不含正在补全的半截词，由 prevIdx 处理。
    $tokens = $commandAst.CommandElements | ForEach-Object {{ $_.Extent.Text }}
    $cmds = '{words}'.Split(' ')

    # 子命令候选（带 tip）
    $commands = @(
{subs}
    )
    $debugOpt = @(@{{ name='--debug'; tip='{debug_tip}' }})

    # 值型选项 -> 取值候选（带 tip）
    $valueMap = @{{
{value}
    }}
    $configKeys = '{_config_key_list()}'.Split(' ')

    # rename 子命令的选项候选（带 tip）；布尔选项与值型选项
    $renameOpts = @(
{rename_opts}
    )

    # 值型选项判断：末位已是完成选项看末位；末位是正补的取值则看前一个。
    $prevIdx = if ($tokens.Count -gt 1 -and $tokens[-1] -eq $wordToComplete -and $wordToComplete -ne '') {{
        $tokens.Count - 2
    }} else {{
        $tokens.Count - 1
    }}
    $argIdx = $prevIdx + 1
    $last = if ($prevIdx -ge 0) {{ $tokens[$prevIdx] }} else {{ '' }}
    $cmdIdx = 1
    while ($cmdIdx -le $prevIdx -and $tokens[$cmdIdx] -eq '--debug') {{
        $cmdIdx++
    }}
    $cmd = if ($cmdIdx -le $prevIdx -and $cmds -contains $tokens[$cmdIdx]) {{ $tokens[$cmdIdx] }} else {{ '' }}
    $subArgIdx = $argIdx - $cmdIdx

    if ($cmd -eq 'config') {{
        $actIdx = $cmdIdx + 1
        while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
            $actIdx++
        }}
        if ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'set') {{
            if ($argIdx -eq ($actIdx + 2) -and $tokens.Count -gt ($actIdx + 1) -and $tokens[$actIdx + 1] -eq 'language') {{
                @(
                    @{{ name='zh-CN'; tip='{tr("简体中文")}' }}
                    @{{ name='en-US'; tip='English' }}
                ) | Where-Object {{ $_.name -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
                return
            }}
            if ($argIdx -eq ($actIdx + 1)) {{
                if ($wordToComplete.StartsWith('-')) {{
                    $debugOpt | Where-Object {{ $_.name -like "$wordToComplete*" }} |
                        ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
                    return
                }}
                $configKeys | ForEach-Object {{ [PSCustomObject]@{{ name=$_; tip=$_ }} }} |
                    Where-Object {{ $_.name -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
                return
            }}
            if ($wordToComplete.StartsWith('-')) {{
                $debugOpt | Where-Object {{ $_.name -like "$wordToComplete*" }} |
                    ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
            }}
            return
        }}
    }}
    if ($cmd -eq 'rename') {{
        $valueFlag = $last
        if (-not $valueMap.ContainsKey($valueFlag) -and -not $wordToComplete.StartsWith('-')) {{
            for ($i = $prevIdx; $i -gt $cmdIdx; $i--) {{
                if ($tokens[$i].StartsWith('-')) {{
                    if ($tokens[$i] -eq '--exclude') {{ $valueFlag = '--exclude' }}
                    break
                }}
            }}
        }}
        if ($valueMap.ContainsKey($valueFlag)) {{
            $valueMap[$valueFlag] | Where-Object {{ $_.name -like \"$wordToComplete*\" }} |
                ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
            return
        }}
    }}

    $candidates = @()
    switch ($cmd) {{
        ''           {{ $candidates = $commands + $debugOpt }}
        'rename'     {{ $candidates = $renameOpts }}
        'restore'    {{ $candidates = @(@{{ name='--all'; tip='恢复全部历史' }}, @{{ name='--partial'; tip='用编辑器筛选日志行' }}, @{{ name='--yes'; tip='跳过恢复确认' }}, @{{ name='--debug'; tip='{debug_tip}' }}) }}
        'history'    {{
            $actIdx = $cmdIdx + 1
            while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
                $actIdx++
            }}
            if ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'clear') {{
                $candidates = @(@{{ name='--yes'; tip='{tr("跳过清空确认")}' }}, @{{ name='--debug'; tip='{debug_tip}' }})
            }} elseif ($argIdx -eq $actIdx) {{
                $candidates = @(
{chr(10).join(history_clear_opts)}
                )
            }} elseif ($wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }}
        }}
        'config'     {{
            $actIdx = $cmdIdx + 1
            while ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq '--debug') {{
                $actIdx++
            }}
            if ($argIdx -eq $actIdx) {{
                if ($wordToComplete.StartsWith('-')) {{
                    $candidates = $debugOpt
                }} else {{
                    $candidates = @(@{{ name='set'; tip='设置配置项' }}, @{{ name='set-editor'; tip='设置编辑器' }}, @{{ name='reset'; tip='重置默认配置' }})
                }}
            }} elseif ($actIdx -le $prevIdx -and $tokens[$actIdx] -eq 'reset' -and $wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }}
        }}
        'completion' {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }} elseif ($subArgIdx -eq 1) {{
                $candidates = @(
{shells}
                )
            }}
        }}
        'help'       {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }} elseif ($subArgIdx -eq 1) {{
                $candidates = $commands
            }}
        }}
        'gui'        {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }}
        }}
        'version'    {{
            if ($wordToComplete.StartsWith('-')) {{
                $candidates = $debugOpt
            }}
        }}
        default      {{ $candidates = @() }}
    }}

    $candidates | Where-Object {{ $_.name -like \"$wordToComplete*\" }} |
        ForEach-Object {{ [System.Management.Automation.CompletionResult]::new($_.name, $_.name, 'ParameterValue', $_.tip) }}
}}
"""


_GENERATORS = {
    "bash": _gen_bash,
    "zsh": _gen_zsh,
    "pwsh": _gen_pwsh,
    "fish": _gen_fish,
    "psc": _gen_psc,
}
