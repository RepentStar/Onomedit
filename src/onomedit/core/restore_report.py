"""Shared CLI/GUI presentation of restore outcomes."""

from onomedit.core.pipeline import RenameResult
from onomedit.i18n import tr


def restore_report(result: RenameResult) -> tuple[str, list[str]]:
    summary = tr(
        "恢复部分完成: 成功 {success} / 失败 {failed} / 无变化 {skipped}"
        if result.state_errors
        else "恢复完成: 成功 {success} / 失败 {failed} / 无变化 {skipped} / 总计 {total}",
        success=len(result.success),
        failed=len(result.failed),
        skipped=len(result.skipped),
        total=result.total,
    )
    details = []
    if result.state_errors:
        details.extend(
            tr("文件已移动: {old} -> {new}", old=old, new=new)
            for old, new in result.success
        )
    details.extend(
        tr("失败: {old} -> {new}: {error}", old=old, new=new, error=error)
        for old, new, error in result.failed
    )
    details.extend(
        tr("日志写入失败: {error}", error=error) for error in result.log_errors
    )
    details.extend(
        tr("撤销状态持久化失败，文件已移动: {error}", error=error)
        for error in result.state_errors
    )
    if result.state_errors:
        details.append(
            tr("再次恢复前请核对文件当前位置和撤销状态，日志可能仍保留已完成记录")
        )
    details.extend(
        tr("提示: {warning}", warning=warning) for warning in result.identity_warnings
    )
    return summary, details
