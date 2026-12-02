"""Excel export for the pipeline spec optimization report."""
from __future__ import annotations

from datetime import datetime
from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEADERS = [
    "流水线",
    "集群",
    "Pod名",
    "Namespace",
    "Build ID",
    "CPU 峰值 (core)",
    "CPU request 当前 (core)",
    "CPU request 建议 (core)",
    "CPU 变化 (core)",
    "CPU 峰值/Request (%)",
    "Memory 峰值 (GiB)",
    "Memory request 当前 (GiB)",
    "Memory request 建议 (GiB)",
    "Memory 变化 (GiB)",
    "Memory 峰值/Request (%)",
    "CPU 触发",
    "Memory 触发",
    "缺数据",
    "调整状态",
]

COLUMN_WIDTHS = [
    30,
    18,
    34,
    18,
    22,
    16,
    22,
    22,
    18,
    20,
    18,
    24,
    24,
    20,
    22,
    12,
    13,
    14,
    12,
]


def _direction_label(direction: str) -> str:
    return {"high": "高", "low": "低"}.get(direction, "")


def _gib(value) -> float | None:
    if value is None:
        return None
    return round(float(value) / 1024**3, 4)


def _cluster_label(report: dict) -> str:
    selected = report.get("selected_cluster_id")
    if selected is None:
        return "全部可访问集群"
    for cluster in report.get("clusters") or []:
        if cluster.get("id") == selected:
            return str(cluster.get("name") or selected)
    return str(selected)


def _generated_text(report: dict) -> str:
    try:
        return datetime.fromtimestamp(
            int(report["generated_at"]),
            tz=timezone.get_current_timezone(),
        ).strftime("%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError, OSError):
        return "—"


def _write_summary_sheet(workbook: Workbook, report: dict) -> None:
    sheet = workbook.create_sheet("规则与汇总")
    sheet.append(["项目", "值"])
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = PatternFill("solid", fgColor="0F172A")
        cell.alignment = Alignment(vertical="center")

    rule = report.get("rule") or {}
    summary = report.get("summary") or {}
    range_payload = report.get("range") or {}
    rows = [
        ("生成时间", _generated_text(report)),
        (
            "时间范围",
            f"{range_payload.get('start_iso') or '—'} ~ "
            f"{range_payload.get('end_iso') or '—'}",
        ),
        ("集群", _cluster_label(report)),
        ("搜索", report.get("search") or "—"),
        ("CPU 最大安全阈值 %", rule.get("cpu_max_pct")),
        ("CPU 最小安全阈值 %", rule.get("cpu_min_pct")),
        ("CPU 建议值 %", rule.get("cpu_suggested_pct")),
        ("Memory 最大安全阈值 %", rule.get("memory_max_pct")),
        ("Memory 最小安全阈值 %", rule.get("memory_min_pct")),
        ("Memory 建议值 %", rule.get("memory_suggested_pct")),
        ("建议公式", "建议 request = 峰值 ÷ (建议值% / 100)"),
        ("已结束 Pod", summary.get("pods")),
        ("需调整 Pod", summary.get("adjusted_pods")),
        ("缺数据 Pod", summary.get("missing_pods")),
        ("CPU 触发调整 Pod", summary.get("cpu_adjusted_pods")),
        ("Memory 触发调整 Pod", summary.get("memory_adjusted_pods")),
        ("CPU request 当前合计 (core)", summary.get("cpu_request_total")),
        ("CPU request 建议合计 (core)", summary.get("cpu_suggested_total")),
        ("CPU 可释放 (core)", summary.get("cpu_release")),
        ("CPU 需增加 (core)", summary.get("cpu_increase")),
        (
            "Memory request 当前合计 (GiB)",
            _gib(summary.get("memory_request_total")),
        ),
        (
            "Memory request 建议合计 (GiB)",
            _gib(summary.get("memory_suggested_total")),
        ),
        ("Memory 可释放 (GiB)", _gib(summary.get("memory_release"))),
        ("Memory 需增加 (GiB)", _gib(summary.get("memory_increase"))),
        ("警告", "\n".join(report.get("warnings") or []) or "无"),
    ]
    for item, value in rows:
        sheet.append([item, value])
    sheet.column_dimensions["A"].width = 30
    sheet.column_dimensions["B"].width = 80
    for row in sheet.iter_rows(min_row=2, max_row=sheet.max_row):
        row[1].alignment = Alignment(vertical="top", wrap_text=True)


def build_pipeline_spec_workbook(report: dict) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "优化清单"
    sheet.append(HEADERS)

    header_fill = PatternFill("solid", fgColor="0F172A")
    for cell in sheet[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    for pod in report.get("pod_rows") or []:
        sheet.append(
            [
                pod.get("pipeline"),
                pod.get("cluster_name"),
                pod.get("pod_name"),
                pod.get("namespace"),
                pod.get("build_id"),
                pod.get("cpu_peak"),
                pod.get("cpu_request"),
                pod.get("cpu_suggested_request"),
                pod.get("cpu_delta"),
                pod.get("cpu_peak_pct"),
                _gib(pod.get("memory_peak")),
                _gib(pod.get("memory_request")),
                _gib(pod.get("memory_suggested_request")),
                _gib(pod.get("memory_delta")),
                pod.get("memory_peak_pct"),
                _direction_label(pod.get("cpu_direction") or ""),
                _direction_label(pod.get("memory_direction") or ""),
                ", ".join(pod.get("missing") or []),
                "需调整" if pod.get("adjusted") else "无需调整",
            ]
        )

    for index, width in enumerate(COLUMN_WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:S{max(1, sheet.max_row)}"
    for row_index in range(2, sheet.max_row + 1):
        for column in (6, 7, 8, 9):
            sheet.cell(row_index, column).number_format = "0.000"
        sheet.cell(row_index, 10).number_format = "0.00"
        for column in (11, 12, 13, 14):
            sheet.cell(row_index, column).number_format = "0.000"
        sheet.cell(row_index, 15).number_format = "0.00"

    _write_summary_sheet(workbook, report)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
