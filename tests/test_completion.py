"""CLI 补全生成：completion 子命令与各 shell 脚本内容守卫。"""

import json
import os
import shlex
import shutil
import subprocess

import pytest

from onomedit.cli import build_parser
from onomedit.core import completion


def _all_subs() -> list[str]:
    return list(completion.SUBCOMMANDS)


def test_supported_shells_order():
    assert completion.supported_shells() == ("bash", "zsh", "pwsh", "fish", "psc")


def test_unknown_shell_rejected():
    with pytest.raises(ValueError):
        completion.completion_for("tcsh")


def test_powershell_alias_maps_to_pwsh():
    assert completion.completion_for("powershell") == completion.completion_for("pwsh")


def test_every_shell_mentions_all_subcommands():
    for name in completion.supported_shells():
        script = completion.completion_for(name)
        for sub in _all_subs():
            assert sub in script, f"{name} 补全缺子命令 {sub}"


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_completes_recursive(shell):
    script = completion.completion_for(shell)
    if shell == "fish":
        assert "-l recursive" in script
        assert "-s r " in script
    else:
        assert "--recursive" in script
        assert "-r" in script


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_completes_no_gitignore(shell):
    script = completion.completion_for(shell)
    assert ("-l no-gitignore" if shell == "fish" else "--no-gitignore") in script


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_completes_restore_yes(shell):
    script = completion.completion_for(shell)
    assert ("-l yes" if shell == "fish" else "--yes") in script


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_completes_history_clear_in_the_right_context(shell):
    script = completion.completion_for(shell)
    if shell == "bash":
        assert (
            'comps="clear --all --debug"' in script
            and 'comps="--yes --debug"' in script
        )
        assert 'elif [ "${COMP_WORDS[act_idx]}" = "clear" ]; then' in script
    elif shell == "zsh":
        assert "'clear:清空历史'" in script
        assert "if (( CURRENT == 3 )); then" in script
        assert "'--yes[跳过清空确认]'" in script
        assert "'--all[查看全部历史]'" in script
    elif shell == "pwsh":
        assert "'history' {" in script and "$tokens[$actIdx] -eq 'clear'" in script
        assert "$candidates = 'clear','--all','--debug'" in script
        assert "$candidates = '--yes','--debug'" in script
    elif shell == "fish":
        assert (
            "__fish_seen_subcommand_from history; and not __fish_seen_subcommand_from clear; and __fish_is_nth_token 2"
            in script
        )
        assert "-a 'clear'" in script
        assert (
            "__fish_seen_subcommand_from history; and __fish_seen_subcommand_from clear"
            in script
        )
        assert "-l yes" in script
    else:
        assert "'history'" in script and "$tokens[$actIdx] -eq 'clear'" in script
        assert "name='clear'" in script and "name='--yes'" in script
        assert "name='--all'" in script


def test_restore_yes_completion_tip_is_localized():
    from onomedit import i18n

    previous = i18n.get_language()
    try:
        i18n.set_language("zh-CN")
        assert "tip='跳过恢复确认'" in completion.completion_for("psc")
        i18n.set_language("en-US")
        script = completion.completion_for("psc")
        assert "tip='Skip restore confirmation'" in script
        assert "跳过恢复确认" not in script
    finally:
        i18n.set_language(previous)


def test_bash_covers_rename_and_config():
    script = completion.completion_for("bash")
    for flag in (
        "--dry-run",
        "--no-editor",
        "--multi-tab",
        "--reverse",
        "--path-type",
        "--sort-by",
    ):
        assert flag in script
    for action in ("set", "set-editor", "reset"):
        assert action in script


def test_bash_value_choices_present():
    script = completion.completion_for("bash")
    for vals in completion._VALUE_CHOICES.values():
        for v in vals:
            assert v in script, f"bash 取值缺 {v}"


def test_zsh_covers_rename_options():
    script = completion.completion_for("zsh")
    for flag in ("--dry-run", "--timeout", "--path-type", "--sort-by", "--exclude"):
        assert flag in script


def test_zsh_value_candidates_embedded():
    script = completion.completion_for("zsh")
    assert "full name stem ext" in script
    assert "default name path mtime ctime size" in script


def test_pwsh_registers_completer_and_values():
    script = completion.completion_for("pwsh")
    assert "Register-ArgumentCompleter" in script
    # exe 调用（打包后的 onomedit.exe）同样触发补全
    assert "-CommandName onomedit, onomedit.exe" in script
    assert "--path-type" in script and "full" in script
    assert (
        "$prevIdx = if ($tokens.Count -gt 1 -and $tokens[-1] -eq "
        "$wordToComplete -and $wordToComplete -ne '')" in script
    )
    assert "$tokens.Count - 2" in script
    assert "$last = if ($prevIdx -ge 0) { $tokens[$prevIdx] } else { '' }" in script


def test_fish_covers_subcommands_and_flags():
    script = completion.completion_for("fish")
    assert "complete -c onomedit" in script
    assert "set set-editor reset" in script
    assert "-l dry-run" in script


def test_psc_is_custom_completer_with_tips():
    script = completion.completion_for("psc")
    # 普通命令名 + exe（打包后的 onomedit.exe 也触发），-Tip 非 Native 补全
    assert "Register-ArgumentCompleter -CommandName onomedit, onomedit.exe" in script
    assert "-Native" not in script
    # 候选带中文 tip
    assert "tip='生成 shell 补全脚本'" in script
    assert "tip='编辑器模式批量重命名'" in script
    # 值型选项取值
    assert "tip='相对当前位置的完整路径'" in script and "full" in script


def test_cli_parses_completion_shell():
    args = build_parser().parse_args(["completion", "zsh"])
    assert args.shell == "zsh"
    assert args.handler is not None


def test_cli_parses_no_gitignore_flag():
    args = build_parser().parse_args(["rename", "--no-gitignore"])
    assert args.no_gitignore is True


def test_cli_rejects_unknown_shell():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["completion", "tcsh"])


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_generated_scripts_localize_all_program_text_and_keep_contract(shell):
    from onomedit import i18n

    previous = i18n.get_language()
    try:
        i18n.set_language("zh-CN")
        chinese = completion.completion_for(shell)
        i18n.set_language("en-US")
        english = completion.completion_for(shell)
    finally:
        i18n.set_language(previous)

    assert chinese.endswith("\n") and english.endswith("\n")
    assert "\r\n" not in chinese and "\r\n" not in english
    if shell == "fish":
        assert "-l absolute" in chinese and "-l absolute" in english
    else:
        assert "--absolute" in chinese and "--absolute" in english
    if shell == "fish":
        assert "-l recursive" in chinese and "-l recursive" in english
        assert "-l path-type" in chinese and "full" in chinese
        assert "-l path-type" in english and "full" in english
    else:
        assert "--recursive" in chinese and "--recursive" in english
        assert "--path-type" in chinese and "full" in chinese
        assert "--path-type" in english and "full" in english
    assert not any("\u4e00" <= char <= "\u9fff" for char in english)
    assert ("# 生成:" in chinese) and ("# Generate:" in english)
    if shell == "psc":
        assert "tip='Batch rename in editor mode'" in english
        assert "tip='File name only'" in english
        assert "tip='Generate bash completion'" in english


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_generated_scripts_complete_config_keys_and_language_values(shell):
    script = completion.completion_for(shell)
    for candidate in ("language", "editor_timeout", "path_type"):
        assert candidate in script
    assert "zh-CN" in script and "en-US" in script


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash runtime is unavailable")
def test_bash_config_completion_candidates_follow_token_position():
    cases = (
        (("onomedit", "config", "s"), "set set-editor"),
        (("onomedit", "config", "set", "path"), "path_type"),
        (("onomedit", "config", "set", "language", "e"), "en-US"),
        (("onomedit", "config", "set", "path_type", "s"), ""),
        (("onomedit", "config", "set-editor", "s"), ""),
        (("onomedit", "history", "c"), "clear"),
        (("onomedit", "history", "--"), "--all --debug"),
        (("onomedit", "history", "clear", "--"), "--yes --debug"),
    )
    script = completion.completion_for("bash")
    for tokens, expected in cases:
        words = " ".join(shlex.quote(token) for token in tokens)
        cword = len(tokens) - 1
        invocation = (
            f"COMP_WORDS=({words}); COMP_CWORD={cword}; _onomedit; "
            "printf '%s\\n' \"${COMPREPLY[@]}\""
        )
        result = subprocess.run(
            _bash_command() + ["-c", script + "\n" + invocation],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        assert " ".join(result.stdout.split()) == expected


def _bash_command():
    executable = shutil.which("bash")
    if os.name == "nt" and executable.lower().endswith("system32\\bash.exe"):
        # The legacy WSL bash.exe wrapper expands variables before invoking bash.
        return [shutil.which("wsl.exe"), "--exec", "/bin/bash"]
    return [executable]


@pytest.mark.skipif(
    shutil.which("pwsh") is None, reason="PowerShell runtime is unavailable"
)
@pytest.mark.parametrize("shell", ["pwsh", "psc"])
def test_pwsh_config_completion_candidates_follow_token_position(shell):
    cases = [
        ("onomedit config ", ""),
        ("onomedit config s", "s"),
        ("onomedit config set path", "path"),
        ("onomedit config set language en", "en"),
        ("onomedit config set language ", ""),
        ("onomedit config set path_type s", "s"),
        ("onomedit config set path_type ", ""),
        ("onomedit config set-editor s", "s"),
        ("onomedit config reset ", ""),
        ("onomedit config set language en-US ", ""),
    ]
    powershell_cases = ",".join(
        f"@{{line='{line}'; word='{word}'}}" for line, word in cases
    )
    command = (
        """
function Register-ArgumentCompleter {
    param([switch]$Native, [string[]]$CommandName, [scriptblock]$ScriptBlock)
    $script:completer = $ScriptBlock
}
"""
        + completion.completion_for(shell)
        + f"""
$results = foreach ($case in @({powershell_cases})) {{
    $line = $case.line
    $ast = [System.Management.Automation.Language.Parser]::ParseInput($line, [ref]$null, [ref]$null)
    $commandAst = $ast.Find({{ param($node) $node -is [System.Management.Automation.Language.CommandAst] }}, $true)
    $matches = @(& $script:completer $case.word $commandAst $line.Length | ForEach-Object CompletionText)
    [PSCustomObject]@{{ line = $line; candidates = @($matches) }}
}}
$results | ConvertTo-Json -Compress
"""
    )
    result = subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-Command", command],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    rows = json.loads(result.stdout)
    expected = [
        ["set", "set-editor", "reset"],
        ["set", "set-editor"],
        ["path_type"],
        ["en-US"],
        ["zh-CN", "en-US"],
        [],
        [],
        [],
        [],
        [],
    ]
    assert [row["candidates"] for row in rows] == expected


def test_zsh_and_fish_config_templates_guard_each_argument_position():
    zsh = completion.completion_for("zsh")
    config_case = zsh.split("        config)\n", 1)[1].split("        completion)", 1)[
        0
    ]
    assert "(( CURRENT == 3 ))" in config_case
    assert '(( CURRENT == 4 )) && [[ "$words[3]" == set ]]' in config_case
    assert (
        '(( CURRENT == 5 )) && [[ "$words[3]" == set && "$words[4]" == language ]]'
        in config_case
    )
    assert "_describe -t actions" in config_case

    fish = completion.completion_for("fish")
    assert "__fish_is_nth_token 2" in fish
    assert "__fish_is_nth_token 3" in fish
    assert "__fish_is_nth_token 4" in fish
    assert "__fish_seen_subcommand_from language; and __fish_is_nth_token 4" in fish
    assert "__fish_seen_argument language" not in fish


def test_zsh_language_candidates_match_the_language_value_token_only():
    import re

    zsh = completion.completion_for("zsh")
    config_case = zsh.split("        config)\n", 1)[1].split("        completion)", 1)[
        0
    ]
    match = re.search(
        r"if \(\( CURRENT == (?P<current>\d+) \)\) && \[\[ (?P<checks>.*?) \]\]; then\s+"
        r"_values 'language' (?P<candidates>[^\n]+)",
        config_case,
        re.DOTALL,
    )
    assert match is not None
    current_position = int(match.group("current"))
    token_checks = [
        (int(index), value)
        for index, value in re.findall(
            r'"\$words\[(\d+)\]" == ([a-z-]+)', match.group("checks")
        )
    ]
    candidates = match.group("candidates").split()

    def language_candidates(words, current):
        if current != current_position:
            return []
        if not all(
            index < len(words) and words[index - 1] == value
            for index, value in token_checks
        ):
            return []
        return candidates

    assert language_candidates(["onomedit", "config", "set", "language", "en"], 5) == [
        "zh-CN",
        "en-US",
    ]
    assert (
        language_candidates(["onomedit", "config", "set", "path_type", "en"], 5) == []
    )
    assert language_candidates(["onomedit", "config", "language", "set", "en"], 5) == []
    assert language_candidates(["onomedit", "config", "set", "language"], 4) == []


def test_zsh_history_clear_candidate_uses_current_word_position():
    script = completion.completion_for("zsh")
    history_case = script.split("        history)\n", 1)[1].split("        config)", 1)[
        0
    ]
    assert "if (( CURRENT == 3 )); then" in history_case
    assert "'clear:清空历史'" in history_case
    assert "_describe -t actions" in history_case
    assert "_arguments -s '--all[查看全部历史]'" in history_case


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_registers_all_binary_names(shell):
    script = completion.completion_for(shell)
    for binary in ("onomedit", "onomedit.exe", "onomedit-cli", "onomedit-cli.exe"):
        assert binary in script, f"{shell} missing binary {binary}"


def test_psc_does_not_mutate_global_console_encoding():
    script = completion.completion_for("psc")
    assert "InputEncoding" not in script
    assert "OutputEncoding" not in script


def test_fish_rename_allows_file_completion_and_zsh_exclude_is_repeatable():
    fish = completion.completion_for("fish")
    rename_lines = [
        line
        for line in fish.splitlines()
        if "__fish_seen_subcommand_from rename" in line
    ]
    assert rename_lines
    assert all(" -f " not in line for line in rename_lines)

    zsh = completion.completion_for("zsh")
    assert "'*--exclude=[排除类型]" in zsh
    help_case = zsh.split("        help)\n", 1)[1]
    assert "if (( CURRENT == 3 )); then" in help_case


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash runtime is unavailable")
def test_bash_completion_edge_cases():
    cases = (
        (("onomedit", "completion", ""), "bash zsh pwsh fish psc"),
        (("onomedit", "completion", "bash", ""), ""),
        (("onomedit", "help", "re"), "rename restore"),
        (("onomedit", "help", "rename", "re"), ""),
        (("onomedit", "rename", "--path"), "--path-type"),
        (("onomedit", "rename", "--path-type", "f"), "full"),
        (("onomedit", "rename", "--exclude", "h", "d"), "d dir"),
        (("onomedit", "rename", "--exclude", "h", "--dr"), "--dry-run"),
        (("onomedit", "config", "set-editor", "--path-type", "f"), ""),
        (("onomedit", "config", "set", "editor", "set", "path"), ""),
        (("onomedit", "config", "set", "editor", "language", "e"), ""),
    )
    script = completion.completion_for("bash")
    for tokens, expected in cases:
        words = " ".join(shlex.quote(token) for token in tokens)
        cword = len(tokens) - 1
        invocation = (
            f"COMP_WORDS=({words}); COMP_CWORD={cword}; _onomedit; "
            "printf '%s\\n' \"${COMPREPLY[@]}\""
        )
        result = subprocess.run(
            _bash_command() + ["-c", script + "\n" + invocation],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        assert " ".join(result.stdout.split()) == expected


@pytest.mark.skipif(
    shutil.which("pwsh") is None, reason="PowerShell runtime is unavailable"
)
@pytest.mark.parametrize("shell", ["pwsh", "psc"])
def test_pwsh_and_psc_completion_edge_cases(shell):
    cases = [
        ("onomedit rename --path-type f", "f"),
        ("onomedit rename --exclude h d", "d"),
        ("onomedit rename --exclude h --dr", "--dr"),
        ("onomedit config set-editor --path-type f", "f"),
        ("onomedit config set editor set ", ""),
        ("onomedit config set editor language ", ""),
        ("onomedit completion ", ""),
        ("onomedit completion bash ", ""),
        ("onomedit help re", "re"),
        ("onomedit help rename re", "re"),
    ]
    powershell_cases = ",".join(
        f"@{{line='{line}'; word='{word}'}}" for line, word in cases
    )
    command = (
        """
function Register-ArgumentCompleter {
    param([switch]$Native, [string[]]$CommandName, [scriptblock]$ScriptBlock)
    $script:completer = $ScriptBlock
}
"""
        + completion.completion_for(shell)
        + f"""
$results = foreach ($case in @({powershell_cases})) {{
    $line = $case.line
    $ast = [System.Management.Automation.Language.Parser]::ParseInput($line, [ref]$null, [ref]$null)
    $commandAst = $ast.Find({{ param($node) $node -is [System.Management.Automation.Language.CommandAst] }}, $true)
    $matches = @(& $script:completer $case.word $commandAst $line.Length | ForEach-Object CompletionText)
    [PSCustomObject]@{{ line = $line; candidates = @($matches) }}
}}
$results | ConvertTo-Json -Compress
"""
    )
    result = subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-Command", command],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    rows = json.loads(result.stdout)
    expected = [
        ["full"],
        ["d", "dir"],
        ["--dry-run"],
        [],
        [],
        [],
        ["bash", "zsh", "pwsh", "fish", "psc"],
        [],
        ["rename", "restore"],
        [],
    ]
    assert [row["candidates"] for row in rows] == expected


@pytest.mark.parametrize("shell", completion.supported_shells())
def test_every_shell_completes_debug_in_both_languages(shell):
    from onomedit import i18n

    previous = i18n.get_language()
    try:
        i18n.set_language("zh-CN")
        zh_script = completion.completion_for(shell)
        i18n.set_language("en-US")
        en_script = completion.completion_for(shell)
    finally:
        i18n.set_language(previous)

    for script in (zh_script, en_script):
        assert "\r\n" not in script
        assert ("-l debug" if shell == "fish" else "--debug") in script

    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_script)
    if shell in ("zsh", "fish", "psc"):
        assert "启用调试日志" in zh_script
        assert "Enable debug logging" in en_script
        assert "启用调试日志" not in en_script
    if shell == "zsh":
        assert (
            'while (( CURRENT > 2 )) && [[ "$words[2]" == --debug ]]; do' in zh_script
        )
    if shell == "fish":
        assert "not __fish_seen_subcommand_from set-editor" in zh_script


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash runtime is unavailable")
def test_bash_leading_debug_and_subcommand_completion():
    cases = (
        (("onomedit", "--"), ["--debug"]),
        (("onomedit", "--debug", "re"), ["rename", "restore"]),
        (("onomedit", "--debug", "rename", "--de"), ["--debug", "--depth"]),
        (("onomedit", "--debug", "rename", "--exclude", "h", "d"), ["d", "dir"]),
        (("onomedit", "--debug", "config", "set", "path"), ["path_type"]),
        (("onomedit", "--debug", "config", "set", "language", "e"), ["en-US"]),
        (("onomedit", "config", "--debug", "set", "path"), ["path_type"]),
        (("onomedit", "--debug", "history", "clear", "--"), ["--debug", "--yes"]),
        (("onomedit", "--debug", "restore", "--d"), ["--debug"]),
        (
            ("onomedit", "--debug", "completion", ""),
            ["bash", "fish", "psc", "pwsh", "zsh"],
        ),
        (("onomedit", "completion", "bash", "--"), ["--debug"]),
        (("onomedit", "config", "set-editor", "--"), []),
        (("onomedit", "gui", "--"), ["--debug"]),
        (("onomedit", "version", "--"), ["--debug"]),
    )
    script = completion.completion_for("bash")
    for tokens, expected in cases:
        words = " ".join(shlex.quote(token) for token in tokens)
        cword = len(tokens) - 1
        invocation = (
            f"COMP_WORDS=({words}); COMP_CWORD={cword}; _onomedit; "
            "printf '%s\\n' \"${COMPREPLY[@]}\""
        )
        result = subprocess.run(
            _bash_command() + ["-c", script + "\n" + invocation],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
        assert sorted(result.stdout.split()) == expected


@pytest.mark.skipif(
    shutil.which("pwsh") is None, reason="PowerShell runtime is unavailable"
)
@pytest.mark.parametrize("shell", ["pwsh", "psc"])
def test_pwsh_and_psc_leading_debug_and_subcommand_completion(shell):
    cases = [
        ("onomedit --", "--"),
        ("onomedit --debug re", "re"),
        ("onomedit --debug rename --de", "--de"),
        ("onomedit --debug rename --exclude h d", "d"),
        ("onomedit --debug config set path", "path"),
        ("onomedit --debug config set language e", "e"),
        ("onomedit config --debug set path", "path"),
        ("onomedit --debug history clear --", "--"),
        ("onomedit --debug restore --d", "--d"),
        ("onomedit --debug completion ", ""),
        ("onomedit completion bash --", "--"),
        ("onomedit config set-editor --", "--"),
        ("onomedit gui --", "--"),
        ("onomedit version --", "--"),
    ]
    powershell_cases = ",".join(
        f"@{{line='{line}'; word='{word}'}}" for line, word in cases
    )
    command = (
        """
function Register-ArgumentCompleter {
    param([switch]$Native, [string[]]$CommandName, [scriptblock]$ScriptBlock)
    $script:completer = $ScriptBlock
}
"""
        + completion.completion_for(shell)
        + f"""
$results = foreach ($case in @({powershell_cases})) {{
    $line = $case.line
    $ast = [System.Management.Automation.Language.Parser]::ParseInput($line, [ref]$null, [ref]$null)
    $commandAst = $ast.Find({{ param($node) $node -is [System.Management.Automation.Language.CommandAst] }}, $true)
    $matches = @(& $script:completer $case.word $commandAst $line.Length | ForEach-Object CompletionText)
    [PSCustomObject]@{{ line = $line; candidates = @($matches) }}
}}
$results | ConvertTo-Json -Compress
"""
    )
    result = subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-Command", command],
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    rows = json.loads(result.stdout)
    expected = [
        ["--debug"],
        ["rename", "restore"],
        ["--debug", "--depth"],
        ["d", "dir"],
        ["path_type"],
        ["en-US"],
        ["path_type"],
        ["--debug", "--yes"],
        ["--debug"],
        ["bash", "fish", "psc", "pwsh", "zsh"],
        ["--debug"],
        [],
        ["--debug"],
        ["--debug"],
    ]
    assert [sorted(row["candidates"]) for row in rows] == expected
