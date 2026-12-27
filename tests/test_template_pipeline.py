from pathlib import Path

import pytest

from onomedit.core import config as config_mod
from onomedit.core.pipeline import PipelineError, RenamePipeline
from onomedit.core.rules import Rule


def _source(tmp_path, name="photo.jpg"):
    path = tmp_path / name
    path.write_text("content", encoding="utf-8")
    return path


def _config(tmp_path, **overrides):
    cfg = config_mod.default_config()
    cfg.open_editor = False
    cfg.expand_subdirs = False
    cfg.temp_dir = str(tmp_path)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def test_pipeline_exposes_frozen_template_plan_and_unexpanded_editable_rows(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)
    cfg = _config(tmp_path)
    pipeline = RenamePipeline(cfg)
    outcome = pipeline.plan_editor_mode(
        [str(source)], edited_lines=['archive.${date(now, "yyyy.MM.dd")}']
    )

    assert outcome.template_detected is True
    assert outcome.template_plan.editable_lines == (
        'archive.${date(now, "yyyy.MM.dd")}',
    )
    assert outcome.template_plan.requested_targets == (
        str(tmp_path / f"archive.{pipeline.batch_now:%Y.%m.%d}.jpg"),
    )
    assert outcome.template_plan.execution_pairs == (
        (str(source), str(tmp_path / f"archive.{pipeline.batch_now:%Y.%m.%d}.jpg")),
    )
    assert outcome.template_plan.source_identities[0] is not None
    assert source.exists()


def test_source_disappearing_during_snapshot_raises_pipeline_error(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)

    def missing_source(_path):
        raise OSError("source disappeared during snapshot")

    monkeypatch.setattr("onomedit.core.pipeline.SourceEntry.read", missing_source)
    pipeline = RenamePipeline(_config(tmp_path))

    with pytest.raises(PipelineError, match="source disappeared during snapshot"):
        pipeline.plan_editor_mode([str(source)], edited_lines=["renamed-${seq()}"])

    assert source.exists()


def test_escaped_dollar_is_compiled_without_triggering_template_confirmation(tmp_path):
    source = _source(tmp_path)
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        [str(source)], edited_lines=["price-$$100"]
    )

    assert outcome.template_detected is False
    assert outcome.pairs == ((str(source), str(tmp_path / "price-$100.jpg")),)


def test_clipboard_text_snapshot_does_not_disable_clipboard_path_collection(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)
    requested = {}

    def collect(raw_paths, *, use_clipboard, recursive=False):
        requested["use_clipboard"] = use_clipboard
        return [str(source)]

    monkeypatch.setattr("onomedit.core.pipeline.collection.collect_paths", collect)
    monkeypatch.setattr("onomedit.utils.clipboard.get_text", lambda: "snapshot")
    pipeline = RenamePipeline(_config(tmp_path))

    pipeline.plan_editor_mode(edited_lines=["renamed"])

    assert requested["use_clipboard"] is True
    assert pipeline.clipboard_text == "snapshot"


def test_no_editor_template_execution_requires_explicit_authorization(tmp_path):
    source = _source(tmp_path)
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode(
        [str(source)], edited_lines=["renamed-${seq()}.jpg"]
    )

    with pytest.raises(PipelineError, match="confirmation"):
        pipeline.execute_plan(outcome)

    assert source.exists()


def test_suffix_is_frozen_reserving_other_targets_and_sources(tmp_path):
    sources = [_source(tmp_path, name) for name in ("a.jpg", "b.jpg", "goal (1).jpg")]
    _source(tmp_path, "goal.jpg")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode(
        list(map(str, sources)), edited_lines=['${"goal"}', "goal (2)", "other"]
    )

    plan = outcome.template_plan
    assert plan.requested_targets[0] == str(tmp_path / "goal.jpg")
    assert plan.actual_targets[0] == str(tmp_path / "goal (3).jpg")
    assert plan.statuses == ("conflict-resolved", "ready", "ready")
    assert outcome.pairs == plan.execution_pairs


@pytest.mark.parametrize("change", ["source", "target", "requested", "parent"])
def test_stale_plan_preflights_entire_batch_before_any_move(
    tmp_path, isolated_config, change
):
    a, b = _source(tmp_path, "a.jpg"), _source(tmp_path, "b.jpg")
    occupied = _source(tmp_path, "occupied.jpg")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode(
        [str(a), str(b)], edited_lines=['${"first"}', "occupied"]
    )
    target = tmp_path / "occupied (1).jpg"
    if change == "source":
        b.unlink()
        b.mkdir()
    elif change == "target":
        target.write_text("outsider")
    elif change == "requested":
        occupied.unlink()
        occupied.mkdir()
    else:
        # A source parent replacement with the same lexical path is stale too.
        b.rename(tmp_path / "saved.jpg")
        b.mkdir()

    with pytest.raises(PipelineError, match="plan|preview"):
        pipeline.execute_plan(outcome, confirmed=True)

    assert a.exists()
    assert not (tmp_path / "first.jpg").exists()


def test_confirmed_execution_uses_frozen_random_result(tmp_path, isolated_config):
    source = _source(tmp_path)
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode([str(source)], edited_lines=["${uuid()}"])
    target = outcome.pairs[0][1]

    result = pipeline.execute_plan(outcome, confirmed=True)

    assert result.success == [(str(source), target)]
    assert not source.exists()


def test_mixed_templates_and_plain_rows_are_one_frozen_batch(tmp_path):
    sources = [_source(tmp_path, name) for name in ("a.jpg", "b.jpg", "c.jpg")]
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        list(map(str, sources)), edited_lines=["${seq(width=2)}", "plain", "c"]
    )
    assert outcome.template_plan.actual_targets == tuple(
        str(tmp_path / name) for name in ("01.jpg", "plain.jpg", "c.jpg")
    )
    assert outcome.template_plan.statuses == ("ready", "ready", "unchanged")


def test_mixed_template_plain_row_keeps_ordinary_stem_sanitization(tmp_path):
    sources = [_source(tmp_path, name) for name in ("a.jpg", "b.jpg")]
    pipeline = RenamePipeline(_config(tmp_path))

    ordinary = pipeline.plan_editor_mode([str(sources[1])], edited_lines=["bad/name"])
    mixed = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        list(map(str, sources)), edited_lines=["${seq(width=2)}", "bad/name"]
    )

    assert ordinary.pairs[0][1] == str(tmp_path / "bad_name.jpg")
    assert mixed.pairs[1][1] == ordinary.pairs[0][1]


@pytest.mark.parametrize(
    "lines", [['${"same"}', "same"], ["${unknown()}", "ok"], ['${""}', "ok"]]
)
def test_invalid_batch_is_rejected_without_moves(tmp_path, lines):
    sources = [_source(tmp_path, name) for name in ("a.jpg", "b.jpg")]
    with pytest.raises(PipelineError):
        RenamePipeline(_config(tmp_path)).plan_editor_mode(
            list(map(str, sources)), edited_lines=lines
        )
    assert all(path.exists() for path in sources)


@pytest.mark.parametrize(
    "path_type,text,expected",
    [
        ("stem", '${replace(stem,"photo","v.2")}', "v.2.jpg"),
        ("name", "${upper(stem)}${ext}", "PHOTO.jpg"),
        ("ext", '.${lower("PNG")}', "photo.png"),
        ("stem", '${"a:b. "}', "a_b.jpg"),
    ],
)
def test_expand_before_path_mapping_and_sanitize(tmp_path, path_type, text, expected):
    source = _source(tmp_path)
    outcome = RenamePipeline(_config(tmp_path, path_type=path_type)).plan_editor_mode(
        [str(source)], edited_lines=[text]
    )
    assert outcome.pairs == ((str(source), str(tmp_path / expected)),)


def test_full_sanitize_is_segment_wise_and_keeps_separators(tmp_path):
    source = _source(tmp_path)
    cfg = _config(tmp_path, path_type="full")
    text = str(tmp_path / '${"bad?dir"}' / '${"bad:name.jpg"}')
    outcome = RenamePipeline(cfg, absolute=True).plan_editor_mode(
        [str(source)], edited_lines=[text]
    )
    assert outcome.pairs == ((str(source), str(tmp_path / "bad_dir" / "bad_name.jpg")),)


@pytest.mark.parametrize("target", ["relative/${stem}", "../${stem}", "ROOT"])
def test_full_template_target_still_requires_absolute_path(tmp_path, target):
    source = _source(tmp_path)
    if target == "ROOT":
        target = str(tmp_path.anchor) + '${""}'
    with pytest.raises(PipelineError):
        RenamePipeline(
            _config(tmp_path, path_type="full"), absolute=True
        ).plan_editor_mode([str(source)], edited_lines=[target])


def test_auto_rules_generate_templates_independent_of_envvar_switch(tmp_path):
    source = _source(tmp_path)
    cfg = _config(
        tmp_path,
        enable_envvars=False,
        auto_rules=[
            Rule(
                scope="stem",
                kind="replace",
                find="photo",
                replace='${replace(stem,"photo","v.2")}',
            )
        ],
    )
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)])
    assert outcome.template_detected
    assert outcome.pairs[0][1] == str(tmp_path / "v.2.jpg")


def test_metadata_now_clipboard_and_entry_identity_are_snapshotted_before_editor(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)
    original_size = source.stat().st_size
    clipboard = ["before"]
    monkeypatch.setattr("onomedit.utils.clipboard.get_text", lambda: clipboard[0])
    cfg = _config(tmp_path, open_editor=True, editor="fake")
    pipeline = RenamePipeline(cfg)

    def edit(command, path, signature, **kwargs):
        clipboard[0] = "after"
        source.write_text("much longer content")
        path.write_text(
            '${clipboard()}-${size}-${date(now,"yyyy.MM.dd")}\n', encoding="utf-8"
        )

    monkeypatch.setattr("onomedit.core.editor.launch_and_wait", edit)
    outcome = pipeline.plan_editor_mode([str(source)])
    assert outcome.pairs[0][1] == str(
        tmp_path / f"before-{original_size}-{pipeline.batch_now:%Y.%m.%d}.jpg"
    )


def test_dangling_symlink_destination_is_occupied(tmp_path):
    source = _source(tmp_path)
    link = tmp_path / "goal.jpg"
    try:
        link.symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("symlinks unavailable")
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        [str(source)], edited_lines=['${"goal"}']
    )
    assert outcome.pairs[0][1] == str(tmp_path / "goal (1).jpg")


def test_selection_cannot_leave_source_dependency_occupied(tmp_path, isolated_config):
    a, b = _source(tmp_path, "a.jpg"), _source(tmp_path, "b.jpg")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode([str(a), str(b)], edited_lines=['${"b"}', "c"])
    with pytest.raises(PipelineError, match="selection"):
        pipeline.execute_plan(outcome, confirmed=True, selected_indexes=[0])
    assert a.exists() and b.exists()


def test_selected_independent_rows_keep_original_sequence_allocations(
    tmp_path, isolated_config
):
    a, b = _source(tmp_path, "a.jpg"), _source(tmp_path, "b.jpg")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode(
        [str(a), str(b)], edited_lines=["${seq()}", "${seq()}"]
    )
    result = pipeline.execute_plan(outcome, confirmed=True, selected_indexes=[1])
    assert result.success == [(str(b), str(tmp_path / "2.jpg"))]
    assert a.exists()


def test_template_cycle_executes_exact_frozen_targets(tmp_path, isolated_config):
    a, b = _source(tmp_path, "a.jpg"), _source(tmp_path, "b.jpg")
    a.write_text("a")
    b.write_text("b")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode([str(a), str(b)], edited_lines=['${"b"}', "a"])
    result = pipeline.execute_plan(outcome, confirmed=True)
    assert result.failed == []
    assert a.read_text() == "b"
    assert b.read_text() == "a"


def test_target_race_during_execution_never_selects_another_suffix(
    tmp_path, isolated_config, monkeypatch
):
    from onomedit.core import pathitem

    source = _source(tmp_path)
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode([str(source)], edited_lines=['${"goal"}'])
    original = pathitem.rename_no_replace

    def race(old, new):
        if new == str(tmp_path / "goal.jpg"):
            (tmp_path / "goal.jpg").write_text("outsider")
        original(old, new)

    monkeypatch.setattr(pathitem, "rename_no_replace", race)
    result = pipeline.execute_plan(outcome, confirmed=True)
    assert len(result.failed) == 1
    assert source.exists()
    assert not (tmp_path / "goal (1).jpg").exists()


def test_replaced_source_during_editor_aborts_planning(tmp_path, monkeypatch):
    source = _source(tmp_path)
    cfg = _config(tmp_path, open_editor=True, editor="fake")

    def edit(command, path, signature, **kwargs):
        source.unlink()
        source.mkdir()
        path.write_text("${stem}-renamed\n", encoding="utf-8")

    monkeypatch.setattr("onomedit.core.editor.launch_and_wait", edit)
    with pytest.raises(PipelineError):
        RenamePipeline(cfg).plan_editor_mode([str(source)])
    assert source.is_dir()


def test_raw_template_output_does_not_run_legacy_substitution_again(tmp_path):
    source = _source(tmp_path)
    outcome = RenamePipeline(_config(tmp_path), clipboard_text="<n>").plan_editor_mode(
        [str(source)], edited_lines=["${clipboard()}"]
    )
    assert outcome.pairs[0][1] == str(tmp_path / "_n_.jpg")


def test_relative_source_frozen_execution_pairs_equal_actual_moves(
    tmp_path, monkeypatch, isolated_config
):
    source = _source(tmp_path)
    monkeypatch.chdir(tmp_path)
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode([source.name], edited_lines=['${"goal"}'])
    result = pipeline.execute_plan(outcome, confirmed=True)
    assert tuple(result.success) == outcome.template_plan.execution_pairs


def test_expression_created_by_rule_in_another_scope_is_detected(tmp_path):
    source = _source(tmp_path)
    cfg = _config(
        tmp_path,
        auto_rules=[
            Rule(scope="ext", kind="replace", find=".jpg", replace='.${lower("PNG")}')
        ],
    )
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)])
    assert outcome.template_detected
    assert outcome.template_plan.editable_lines[0].endswith('photo.${lower("PNG")}')
    assert outcome.pairs[0][1] == str(tmp_path / "photo.png")


@pytest.mark.parametrize(
    "edited",
    [
        "${seq(width=3)}",
        "${unknown()}",
        "${foo",
        "价格$$100",
        "$${uuid()}",
    ],
)
def test_apply_rules_false_keeps_templates_and_double_dollar_verbatim(tmp_path, edited):
    source = _source(tmp_path)
    cfg = _config(tmp_path, apply_rules=False, enable_envvars=False)
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[edited])

    assert outcome.template_detected is False
    assert outcome.template_plan is None
    assert outcome.pairs == ((str(source), str(tmp_path / f"{edited}.jpg")),)


def test_apply_rules_false_skips_auto_rules_even_when_enable_auto_rules_true(tmp_path):
    source = _source(tmp_path)
    cfg = _config(
        tmp_path,
        apply_rules=False,
        enable_auto_rules=True,
        auto_rules=[
            Rule(scope="stem", kind="replace", find="photo", replace="changed-${seq()}")
        ],
    )
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)])

    assert outcome.template_detected is False
    assert outcome.template_plan is None
    assert outcome.pairs == ((str(source), str(source)),)
    assert cfg.enable_auto_rules is True


def test_apply_rules_false_full_allows_relative_and_absolute_still_validates(tmp_path):
    source = _source(tmp_path)

    # Ordinary full mode allows relative paths with literal template syntax
    rel_cfg = _config(tmp_path, apply_rules=False, path_type="full")
    rel_outcome = RenamePipeline(rel_cfg).plan_editor_mode(
        [str(source)], edited_lines=["sub/${seq()}-$$100.jpg"]
    )
    assert rel_outcome.template_detected is False
    assert rel_outcome.template_plan is None
    assert rel_outcome.pairs == (
        (str(source), str(Path("sub") / "${seq()}-$$100.jpg")),
    )

    # --absolute still enforces validate_target while keeping ${...} and $$ literal
    abs_cfg = _config(tmp_path, apply_rules=False, path_type="full")
    abs_target = str(tmp_path / "${unknown()}-$$100.jpg")
    abs_outcome = RenamePipeline(abs_cfg, absolute=True).plan_editor_mode(
        [str(source)], edited_lines=[abs_target]
    )
    assert abs_outcome.template_detected is False
    assert abs_outcome.template_plan is None
    assert abs_outcome.pairs == ((str(source), abs_target),)

    with pytest.raises(PipelineError):
        RenamePipeline(abs_cfg, absolute=True).plan_editor_mode(
            [str(source)], edited_lines=["relative/${seq()}.jpg"]
        )


def test_apply_rules_false_keeps_sanitize_and_empty_ext_removal(tmp_path):
    source = _source(tmp_path)

    stem_cfg = _config(tmp_path, apply_rules=False, path_type="stem")
    stem_cfg.safety.sanitize = True
    stem_outcome = RenamePipeline(stem_cfg).plan_editor_mode(
        [str(source)], edited_lines=["bad:name-${seq()}-$$"]
    )
    assert stem_outcome.template_detected is False
    assert stem_outcome.pairs == (
        (str(source), str(tmp_path / "bad_name-${seq()}-$$.jpg")),
    )

    ext_cfg = _config(tmp_path, apply_rules=False, path_type="ext")
    ext_outcome = RenamePipeline(ext_cfg).plan_editor_mode(
        [str(source)], edited_lines=[""]
    )
    assert ext_outcome.template_detected is False
    assert ext_outcome.pairs == ((str(source), str(tmp_path / "photo")),)


def test_apply_rules_true_enable_auto_rules_false_skips_auto_rules_but_evaluates_templates(
    tmp_path,
):
    source = _source(tmp_path)
    cfg = _config(
        tmp_path,
        apply_rules=True,
        enable_auto_rules=False,
        auto_rules=[
            Rule(scope="stem", kind="replace", find="photo", replace="from-rule")
        ],
    )
    outcome = RenamePipeline(cfg).plan_editor_mode(
        [str(source)], edited_lines=["${upper(stem)}"]
    )

    assert outcome.template_detected is True
    assert outcome.template_plan is not None
    assert outcome.pairs == ((str(source), str(tmp_path / "PHOTO.jpg")),)


def test_full_template_directory_dependency_is_rejected(tmp_path):
    a, b = _source(tmp_path, "a.jpg"), _source(tmp_path, "b.jpg")
    pipeline = RenamePipeline(_config(tmp_path, path_type="full"), absolute=True)
    with pytest.raises(PipelineError):
        pipeline.plan_editor_mode(
            [str(a), str(b)],
            edited_lines=[str(tmp_path / '${"new"}'), str(tmp_path / "new" / "b.jpg")],
        )


def test_parent_path_is_literal_in_stem_mode(tmp_path):
    parent = tmp_path / "archive-${unknown()}-$$"
    parent.mkdir()
    source = _source(parent)
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        [str(source)], edited_lines=["${upper(stem)}"]
    )
    assert outcome.pairs[0][1] == str(parent / "PHOTO.jpg")


def test_template_error_columns_refer_to_editable_line(tmp_path):
    source = _source(tmp_path)
    with pytest.raises(PipelineError) as caught:
        RenamePipeline(_config(tmp_path)).plan_editor_mode(
            [str(source)], edited_lines=["${unknown()}"]
        )
    assert caught.value.__cause__.column_start == 1


@pytest.mark.parametrize("scope", ["stem", "name", "ext"])
def test_template_result_cannot_introduce_path_segments(tmp_path, scope):
    source = _source(tmp_path)
    with pytest.raises(PipelineError):
        RenamePipeline(
            _config(tmp_path, path_type=scope), clipboard_text="sub/path"
        ).plan_editor_mode([str(source)], edited_lines=["${clipboard()}"])


def test_stem_escape_with_dot_in_literal_expression_preserves_line(tmp_path):
    source = _source(tmp_path)
    text = '$${replace(stem,"x.y","z")}suffix'
    cfg = _config(tmp_path)
    cfg.safety.sanitize = False
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[text])
    assert not outcome.template_detected
    assert outcome.pairs[0][1] == str(tmp_path / (text[1:] + ".jpg"))


def test_parent_literal_expression_does_not_trigger_template_batch(tmp_path):
    parent = tmp_path / "archive-${unknown()}"
    parent.mkdir()
    source = _source(parent)
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        [str(source)], edited_lines=["plain"]
    )
    assert outcome.template_detected is False


@pytest.mark.parametrize(
    "scope,source_name,text,expected",
    [
        ("stem", "photo", "new.version", "new.version"),
        ("stem", "photo", '${"new"}.version', "new.version"),
        ("stem", "photo.jpg", '${"new"}.version', "new.version.jpg"),
        ("ext", "photo.jpg", "png", "photopng"),
        ("ext", "photo.jpg", '${"png"}', "photopng"),
    ],
)
def test_raw_editable_field_preserves_path_type_semantics(
    tmp_path, scope, source_name, text, expected
):
    source = _source(tmp_path, source_name)
    outcome = RenamePipeline(_config(tmp_path, path_type=scope)).plan_editor_mode(
        [str(source)], edited_lines=[text]
    )
    assert outcome.pairs[0][1] == str(tmp_path / expected)


def test_relative_source_context_parent_is_original_directory_name(
    tmp_path, monkeypatch
):
    source = _source(tmp_path)
    monkeypatch.chdir(tmp_path)
    outcome = RenamePipeline(_config(tmp_path)).plan_editor_mode(
        [source.name], edited_lines=["${parent}"]
    )
    assert outcome.pairs[0][1] == str(tmp_path / (tmp_path.name + ".jpg"))


def test_legacy_config_switch_does_not_disable_new_template_compilation(tmp_path):
    source = _source(tmp_path)
    cfg = config_mod.from_dict({"enable_envvars": False, "editor": "fake"})
    cfg.open_editor = False
    cfg.expand_subdirs = False
    outcome = RenamePipeline(cfg).plan_editor_mode(
        [str(source)], edited_lines=["${upper(stem)}"]
    )
    assert cfg.enable_envvars is False
    assert outcome.template_detected


def test_actual_parent_replacement_invalidates_entire_plan(tmp_path, isolated_config):
    parent = tmp_path / "original"
    parent.mkdir()
    a, b = _source(parent, "a.jpg"), _source(parent, "b.jpg")
    pipeline = RenamePipeline(_config(tmp_path))
    outcome = pipeline.plan_editor_mode(
        [str(a), str(b)], edited_lines=['${"first"}', "second"]
    )
    parent.rename(tmp_path / "saved")
    parent.mkdir()
    _source(parent, "a.jpg")
    _source(parent, "b.jpg")
    with pytest.raises(PipelineError):
        pipeline.execute_plan(outcome, confirmed=True)
    assert a.exists() and b.exists()
    assert not (parent / "first.jpg").exists()


def test_preserved_extension_template_syntax_stays_literal_with_other_scope_rules(
    tmp_path,
):
    source = _source(tmp_path, "photo.${uuid()}")
    cfg = _config(
        tmp_path,
        auto_rules=[
            Rule(
                scope="ext",
                kind="replace",
                find="missing",
                replace="${random_digits()}",
            )
        ],
    )
    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=["new"])
    assert not outcome.template_detected
    assert outcome.pairs[0][1] == str(tmp_path / "new.${uuid()}")


def test_plain_rule_outside_edit_scope_keeps_template_diagnostics_local(tmp_path):
    source = _source(tmp_path)
    cfg = _config(
        tmp_path,
        auto_rules=[Rule(scope="ext", kind="replace", find=".jpg", replace=".png")],
    )
    with pytest.raises(PipelineError) as caught:
        RenamePipeline(cfg).plan_editor_mode(
            [str(source)], edited_lines=["${unknown()}"]
        )
    assert caught.value.__cause__.column_start == 1


@pytest.mark.parametrize("legacy_switch", [True, False])
def test_legacy_envvars_config_is_load_only_and_never_expands(tmp_path, legacy_switch):
    source = _source(tmp_path)
    cfg = _config(tmp_path, enable_envvars=legacy_switch)
    outcome = RenamePipeline(cfg, clipboard_text="clipboard").plan_editor_mode(
        [str(source)], edited_lines=["<n>1;3;1;-<clip>"]
    )
    assert not outcome.template_detected
    assert outcome.pairs == ((str(source), str(tmp_path / "_n_1;3;1;-_clip_.jpg")),)


def test_cross_scope_stem_template_rule_expands_in_ext_mode(tmp_path):
    parent = tmp_path / "archive-${unknown()}-$$"
    parent.mkdir()
    source = _source(parent, "photo.jpg")
    cfg = _config(
        tmp_path,
        path_type="ext",
        auto_rules=[
            Rule(scope="stem", kind="replace", find="photo", replace="${upper(stem)}")
        ],
    )

    outcome = RenamePipeline(cfg).plan_editor_mode([str(source)], edited_lines=[".png"])

    assert outcome.template_detected is True
    assert outcome.pairs == ((str(source), str(parent / "PHOTO.png")),)


def test_cross_scope_template_cannot_introduce_path_separators(tmp_path):
    source = _source(tmp_path, "photo.jpg")
    cfg = _config(
        tmp_path,
        path_type="stem",
        auto_rules=[
            Rule(scope="ext", kind="replace", find=".jpg", replace="${clipboard()}")
        ],
    )

    with pytest.raises(PipelineError):
        RenamePipeline(cfg, clipboard_text="/sub/evil").plan_editor_mode(
            [str(source)], edited_lines=["photo"]
        )


def test_frozen_template_plan_numbers_colliding_dotted_directory(tmp_path):
    src = tmp_path / "src"
    existing = tmp_path / "v1.2"
    src.mkdir()
    existing.mkdir()
    cfg = _config(tmp_path, path_type="stem", expand_subdirs=False)

    outcome = RenamePipeline(cfg).plan_editor_mode(
        [str(src)], edited_lines=['${"v1.2"}']
    )

    assert outcome.template_plan.actual_targets == (str(tmp_path / "v1.2 (1)"),)
