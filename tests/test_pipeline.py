"""重命名主流程：编辑器拉起/不拉起、规则与环境变量、行数校验、恢复、冲突处理。"""

import errno
import os
from pathlib import Path

import pytest
from conftest import fake_editor_cmd

from onomedit.core import config as config_mod
from onomedit.core import pathitem, tempfile_mgr
from onomedit.core.logger import RenameLogger
from onomedit.core.pathitem import PathItem
from onomedit.core.pipeline import (
    DuplicateTargetError,
    PipelineError,
    RenamePipeline,
    Renamer,
    diff_text,
    find_duplicate_targets,
    levenshtein,
    restore,
)
from onomedit.core.rules import Rule
from onomedit.core.undo import SEPARATOR


def _make_files(tmp_path, names=("a.txt", "b.txt", "c.txt")):
    paths = []
    for n in names:
        p = tmp_path / n
        p.write_text(n, encoding="utf-8")
        paths.append(str(p))
    return paths


def _cfg(tmp_path, **overrides):
    cfg = config_mod.default_config()
    cfg.temp_dir = str(tmp_path / "tmp")
    # 测试用短超时：假编辑器快速退出且未修改时会触发启动器型轮询
    cfg.editor_timeout = 3.0
    (tmp_path / "tmp").mkdir(exist_ok=True)
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def test_full_flow_editor_save(tmp_path, isolated_config):
    """流程 1：拉起编辑器 → 用户保存新名 → 重命名成功 + 日志。"""
    paths = _make_files(tmp_path)
    # path_type=stem：用户编辑第 1 行的"不带扩展名"部分为 renamed
    cfg = _cfg(tmp_path, editor=fake_editor_cmd("set", "1", "renamed"))
    pipeline = RenamePipeline(cfg)
    outcome = pipeline.run_editor_mode(paths)
    assert len(outcome.result.success) == 1
    assert (tmp_path / "renamed.txt").exists()
    assert not (tmp_path / "a.txt").exists()
    # 日志写入（隔离配置目录）
    log = RenameLogger(config_mod.log_dir())
    assert log.read_last() == [(str(tmp_path / "a.txt"), str(tmp_path / "renamed.txt"))]


def test_full_flow_editor_save_with_utf8_bom(tmp_path, isolated_config, monkeypatch):
    def save_with_bom(_command, path, _signature, **_kwargs):
        with open(path, encoding="utf-8") as source:
            lines = source.read().splitlines()
        lines[0] = "旅行-001"
        with open(path, "w", encoding="utf-8-sig", newline="\n") as target:
            target.write("\n".join(lines) + "\n")

    monkeypatch.setattr("onomedit.core.editor.launch_and_wait", save_with_bom)
    source = tmp_path / "photo-a.jpg"
    source.write_text("content", encoding="utf-8")
    cfg = _cfg(tmp_path, editor="unused")

    outcome = RenamePipeline(cfg).run_editor_mode([str(source)])

    target = tmp_path / "旅行-001.jpg"
    assert outcome.result.success == [(str(source), str(target))]
    assert target.read_text(encoding="utf-8") == "content"
    assert not source.exists()


def test_full_flow_no_editor_applies_rules(tmp_path, isolated_config):
    """不拉起编辑器（open_editor=False）+ 自动规则 → 直接应用。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[Rule(scope="stem", kind="replace", find="a", replace="alpha")],
    )
    outcome = RenamePipeline(cfg).run_editor_mode(paths)
    assert len(outcome.result.success) == 1
    assert (tmp_path / "alpha.txt").exists()


def test_recursive_rename_preserves_parents_and_extensions(tmp_path, isolated_config):
    sub = tmp_path / "subdir"
    sub.mkdir()
    reports = [tmp_path / "report1.docx", sub / "report1.docx"]
    unrelated = sub / "other.docx"
    for path in reports + [unrelated]:
        path.write_text("content", encoding="utf-8")
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[
            Rule(scope="stem", kind="replace", find="report", replace="renamed")
        ],
    )
    pipeline = RenamePipeline(cfg, recursive=True)
    # 多模式、显式路径重叠时，每个文件只处理一次。
    patterns = [str(tmp_path / "report*.docx"), str(sub / "*.docx"), str(reports[1])]
    outcome = pipeline.run_editor_mode(patterns)
    assert set(outcome.result.success) == {
        (str(path), str(path.with_name("renamed1.docx"))) for path in reports
    }
    assert outcome.result.skipped == [str(unrelated)]
    assert not outcome.result.failed
    assert all(not path.exists() for path in reports)
    assert all(
        path.with_name("renamed1.docx").read_text(encoding="utf-8") == "content"
        for path in reports
    )
    assert unrelated.read_text(encoding="utf-8") == "content"


def test_stem_mode_keeps_dotted_directory_name(tmp_path, isolated_config):
    folder = tmp_path / "sample.part1.part2"
    folder.mkdir()
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=False)
    items, new_fulls, _ = RenamePipeline(cfg).prepare([str(folder)])
    assert items[0].stem == folder.name
    assert new_fulls == [str(folder)]


def test_stem_rule_preserves_dotted_directory_name(tmp_path, isolated_config):
    folder = tmp_path / "sample.part1.part2"
    folder.mkdir()
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        expand_subdirs=False,
        auto_rules=[
            Rule(scope="stem", kind="replace", find="sample", replace="folder")
        ],
    )
    outcome = RenamePipeline(cfg).run_editor_mode([str(folder)])
    assert outcome.result.success == [
        (str(folder), str(tmp_path / "folder.part1.part2"))
    ]
    assert (tmp_path / "folder.part1.part2").is_dir()


def test_editor_exit_without_change_noop(tmp_path, isolated_config):
    """仅编辑器语义：编辑器未修改（退出）→ 全部无变化。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        editor=fake_editor_cmd("sleep", "2.1"),
        editor_timeout=5.0,
    )
    outcome = RenamePipeline(cfg).run_editor_mode(paths)
    assert len(outcome.result.success) == 0
    assert len(outcome.result.skipped) == 3  # 3 个文件都无变化


def test_template_counter_continues_across_files(tmp_path, isolated_config):
    """环境变量递增跨文件延续（历史教训 3）。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[
            Rule(
                scope="name",
                kind="regex",
                find=r"^.*$",
                replace="img_${seq(width=3)}.txt",
            )
        ],
    )
    RenamePipeline(cfg, confirm_template=lambda plan, dry_run: True).run_editor_mode(
        paths
    )
    assert (tmp_path / "img_001.txt").exists()
    assert (tmp_path / "img_002.txt").exists()
    assert (tmp_path / "img_003.txt").exists()


def test_line_count_mismatch_aborts(tmp_path, isolated_config):
    """行数不一致必须中止（历史教训 8），不执行任何重命名。"""
    # 单元级：read_lines 校验
    names = tmp_path / "names.txt"
    names.write_text("a\nb\n", encoding="utf-8")
    with pytest.raises(tempfile_mgr.LineCountError):
        tempfile_mgr.read_lines(names, 3)

    # 流程级：假编辑器删行后读回 → LineCountError
    paths = _make_files(tmp_path)
    cfg = _cfg(tmp_path, editor=fake_editor_cmd("truncate", "1"))
    with pytest.raises(tempfile_mgr.LineCountError):
        RenamePipeline(cfg).run_editor_mode(paths)
    # 中止后不执行任何重命名
    assert (tmp_path / "a.txt").exists()
    assert (tmp_path / "b.txt").exists()
    assert (tmp_path / "c.txt").exists()


def test_read_lines_strips_utf8_bom(tmp_path):
    names = tmp_path / "names.txt"
    names.write_text("旅行-001\nplain\n", encoding="utf-8-sig")

    assert tempfile_mgr.read_lines(names, 2) == ["旅行-001", "plain"]


def test_read_filtered_lines_strips_utf8_bom(tmp_path):
    names = tmp_path / "filtered.txt"
    names.write_text("old.txt<-->new.txt\na.txt<-->b.txt\n", encoding="utf-8-sig")

    assert tempfile_mgr.read_filtered_lines(names, 2) == [
        "old.txt<-->new.txt",
        "a.txt<-->b.txt",
    ]


def test_dry_run_does_not_rename(tmp_path, isolated_config):
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[Rule(scope="stem", kind="replace", find="a", replace="x")],
    )
    outcome = RenamePipeline(cfg).run_editor_mode(paths, dry_run=True)
    assert outcome.dry_run
    assert (tmp_path / "a.txt").exists()  # 未执行
    assert (tmp_path / "x.txt").exists() is False
    assert len(outcome.pairs) == 3  # 所有文件都有计划对
    assert any(new == str(tmp_path / "x.txt") for _, new in outcome.pairs)


def test_prepare_requires_existing_files(tmp_path, isolated_config):
    cfg = _cfg(tmp_path, open_editor=False)
    with pytest.raises(PipelineError):
        RenamePipeline(cfg).run_editor_mode([str(tmp_path / "ghost.txt")])


def test_prepare_plan_cleans_editor_file_when_planning_fails(
    tmp_path, isolated_config, monkeypatch
):
    source = tmp_path / "a.txt"
    source.write_text("a", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False)
    pipeline = RenamePipeline(cfg)
    temp_file = tmp_path / "onomedit_gui.txt"
    temp_file.write_text("a.txt\n", encoding="utf-8")

    def prepared(_paths):
        from onomedit.core.pathitem import PathItem

        return [PathItem(source)], [str(source)], temp_file

    monkeypatch.setattr(pipeline, "prepare", prepared)

    def fail_plan(*_args):
        raise ValueError("bad plan")

    monkeypatch.setattr(pipeline, "plan", fail_plan)

    with pytest.raises(ValueError, match="bad plan"):
        pipeline.prepare_plan([str(source)])
    assert not temp_file.exists()


def test_missing_editor_raises(tmp_path, isolated_config):
    paths = _make_files(tmp_path)
    cfg = _cfg(tmp_path, editor="")
    with pytest.raises(PipelineError):
        RenamePipeline(cfg).run_editor_mode(paths)


def test_restore_last(tmp_path, isolated_config):
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[Rule(scope="stem", kind="replace", find="a", replace="renamed")],
    )
    RenamePipeline(cfg).run_editor_mode(paths)
    assert (tmp_path / "renamed.txt").exists()

    log = RenameLogger(config_mod.log_dir())
    result = restore(log)
    assert len(result.success) == 1
    assert (tmp_path / "a.txt").exists()
    assert not (tmp_path / "renamed.txt").exists()


def test_restore_preserves_replacement_file_with_same_path(tmp_path, isolated_config):
    source = tmp_path / "original.txt"
    renamed = tmp_path / "renamed.txt"
    source.write_text("tracked", encoding="utf-8")
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[
            Rule(scope="stem", kind="replace", find="original", replace="renamed")
        ],
    )
    RenamePipeline(cfg).run_editor_mode([str(source)])
    replacement = tmp_path / "replacement.tmp"
    replacement.write_text("replacement", encoding="utf-8")
    renamed.unlink()
    replacement.rename(renamed)

    result = restore(RenameLogger(config_mod.log_dir()))

    assert result.success == []
    assert result.failed
    assert renamed.read_text(encoding="utf-8") == "replacement"
    assert not source.exists()


def test_restore_partial_lines(tmp_path, isolated_config):
    # 模拟改名后的状态：a.txt 已改名为 z.txt，b.txt 已改名为 y.txt
    z = tmp_path / "z.txt"
    y = tmp_path / "y.txt"
    z.write_text("1", encoding="utf-8")
    y.write_text("2", encoding="utf-8")
    log = RenameLogger(config_mod.log_dir())
    log.begin_session()
    log.record(str(tmp_path / "a.txt"), str(z))
    log.record(str(tmp_path / "b.txt"), str(y))
    # partial 行保持日志格式（旧<-->新），恢复时反向执行
    result = restore(log, partial_lines=[f"{tmp_path / 'a.txt'}<-->{z}"])
    assert len(result.success) == 1
    assert (tmp_path / "a.txt").exists()  # 只恢复了 z.txt→a.txt
    assert not z.exists()


def test_duplicate_target_fails(tmp_path):
    """目标重名 → 抛 DuplicateTargetError 并中止，未执行任何重命名（不"只改其中一个"）。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    target = str(tmp_path / "same.txt")
    with pytest.raises(DuplicateTargetError) as excinfo:
        Renamer().run([(str(a), target), (str(b), target)])
    msg = str(excinfo.value)
    # 警告信息包含重复目标与涉及的源文件，且目标/源分行展示（可读性）
    assert f"  目标: {target}" in msg
    assert f"    <- {a}" in msg
    assert f"    <- {b}" in msg
    # 状态栏用一句话摘要
    assert (
        excinfo.value.summary
        == "检测到目标重名，已中止（未执行任何重命名）: 1 组目标、涉及 2 个文件"
    )
    # 中止：两个源文件都未动，目标文件未产生
    assert (tmp_path / "a.txt").exists()
    assert (tmp_path / "b.txt").exists()
    assert not (tmp_path / "same.txt").exists()


def test_duplicate_target_case_insensitive(tmp_path):
    """大小写不敏感卷上 same.txt 与 SAME.TXT 视为同一目标；
    大小写敏感卷则正常执行。"""
    from onomedit.core import absolute_path

    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    t1 = str(tmp_path / "same.txt")
    t2 = str(tmp_path / "SAME.TXT")
    if absolute_path.is_case_insensitive_volume(str(tmp_path)):
        with pytest.raises(DuplicateTargetError):
            Renamer().run([(str(a), t1), (str(b), t2)])
        assert not (tmp_path / "same.txt").exists()
    else:
        result = Renamer().run([(str(a), t1), (str(b), t2)])
        assert len(result.success) == 2


def test_unchanged_item_not_duplicate_target(tmp_path):
    """保持原名（old == new）不算"重命名到重名目标"，不触发重名中止。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    # a→b 且 b 保持原名：按既有链/真冲突逻辑处理，而非重名中止
    result = Renamer().run([(str(a), str(b)), (str(b), str(b))])
    assert result.failed == []
    assert (tmp_path / "b.txt").exists()


def test_find_duplicate_targets_groups():
    """find_duplicate_targets 分组：三源同一目标、两目标名不同、无变化项忽略。"""
    conflicts = find_duplicate_targets(
        [
            ("/d/a.txt", "/d/same.txt"),
            ("/d/b.txt", "/d/same.txt"),
            ("/d/c.txt", "/d/other.txt"),
        ]
    )
    assert len(conflicts) == 1
    new, olds = conflicts[0]
    assert new == "/d/same.txt"
    assert olds == ["/d/a.txt", "/d/b.txt"]
    # 无变化项不参与判定
    assert (
        find_duplicate_targets([("/d/a.txt", "/d/a.txt"), ("/d/b.txt", "/d/b.txt")])
        == []
    )


def test_duplicate_target_error_multiple_groups_format():
    """多组重名：警告按组分行展示，每组目标一行、每个源文件一行。"""
    err = DuplicateTargetError(
        [
            ("/d/same.txt", ["/d/a.txt", "/d/b.txt", "/d/c.txt"]),
            ("/d/other.txt", ["/d/d.txt", "/d/e.txt"]),
        ]
    )
    msg = str(err)
    lines = msg.splitlines()
    assert lines[0] == "检测到目标重名，已中止（未执行任何重命名）:"
    assert lines[1] == "  目标: /d/same.txt"
    assert lines[2:5] == ["    <- /d/a.txt", "    <- /d/b.txt", "    <- /d/c.txt"]
    assert lines[5] == "  目标: /d/other.txt"
    assert lines[6:8] == ["    <- /d/d.txt", "    <- /d/e.txt"]
    assert (
        err.summary
        == "检测到目标重名，已中止（未执行任何重命名）: 2 组目标、涉及 5 个文件"
    )


def test_duplicate_target_aborts_flow(tmp_path, isolated_config):
    """流程级：编辑/规则产生目标重名 → 抛 DuplicateTargetError，不执行任何重命名。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[Rule(scope="stem", kind="regex", find=r"^[abc]$", replace="same")],
    )
    with pytest.raises(DuplicateTargetError):
        RenamePipeline(cfg).run_editor_mode(paths)
    # 中止：三个源文件都未动，目标文件未产生
    assert (tmp_path / "a.txt").exists()
    assert (tmp_path / "b.txt").exists()
    assert (tmp_path / "c.txt").exists()
    assert not (tmp_path / "same.txt").exists()


def test_real_conflict_numbered(tmp_path):
    a = tmp_path / "a.txt"
    (tmp_path / "b.txt").write_text("existing", encoding="utf-8")
    a.write_text("1", encoding="utf-8")
    result = Renamer().run([(str(a), str(tmp_path / "b.txt"))])
    assert len(result.success) == 1
    assert (tmp_path / "b (1).txt").exists()  # 真冲突 → 序号化
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "existing"


def test_rename_keeps_move_success_when_last_log_write_fails(tmp_path):
    from onomedit.core.logger import RenameLogger

    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_text("content", encoding="utf-8")
    log = RenameLogger(tmp_path / "logs")
    log.begin_session()
    log.last_path.unlink()
    log.last_path.mkdir()

    result = Renamer(log=log).run([(str(source), str(target))])

    assert result.success == [(str(source), str(target))]
    assert len(result.log_errors) == 1
    assert target.read_text(encoding="utf-8") == "content"
    assert log.read_history() == [(str(source), str(target))]


def test_rename_reports_error_log_failure_without_raising(tmp_path):
    from onomedit.core.logger import RenameLogger

    source = tmp_path / "source.txt"
    log = RenameLogger(tmp_path / "logs")
    log.begin_session()
    log.error_path.mkdir()

    result = Renamer(log=log).run(
        [(str(source), str(tmp_path / "missing" / "target.txt"))]
    )

    assert len(result.failed) == 1
    assert any("error.log:" in error for error in result.log_errors)
    assert not source.exists()


def test_swap_cycle_solved(tmp_path):
    """A→B 且 B→A：两阶段解环，双方内容互换。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("AAA", encoding="utf-8")
    b.write_text("BBB", encoding="utf-8")
    result = Renamer().run([(str(a), str(b)), (str(b), str(a))])
    assert len(result.success) == 2, result
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "BBB"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "AAA"


def test_chain_solved(tmp_path):
    """A→B、B→C、C→A 环：全部到位。"""
    names = ("a", "b", "c")
    src = {n: tmp_path / f"{n}.txt" for n in names}
    for p in src.values():
        p.write_text(p.stem, encoding="utf-8")
    pairs = [
        (str(src["a"]), str(src["b"])),
        (str(src["b"]), str(src["c"])),
        (str(src["c"]), str(src["a"])),
    ]
    result = Renamer().run(pairs)
    assert len(result.success) == 3, result
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "c"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "a"
    assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "b"


def test_cycle_logs_only_user_visible_renames(tmp_path):
    """循环改名的恢复日志不应泄露内部临时文件名。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("AAA", encoding="utf-8")
    b.write_text("BBB", encoding="utf-8")
    log_dir = tmp_path / "log"
    log = RenameLogger(log_dir)
    log.begin_session()

    Renamer(log=log).run([(str(a), str(b)), (str(b), str(a))])

    assert log.read_last() == [(str(a), str(b)), (str(b), str(a))]
    assert "__onomedit_tmp_" not in log.last_path.read_text(encoding="utf-8")


def test_restore_cycle_checks_identity_across_staging(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("AAA", encoding="utf-8")
    b.write_text("BBB", encoding="utf-8")
    log = RenameLogger(tmp_path / "logs")
    log.begin_session()
    Renamer(log=log).run([(str(a), str(b)), (str(b), str(a))])

    result = restore(log)

    assert len(result.success) == 2
    assert a.read_text(encoding="utf-8") == "AAA"
    assert b.read_text(encoding="utf-8") == "BBB"


def test_restore_legacy_log_reports_missing_identity(tmp_path):
    new = tmp_path / "new.txt"
    new.write_text("legacy", encoding="utf-8")
    log = RenameLogger(tmp_path / "logs")
    log.begin_session()
    log.last_path.write_text(f"{tmp_path / 'old.txt'}<-->{new}\n", encoding="utf-8")

    result = restore(log)

    assert (tmp_path / "old.txt").read_text(encoding="utf-8") == "legacy"
    assert len(result.identity_warnings) == 1


def test_rename_creates_missing_target_parent(tmp_path):
    """全路径模式移动到新目录时自动创建目标父目录。"""
    source = tmp_path / "a.txt"
    target = tmp_path / "new" / "nested" / "b.txt"
    source.write_text("content", encoding="utf-8")

    result = Renamer().run([(str(source), str(target))])

    assert result.failed == []
    assert target.read_text(encoding="utf-8") == "content"


def test_rename_retries_when_target_appears_after_precheck(tmp_path, monkeypatch):
    from onomedit.core import pathitem

    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_text("source", encoding="utf-8")
    original = pathitem.rename_no_replace
    injected = False

    def create_target_then_move(old, new):
        nonlocal injected
        if new == str(target) and not injected:
            injected = True
            target.write_text("racer", encoding="utf-8")
        return original(old, new)

    monkeypatch.setattr(pathitem, "rename_no_replace", create_target_then_move)
    result = Renamer().run([(str(source), str(target))])

    assert result.success == [(str(source), str(tmp_path / "target (1).txt"))]
    assert target.read_text(encoding="utf-8") == "racer"
    assert (tmp_path / "target (1).txt").read_text(encoding="utf-8") == "source"


def test_sanitize_applied_in_plan(tmp_path, isolated_config):
    paths = _make_files(tmp_path)
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[Rule(scope="stem", kind="replace", find="a", replace="con")],
    )
    outcome = RenamePipeline(cfg).run_editor_mode(paths)
    assert len(outcome.result.success) == 1
    # con.txt 是保留名 → 安全命名加前缀 _con.txt
    assert (tmp_path / "_con.txt").exists()


def test_stem_sanitize_strips_trailing_dot_space_before_extension(tmp_path):
    source = tmp_path / "photo-a.jpg"
    item = PathItem(source, is_dir=False)
    edited = item.with_field("stem", " trail.  ")
    cfg = _cfg(tmp_path, path_type="stem")

    pairs = RenamePipeline(cfg).plan([item], [edited])

    assert pairs == [(str(source), str(tmp_path / "trail.jpg"))]


def test_sort_by_mtime_orders_prepared_items(tmp_path, isolated_config):
    """sort_by 配置作用于 prepare 收集顺序（写入临时文件即排序后顺序）。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    past = 1_000_000_000
    os.utime(a, (past, past))
    os.utime(b, (past + 10, past + 10))
    cfg = _cfg(tmp_path, open_editor=False, sort_by="mtime")
    items, _, _ = RenamePipeline(cfg).prepare([str(b), str(a)])
    assert [i.name for i in items] == [
        "a.txt",
        "b.txt",
    ]  # 输入顺序 b,a → 按修改时间 a,b


def test_sort_by_default_keeps_input_order(tmp_path, isolated_config):
    """默认不排序：输入顺序原样进入 prepare。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(tmp_path, open_editor=False)  # sort_by 默认 default
    items, _, _ = RenamePipeline(cfg).prepare(paths)
    assert [i.name for i in items] == ["a.txt", "b.txt", "c.txt"]


def test_sort_reverse_reverses_input_order(tmp_path, isolated_config):
    """sort_reverse 开启：原顺序反转（default + reverse）。"""
    paths = _make_files(tmp_path)
    cfg = _cfg(tmp_path, open_editor=False, sort_reverse=True)
    items, _, _ = RenamePipeline(cfg).prepare(paths)
    assert [i.name for i in items] == ["c.txt", "b.txt", "a.txt"]


def test_sort_reverse_mtime_descending(tmp_path, isolated_config):
    """sort_by=mtime + sort_reverse：修改时间新的在前。"""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("1", encoding="utf-8")
    b.write_text("2", encoding="utf-8")
    past = 1_000_000_000
    os.utime(a, (past, past))
    os.utime(b, (past + 10, past + 10))
    cfg = _cfg(tmp_path, open_editor=False, sort_by="mtime", sort_reverse=True)
    items, _, _ = RenamePipeline(cfg).prepare([str(a), str(b)])
    assert [i.name for i in items] == ["b.txt", "a.txt"]


def test_preview_rows(tmp_path):
    from onomedit.core.pipeline import preview_rows

    items = [PathItem("/d/a.txt")]
    cfg = _cfg(tmp_path)
    # 预览默认关闭；此处显式开启验证计算
    cfg.preview.diff = True
    cfg.preview.distance = True
    rows = preview_rows(items, [("/d/a.txt", "/d/b.txt")], cfg)
    assert rows[0].old == "/d/a.txt"
    assert rows[0].new == "/d/b.txt"
    assert rows[0].diff == "/d/[-a-][+b+].txt"
    assert rows[0].distance == 1  # a→b 单字符替换


def test_preview_rows_disabled_by_default(tmp_path):
    from onomedit.core.pipeline import preview_rows

    items = [PathItem("/d/a.txt")]
    cfg = _cfg(tmp_path)  # 默认：差异/距离关闭
    rows = preview_rows(items, [("/d/a.txt", "/d/b.txt")], cfg)
    assert rows[0].diff == ""
    assert rows[0].distance == 0


def test_diff_text_marks_changes():
    assert "[-b-]" in diff_text("abc", "axc")
    assert "[+x+]" in diff_text("abc", "axc")


def test_levenshtein():
    assert levenshtein("", "abc") == 3
    assert levenshtein("abc", "abc") == 0
    assert levenshtein("kitten", "sitting") == 3


def test_prepare_dedupes_same_path_twice(tmp_path, isolated_config):
    """同一路径显式传入两次：只保留一项，避免同一文件在临时文件出现多行。"""
    paths = _make_files(tmp_path, names=("a.txt",))
    cfg = _cfg(tmp_path, open_editor=False)
    items, _, _ = RenamePipeline(cfg).prepare([paths[0], paths[0]])
    assert [i.full for i in items] == [paths[0]]


def test_prepare_dedupes_glob_overlap(tmp_path, isolated_config):
    """多模式重叠：glob 匹配到 a.txt，显式再给 a.txt → 只算一次。"""
    paths = _make_files(tmp_path)  # a.txt b.txt c.txt
    cfg = _cfg(tmp_path, open_editor=False)
    items, _, _ = RenamePipeline(cfg).prepare([str(tmp_path / "*.txt"), paths[0]])
    assert sorted(i.name for i in items) == ["a.txt", "b.txt", "c.txt"]


def test_prepare_dedupes_nested_subdir_expand(tmp_path, isolated_config):
    """目录 A 与其子目录 A\\sub 同时给出且展开：sub 内文件只出现一次。"""
    folder = tmp_path / "A"
    folder.mkdir()
    (folder / "a.txt").write_text("1", encoding="utf-8")
    (folder / "sub").mkdir()
    (folder / "sub" / "b.txt").write_text("2", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=True, subdirs_depth=3)
    items, _, _ = RenamePipeline(cfg).prepare([str(folder), str(folder / "sub")])
    fulls = [i.full for i in items]
    assert len(fulls) == len(set(fulls))  # 无重复
    assert fulls.count(str(folder / "sub" / "b.txt")) == 1


@pytest.mark.parametrize(
    "depth, expected",
    [
        (0, ["album"]),
        (1, ["album/trip", "album/cover.jpg"]),
        (2, ["album/trip/raw", "album/trip/day1.jpg", "album/cover.jpg"]),
        (
            3,
            [
                "album/trip/day1.jpg",
                "album/trip/raw/image.tif",
                "album/cover.jpg",
            ],
        ),
    ],
)
def test_prepare_filters_directories_with_selected_descendants(
    tmp_path, isolated_config, depth, expected
):
    album = tmp_path / "album"
    (album / "trip" / "raw").mkdir(parents=True)
    for relative in ("cover.jpg", "trip/day1.jpg", "trip/raw/image.tif"):
        (album / relative).write_text(relative, encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=True, subdirs_depth=depth)

    items, _new_fulls, _temp_path = RenamePipeline(cfg).prepare([str(album)])

    assert {Path(item.full).relative_to(tmp_path).as_posix() for item in items} == set(
        expected
    )


def test_directory_filter_runs_after_excludes_and_execution_keeps_child_paths(
    tmp_path, isolated_config
):
    root = tmp_path / "album"
    child = root / "trip"
    child.mkdir(parents=True)
    cover = root / "cover.txt"
    photo = child / "photo.txt"
    cover.write_text("cover", encoding="utf-8")
    photo.write_text("photo", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=True, subdirs_depth=2)
    cfg.auto_rules = [
        Rule(scope="stem", kind="replace", find="photo", replace="renamed-photo")
    ]

    items, new_fulls, _temp_path = RenamePipeline(cfg).prepare(
        [str(root), str(root), str(child)]
    )
    outcome = RenamePipeline(cfg).run_editor_mode([str(root), str(child)])

    assert [item.full for item in items] == [str(cover), str(photo)]
    pairs = list(zip((item.full for item in items), new_fulls))
    assert pairs == [(str(cover), str(cover)), (str(photo), str(photo))]
    assert outcome.pairs == [
        (str(cover), str(cover)),
        (str(photo), str(child / "renamed-photo.txt")),
    ]
    assert outcome.result.success == [(str(photo), str(child / "renamed-photo.txt"))]
    assert outcome.result.skipped == [str(cover)]
    assert child.is_dir() and not photo.exists()
    assert (child / "renamed-photo.txt").read_text(encoding="utf-8") == "photo"


def test_excluded_descendant_does_not_suppress_its_directory(tmp_path, isolated_config):
    root = tmp_path / "root"
    child = root / "child"
    child.mkdir(parents=True)
    (child / "excluded.txt").write_text("content", encoding="utf-8")
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        expand_subdirs=True,
        subdirs_depth=2,
    )
    cfg.exclude.files = True

    items, _new_fulls, _temp_path = RenamePipeline(cfg).prepare([str(root)])

    assert [item.full for item in items] == [str(child)]


def test_gui_candidate_list_uses_directory_overlap_filter(tmp_path):
    from onomedit.gui.app import MainWindow

    album = tmp_path / "album"
    (album / "trip" / "raw").mkdir(parents=True)
    for relative in ("cover.jpg", "trip/day1.jpg", "trip/raw/image.tif"):
        (album / relative).write_text(relative, encoding="utf-8")

    class Value:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class Listbox:
        def __init__(self):
            self.items = []

        def delete(self, *_args):
            self.items.clear()

        def insert(self, _index, value):
            self.items.append(value)

    window = MainWindow.__new__(MainWindow)
    window.depth_var = Value("2")
    window.subdirs_var = Value(True)
    window._listed_depth = None
    window.listbox = Listbox()
    window.paths = [str(album)]
    window.cfg = _cfg(tmp_path)

    assert window._refresh() == 2
    assert set(window.listbox.items) == {
        str(album / "cover.jpg"),
        str(album / "trip" / "day1.jpg"),
        str(album / "trip" / "raw"),
    }


def _rename_one(log, old, new, content="content"):
    old.write_text(content, encoding="utf-8")
    result = Renamer(log=log).run([(str(old), str(new))])
    assert result.success == [(str(old), str(new))]


def test_restore_walks_sessions_backwards_without_touching_forward_logs(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    first, middle, last = (tmp_path / name for name in ("a", "b", "c"))
    log.begin_session()
    _rename_one(log, first, middle, "first")
    log.begin_session()
    _rename_one(log, middle, last, "second")
    before = tuple(
        path.read_bytes()
        for path in (log.last_path, log.history_path, log.identity_path)
    )

    assert restore(log).success == [(str(last), str(middle))]
    assert middle.read_text(encoding="utf-8") == "second"
    assert restore(log).success == [(str(middle), str(first))]
    assert first.read_text(encoding="utf-8") == "second"
    assert restore(log).total == 0
    assert log.undo.load().cursor == "Done"
    assert (
        tuple(
            path.read_bytes()
            for path in (log.last_path, log.history_path, log.identity_path)
        )
        == before
    )


def test_empty_rename_session_does_not_hide_previous_session(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    old, new = tmp_path / "old", tmp_path / "new"
    log.begin_session()
    _rename_one(log, old, new)
    log.begin_session()

    result = restore(log)

    assert result.success == [(str(new), str(old))]
    assert old.exists() and not new.exists()


def test_partial_restore_keeps_unselected_entries_and_empty_selection_is_noop(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    first_old, first_new = tmp_path / "a", tmp_path / "a-new"
    second_old, second_new = tmp_path / "b", tmp_path / "b-new"
    log.begin_session()
    _rename_one(log, first_old, first_new)
    _rename_one(log, second_old, second_new)

    empty = restore(log, partial_lines=[])
    assert empty.total == 0
    assert not log.undo_path.exists()
    selected = f"{second_old}{SEPARATOR}{second_new}"
    result = restore(log, partial_lines=[selected])

    assert result.success == [(str(second_new), str(second_old))]
    state = log.undo.load()
    assert [entry.pair for entry in state.sessions[0].entries] == [
        (str(first_old), str(first_new))
    ]
    assert first_new.exists() and not first_old.exists()
    assert restore(log).success == [(str(first_new), str(first_old))]


def test_restore_consumes_successes_and_retries_only_failed_entries(
    tmp_path, monkeypatch
):
    log = RenameLogger(tmp_path / "logs")
    first_old, first_new = tmp_path / "a", tmp_path / "a-new"
    second_old, second_new = tmp_path / "b", tmp_path / "b-new"
    log.begin_session()
    _rename_one(log, first_old, first_new)
    _rename_one(log, second_old, second_new)
    move_available = Renamer._move_available
    failed = False

    def fail_first_source_once(old, target):
        nonlocal failed
        if old == str(first_new) and not failed:
            failed = True
            raise OSError("simulated move failure")
        return move_available(old, target)

    monkeypatch.setattr(
        Renamer, "_move_available", staticmethod(fail_first_source_once)
    )

    result = restore(log)

    assert result.success == [(str(second_new), str(second_old))]
    assert [(old, new) for old, new, _ in result.failed] == [
        (str(first_new), str(first_old))
    ]
    state = log.undo.load()
    assert [entry.pair for entry in state.sessions[0].entries] == [
        (str(first_old), str(first_new))
    ]
    monkeypatch.undo()
    assert restore(log).success == [(str(first_new), str(first_old))]
    assert log.undo.load().cursor == "Done"


def test_restore_all_stops_at_failed_session_then_resumes_remaining(
    tmp_path, monkeypatch
):
    log = RenameLogger(tmp_path / "logs")
    paths = {name: tmp_path / name for name in ("a", "b", "c", "d", "e", "f")}
    log.begin_session()
    _rename_one(log, paths["a"], paths["b"])
    log.begin_session()
    _rename_one(log, paths["c"], paths["d"])
    _rename_one(log, paths["e"], paths["f"])
    move_available = Renamer._move_available
    failed = False

    def fail_latest_first_entry_once(old, target):
        nonlocal failed
        if old == str(paths["d"]) and not failed:
            failed = True
            raise OSError("simulated move failure")
        return move_available(old, target)

    monkeypatch.setattr(
        Renamer, "_move_available", staticmethod(fail_latest_first_entry_once)
    )

    result = restore(log, all_history=True)

    assert result.success == [(str(paths["f"]), str(paths["e"]))]
    assert len(result.failed) == 1
    assert paths["b"].exists() and not paths["a"].exists()
    state = log.undo.load()
    assert [len(session.entries) for session in state.sessions] == [1, 1]
    monkeypatch.undo()
    assert len(restore(log, all_history=True).success) == 2
    assert paths["a"].exists() and paths["c"].exists()
    assert log.undo.load().cursor == "Done"


def test_restore_cycle_and_duplicate_noop_consume_stable_entry_ids(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("A", encoding="utf-8")
    b.write_text("B", encoding="utf-8")
    log.begin_session()
    assert len(Renamer(log=log).run([(str(a), str(b)), (str(b), str(a))]).success) == 2

    result = restore(log)

    assert len(result.success) == 2
    assert a.read_text(encoding="utf-8") == "A"
    assert b.read_text(encoding="utf-8") == "B"
    log.begin_session()
    log.record(str(a), str(a))
    log.record(str(a), str(a))
    result = restore(log)
    assert result.skipped == [str(a), str(a)]
    assert log.undo.load().cursor == "Done"


def test_restore_treats_legacy_dot_path_as_the_same_entry(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    unchanged = tmp_path / "unchanged.txt"
    target.write_text("A", encoding="utf-8")
    unchanged.write_text("B", encoding="utf-8")
    log.begin_session()
    log.last_path.write_text(
        f"{os.path.join(tmp_path, '.', source.name)}{SEPARATOR}{target}\n"
        f"{unchanged}{SEPARATOR}{os.path.join(tmp_path, '.', unchanged.name)}\n",
        encoding="utf-8",
    )

    result = restore(log)

    assert not result.failed
    assert len(result.success) == 1
    assert result.skipped == [os.path.join(tmp_path, ".", unchanged.name)]
    assert source.read_text(encoding="utf-8") == "A"
    assert unchanged.read_text(encoding="utf-8") == "B"
    assert not log.restore_snapshot().entries


def test_case_only_restore_can_retry_after_placement_failure(tmp_path, monkeypatch):
    log = RenameLogger(tmp_path / "logs")
    original, current = tmp_path / "name.txt", tmp_path / "Name.txt"
    current.write_text("data", encoding="utf-8")
    if not original.exists():
        pytest.skip("A case-insensitive filesystem is required to exercise staging")
    log.begin_session()
    log.record(str(original), str(current))
    rename = pathitem.rename_no_replace

    def fail_placement(old, new):
        if new == str(original):
            raise PermissionError(errno.EACCES, "injected placement failure")
        rename(old, new)

    with monkeypatch.context() as overrides:
        overrides.setattr(pathitem, "rename_no_replace", fail_placement)
        result = restore(log)

    assert len(result.failed) == 1
    assert not result.success
    assert current.name in os.listdir(tmp_path)
    assert not list(tmp_path.glob(".__onomedit_tmp_*"))
    assert log.restore_snapshot().pairs == [(str(original), str(current))]
    assert restore(log).success == [(str(current), str(original))]
    assert original.name in os.listdir(tmp_path)
    assert original.read_text(encoding="utf-8") == "data"


def test_ordinary_rules_reject_unserializable_target_before_moving(
    tmp_path, isolated_config
):
    first, second = _make_files(tmp_path, ["first.txt", "second.txt"])
    cfg = _cfg(
        tmp_path,
        open_editor=False,
        auto_rules=[
            Rule(find="first", replace="first-renamed"),
            Rule(find="second", replace="bad\u2028name"),
        ],
    )
    log = RenameLogger(config_mod.log_dir())
    log.begin_session()
    log.record("old", "older")

    with pytest.raises(PipelineError, match="第 2 行.*行分隔符"):
        RenamePipeline(cfg).run_editor_mode([first, second])

    assert sorted(path.name for path in tmp_path.glob("*.txt")) == [
        "first.txt",
        "second.txt",
    ]
    assert log.read_last() == [("old", "older")]
    assert not list(Path(cfg.temp_dir).iterdir())


def test_ordinary_rename_rejects_non_utf8_source_before_opening_editor(
    tmp_path, isolated_config, monkeypatch, capsys
):
    from onomedit.cli import main

    source = tmp_path / "bad\udcff.txt"
    try:
        source.write_text("original", encoding="utf-8")
    except OSError as exc:
        if exc.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("The filesystem rejects this filename")
        raise
    cfg = _cfg(tmp_path, editor="fake")
    config_mod.save_config(cfg)
    monkeypatch.setattr(
        "onomedit.core.editor.launch_and_wait",
        lambda *_args, **_kwargs: pytest.fail("must reject the source before editing"),
    )

    assert main(["rename", str(source)]) == 1

    assert "UTF-8" in capsys.readouterr().err
    assert source.read_text(encoding="utf-8") == "original"
    assert not config_mod.log_dir().exists()
    assert not list(Path(cfg.temp_dir).iterdir())


def test_restore_legacy_unicode_line_separator_in_filename(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    old = tmp_path / "original.txt"
    new = tmp_path / "legacy\u2028name.txt"
    new.write_text("data", encoding="utf-8")
    log.begin_session()
    log.record(str(old), str(new))

    snapshot = log.restore_snapshot()
    assert snapshot.pairs == [(str(old), str(new))]
    assert snapshot.entries[0].identity is not None
    edit_file = tmp_path / "restore.txt"
    edit_file.write_bytes(f"{old}{SEPARATOR}{new}\r\n".encode())
    lines = tempfile_mgr.read_filtered_lines(edit_file, 1)
    assert restore(log, partial_lines=lines, snapshot=snapshot).success == [
        (str(new), str(old))
    ]
    assert old.read_text(encoding="utf-8") == "data"
    assert not log.restore_snapshot().entries


def test_restore_rejects_changed_snapshot_before_moving(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    old, new = tmp_path / "old", tmp_path / "new"
    log.begin_session()
    _rename_one(log, old, new)
    snapshot = log.restore_snapshot()
    log.record("another-old", "another-new")

    with pytest.raises(ValueError, match="恢复日志已变化"):
        restore(log, snapshot=snapshot)

    assert new.exists() and not old.exists()
    assert len(log.restore_snapshot().entries) == 2


@pytest.mark.parametrize("has_unmatched_history", [False, True])
def test_legacy_last_imports_only_last_without_matching_history(
    tmp_path, has_unmatched_history
):
    log = RenameLogger(tmp_path / "logs")
    log.log_dir.mkdir()
    old, new = tmp_path / "old", tmp_path / "new"
    new.write_text("content", encoding="utf-8")
    last_bytes = f"{old}{SEPARATOR}{new}\n".encode()
    log.last_path.write_bytes(last_bytes)
    if has_unmatched_history:
        log.history_path.write_bytes(last_bytes + b"other-old<-->other-new\n")

    result = restore(log)
    assert result.success == [(str(new), str(old))]
    assert result.identity_warnings
    assert log.last_path.read_bytes() == last_bytes
    assert restore(log).total == 0
    assert restore(log, all_history=True).total == 0


@pytest.mark.parametrize("all_history", [False, True])
def test_legacy_last_preserves_matching_history_prefix_and_identities(
    tmp_path, all_history
):
    log = RenameLogger(tmp_path / "logs")
    old, new, held = (tmp_path / name for name in ("old", "new", "held"))
    log.begin_session()
    _rename_one(log, old, new, "older")
    new.rename(held)
    log.last_path.write_bytes(b"")
    _rename_one(log, old, new, "latest")
    pair = (str(old), str(new))
    older_identity, latest_identity = log.read_identities([pair, pair])
    assert older_identity is not None and latest_identity is not None
    assert older_identity != latest_identity
    paths = (log.last_path, log.history_path, log.identity_path)
    before = [path.read_bytes() for path in paths]

    snapshot = log.restore_snapshot()
    assert snapshot.pairs == [pair]
    assert snapshot.entries[0].identity == latest_identity
    assert restore(log, snapshot=snapshot).success == [(str(new), str(old))]
    assert old.read_text(encoding="utf-8") == "latest"
    remaining = log.restore_snapshot(all_history=all_history)
    assert remaining.pairs == [pair]
    assert remaining.entries[0].identity == older_identity
    old.unlink()
    held.rename(new)

    assert restore(log, snapshot=remaining).success == [(str(new), str(old))]
    assert old.read_text(encoding="utf-8") == "older"
    assert restore(log, all_history=True).total == 0
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("last_exists", [False, True])
@pytest.mark.parametrize("rename_outcome", ["noop", "success", "failure"])
def test_first_rename_archives_history_without_last(
    tmp_path, isolated_config, monkeypatch, last_exists, rename_outcome
):
    log = RenameLogger(config_mod.log_dir())
    log.log_dir.mkdir(parents=True)
    old, renamed = tmp_path / "old.txt", tmp_path / "renamed.txt"
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    renamed.write_text("older", encoding="utf-8")
    source.write_text("latest", encoding="utf-8")
    history_bytes = f"{old}{SEPARATOR}{renamed}\n".encode()
    log.history_path.write_bytes(history_bytes)
    if last_exists:
        log.last_path.write_bytes(b"")
    rules = []
    if rename_outcome != "noop":
        rules.append(
            Rule(scope="stem", kind="replace", find="source", replace="target")
        )
    cfg = _cfg(tmp_path, open_editor=False, auto_rules=rules)

    assert log.restore_snapshot().pairs == []
    assert log.restore_snapshot(all_history=True).pairs == [(str(old), str(renamed))]
    with monkeypatch.context() as patch:
        if rename_outcome == "failure":

            def fail_move(_old, _target):
                raise OSError("simulated move failure")

            patch.setattr(Renamer, "_move_available", staticmethod(fail_move))
        result = RenamePipeline(cfg).run_editor_mode([str(source)]).result
    assert log.history_path.read_bytes().startswith(history_bytes)
    if rename_outcome == "success":
        assert result.success == [(str(source), str(target))]
        assert restore(log).success == [(str(target), str(source))]
        assert renamed.exists()
    elif rename_outcome == "failure":
        assert result.failed == [(str(source), str(target), "simulated move failure")]
    else:
        assert result.skipped == [str(source)]

    assert restore(log).success == [(str(renamed), str(old))]
    assert restore(log, all_history=True).total == 0
    assert old.read_text(encoding="utf-8") == "older"
    assert source.read_text(encoding="utf-8") == "latest"


def test_legacy_history_retries_only_failed_entries(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    log.log_dir.mkdir()
    first_old, first_new, second_old, second_new = (
        tmp_path / name
        for name in ("first-old", "first-new", "second-old", "second-new")
    )
    first_new.write_text("first", encoding="utf-8")
    history_bytes = (
        f"{first_old}{SEPARATOR}{first_new}\n{second_old}{SEPARATOR}{second_new}\n"
    ).encode()
    log.history_path.write_bytes(history_bytes)

    result = restore(log, all_history=True)
    assert result.success == [(str(first_new), str(first_old))]
    assert [(old, new) for old, new, _ in result.failed] == [
        (str(second_new), str(second_old))
    ]
    remaining = log.restore_snapshot(all_history=True)
    assert remaining.pairs == [(str(second_old), str(second_new))]
    second_new.write_text("second", encoding="utf-8")

    result = restore(log, all_history=True)
    assert result.success == [(str(second_new), str(second_old))]
    assert log.history_path.read_bytes() == history_bytes
    assert restore(log, all_history=True).total == 0


def test_restore_uses_actual_numbered_target_when_consuming_entry(tmp_path):
    log = RenameLogger(tmp_path / "logs")
    old, occupied = tmp_path / "old", tmp_path / "target"
    old.write_text("tracked", encoding="utf-8")
    occupied.write_text("occupied", encoding="utf-8")
    log.begin_session()
    result = Renamer(log=log).run([(str(old), str(occupied))])
    actual = Path(result.success[0][1])

    restored = restore(log)

    assert restored.success == [(str(actual), str(old))]
    assert old.read_text(encoding="utf-8") == "tracked"
    assert occupied.read_text(encoding="utf-8") == "occupied"
    assert log.undo.load().cursor == "Done"


@pytest.mark.parametrize("path_type", ["name", "stem", "ext"])
@pytest.mark.parametrize(
    "edited",
    [
        "../escaped.txt",
        "sub/escaped.txt",
        r"sub\escaped.txt",
        "/etc/passwd",
        r"C:\evil\x.txt",
    ],
)
def test_non_full_sanitize_prevents_path_traversal(tmp_path, path_type, edited):
    source = tmp_path / "photo.jpg"
    source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, path_type=path_type)
    cfg.safety.sanitize = True

    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[edited])
    target = Path(outcome.pairs[0][1])

    assert target.parent == tmp_path
    assert target.name != ""


def test_stem_mode_directory_sanitize_prevents_path_traversal(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=False, path_type="stem")
    cfg.safety.sanitize = True

    outcome = RenamePipeline(cfg).plan_editor_mode(
        [str(folder)], edited_lines=["../escaped"]
    )
    target = Path(outcome.pairs[0][1])

    assert target.parent == tmp_path
    assert target.name == ".._escaped"


@pytest.mark.parametrize(
    "path_type,filename,is_dir",
    [
        ("name", "a.txt", False),
        ("stem", "Makefile", False),
        ("stem", "folder", True),
    ],
)
def test_empty_edited_name_falls_back_to_underscore_when_sanitizing(
    tmp_path, path_type, filename, is_dir
):
    source = tmp_path / filename
    if is_dir:
        source.mkdir()
    else:
        source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=False, path_type=path_type)
    cfg.safety.sanitize = True

    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[""])

    assert outcome.pairs == ((str(source), str(tmp_path / "_")),)


def test_rules_do_not_resplit_edited_makefile_bak_or_archive_tar(tmp_path):
    makefile = tmp_path / "Makefile"
    makefile.write_text("m", encoding="utf-8")
    cfg_stem = _cfg(
        tmp_path,
        open_editor=False,
        path_type="stem",
        auto_rules=[
            Rule(scope="stem", kind="replace", find="bak", replace="old"),
            Rule(scope="ext", kind="replace", find=".old", replace=".wrong"),
        ],
    )
    out_stem = RenamePipeline(cfg_stem).plan_editor_mode(
        [str(makefile)], edited_lines=["Makefile.bak"]
    )
    assert out_stem.pairs == ((str(makefile), str(tmp_path / "Makefile.old")),)

    archive = tmp_path / "archive.tar.gz"
    archive.write_text("a", encoding="utf-8")
    cfg_ext = _cfg(
        tmp_path,
        open_editor=False,
        path_type="ext",
        auto_rules=[Rule(scope="stem", kind="convert", convert="upper")],
    )
    out_ext = RenamePipeline(cfg_ext).plan_editor_mode(
        [str(archive)], edited_lines=[""]
    )
    assert out_ext.pairs == ((str(archive), str(tmp_path / "ARCHIVE.TAR")),)


def test_renamer_filters_unchanged_items_so_b_is_never_displaced(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("from-a", encoding="utf-8")
    b.write_text("keep-b", encoding="utf-8")

    result = Renamer().run([(str(a), str(b)), (str(b), str(b))])

    assert result.failed == []
    assert result.skipped == [str(b)]
    assert result.success == [(str(a), str(tmp_path / "b (1).txt"))]
    assert b.read_text(encoding="utf-8") == "keep-b"
    assert (tmp_path / "b (1).txt").read_text(encoding="utf-8") == "from-a"


def test_renamer_reserves_planned_targets_during_conflict_numbering(tmp_path):
    (tmp_path / "b.txt").write_text("existing", encoding="utf-8")
    a = tmp_path / "a.txt"
    c = tmp_path / "c.txt"
    a.write_text("from-a", encoding="utf-8")
    c.write_text("from-c", encoding="utf-8")

    result = Renamer().run(
        [(str(a), str(tmp_path / "b.txt")), (str(c), str(tmp_path / "b (1).txt"))]
    )

    assert result.failed == []
    assert result.success == [
        (str(a), str(tmp_path / "b (2).txt")),
        (str(c), str(tmp_path / "b (1).txt")),
    ]
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "existing"
    assert (tmp_path / "b (1).txt").read_text(encoding="utf-8") == "from-c"
    assert (tmp_path / "b (2).txt").read_text(encoding="utf-8") == "from-a"


def test_renamer_numbers_colliding_dotted_directory_without_splitting_dot(tmp_path):
    src = tmp_path / "src"
    existing = tmp_path / "v1.2"
    src.mkdir()
    existing.mkdir()
    (src / "payload.txt").write_text("src", encoding="utf-8")

    result = Renamer().run([(str(src), str(existing))])

    assert result.failed == []
    assert result.success == [(str(src), str(tmp_path / "v1.2 (1)"))]
    assert (tmp_path / "v1.2 (1)" / "payload.txt").read_text(encoding="utf-8") == "src"


def test_renamer_phase1_failure_rolls_back_staged_occupant(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("AAA", encoding="utf-8")
    b.write_text("BBB", encoding="utf-8")
    original = pathitem.rename_no_replace_ensure_parent

    def fail_a_to_b(old, new):
        if old == str(a):
            raise PermissionError("a locked")
        return original(old, new)

    monkeypatch.setattr(pathitem, "rename_no_replace_ensure_parent", fail_a_to_b)

    result = Renamer().run([(str(a), str(b)), (str(b), str(a))])

    assert len(result.failed) == 1
    assert result.failed[0][0] == str(a)
    # b was rolled back to b.txt, then b->a was blocked or kept safe; no stray temp files!
    assert not list(tmp_path.glob(".__onomedit_tmp_*"))
    assert a.read_text(encoding="utf-8") == "AAA"


def test_renamer_phase2_failure_rolls_back_or_reports_temp_recovery_path(
    tmp_path, monkeypatch
):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("AAA", encoding="utf-8")
    b.write_text("BBB", encoding="utf-8")
    original_ensure = pathitem.rename_no_replace_ensure_parent

    def fail_phase2(old, new):
        if "__onomedit_tmp_" in old:
            raise PermissionError("phase2 denied")
        return original_ensure(old, new)

    monkeypatch.setattr(pathitem, "rename_no_replace_ensure_parent", fail_phase2)

    # Swap: a->b succeeds (occupying b.txt), then phase-2 tmp->a fails,
    # rollback tmp->b fails because a occupies b.txt -> recovery path reported!
    result = Renamer().run([(str(a), str(b)), (str(b), str(a))])

    assert result.success == [(str(a), str(b))]
    assert len(result.failed) == 1
    assert "__onomedit_tmp_" in result.failed[0][2]
    temps = list(tmp_path.glob(".__onomedit_tmp_*"))
    assert len(temps) == 1
    assert temps[0].read_text(encoding="utf-8") == "BBB"


def test_read_lines_allows_empty_file_for_single_ext_mode(tmp_path, isolated_config):
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("", encoding="utf-8")
    assert tempfile_mgr.read_lines(empty_file, 1, path_type="ext") == [""]
    with pytest.raises(tempfile_mgr.LineCountError):
        tempfile_mgr.read_lines(empty_file, 1, path_type="stem")
    with pytest.raises(tempfile_mgr.LineCountError):
        tempfile_mgr.read_lines(empty_file, 2, path_type="ext")

    bom_only = tmp_path / "bom.txt"
    bom_only.write_bytes(b"\xef\xbb\xbf")
    assert tempfile_mgr.read_lines(bom_only, 1, path_type="ext") == [""]

    source = tmp_path / "photo.jpg"
    source.write_text("img", encoding="utf-8")
    cfg = _cfg(tmp_path, path_type="ext", editor="fake")

    def clear_edit(_cmd, temp_path, _sig, **_kw):
        temp_path.write_text("", encoding="utf-8")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("onomedit.core.editor.launch_and_wait", clear_edit)
        outcome = RenamePipeline(cfg).run_editor_mode([str(source)])

    assert outcome.result.success == [(str(source), str(tmp_path / "photo"))]
    assert (tmp_path / "photo").read_text(encoding="utf-8") == "img"


@pytest.mark.parametrize(
    "bad_name",
    ["", ".", "..", "sub/", "/"] + (["sub\\", "\\"] if os.altsep else []),
)
def test_unsanitized_name_mode_rejects_empty_dot_and_trailing_separator(
    tmp_path, bad_name
):
    source = tmp_path / "photo.jpg"
    source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, path_type="name")
    cfg.safety.sanitize = False

    with pytest.raises(PipelineError, match="目标文件名不能为空或指向目录"):
        RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[bad_name])
    assert source.exists()


@pytest.mark.parametrize(
    "bad_stem",
    ["", ".", "..", "sub/", "/"] + (["sub\\", "\\"] if os.altsep else []),
)
@pytest.mark.parametrize("is_dir", [False, True])
def test_unsanitized_stem_mode_rejects_empty_dot_and_trailing_separator(
    tmp_path, bad_stem, is_dir
):
    source = tmp_path / ("folder" if is_dir else "Makefile")
    if is_dir:
        source.mkdir()
    else:
        source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, expand_subdirs=False, path_type="stem")
    cfg.safety.sanitize = False

    with pytest.raises(PipelineError, match="目标文件名不能为空或指向目录"):
        RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[bad_stem])
    assert source.exists()


@pytest.mark.parametrize(
    "bad_ext",
    ["/", ".txt/"] + (["\\", ".txt\\"] if os.altsep else []),
)
def test_unsanitized_ext_mode_rejects_trailing_separator_but_allows_clearing_ext(
    tmp_path, bad_ext
):
    source = tmp_path / "photo.jpg"
    source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, path_type="ext")
    cfg.safety.sanitize = False

    with pytest.raises(PipelineError, match="目标文件名不能为空或指向目录"):
        RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[bad_ext])

    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[""])
    assert outcome.pairs == ((str(source), str(tmp_path / "photo")),)


def test_unsanitized_full_mode_rejects_empty_target(tmp_path):
    source = tmp_path / "photo.jpg"
    source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, path_type="full")
    cfg.safety.sanitize = False

    with pytest.raises(PipelineError, match="目标路径不能为空"):
        RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[""])
    assert source.exists()


@pytest.mark.parametrize(
    ("template_expr", "pattern"),
    [
        ('${""}', "cannot be empty"),
        ('${"."}', "目标文件名不能为空或指向目录"),
        ('${".."}', "目标文件名不能为空或指向目录"),
    ],
)
def test_unsanitized_template_name_mode_rejects_empty_and_dot_targets(
    tmp_path, template_expr, pattern
):
    source = tmp_path / "photo.jpg"
    source.write_text("x", encoding="utf-8")
    cfg = _cfg(tmp_path, open_editor=False, path_type="name")
    cfg.safety.sanitize = False

    with pytest.raises(PipelineError, match=pattern):
        RenamePipeline(cfg).plan_editor_mode(
            [str(source)], edited_lines=[template_expr]
        )
    assert source.exists()
