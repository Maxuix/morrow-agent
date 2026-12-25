"""Render, reprice, and compare RealTask evidence without executing an Agent."""

from __future__ import annotations

import argparse
import csv
import json
import os
import tempfile
from pathlib import Path

from ._identity import digest
from .campaign import campaign_directory, private_path
from .comparison import ComparisonPlan, compare, freeze_comparison
from .legacy import read_legacy_report
from .pricing import PriceSnapshot
from .report_data import Evidence, report
from .trial_store import open_campaign, publish, read


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _display(value) -> str:
    if value is None:
        return "缺失"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _rate(value: float | None) -> str:
    return f"{value:.2%}" if value is not None else "缺失"


def _trial_csv(data: dict) -> list[dict]:
    rows = []
    for row in data["trials"]:
        costs = next(
            (
                item
                for item in row["costs"]
                if (item["scope"], item["source"]) == ("product_model", "rate_card_estimate")
            ),
            None,
        )
        timing = row["timing"]
        rows.append(
            {
                **{
                    key: row[key]
                    for key in (
                        "variant_id",
                        "case_id",
                        "repetition",
                        "trial_id",
                        "status",
                        "termination",
                        "autonomy",
                        "autonomous_success",
                        "original_verdict",
                        "effective_verifier_verdict",
                        "scope_ok",
                        "within_limits",
                        "usage",
                        "product_cost",
                        "result_sha256",
                        "final_artifact_sha256",
                        "grader_evidence_sha256",
                    )
                },
                "failure_causes": _json(row["failure_causes"]),
                **{
                    f"{name}_seconds": (timing.get(name) or {}).get("seconds")
                    for name in ("task_wall", "trial_wall", "setup", "external_grader")
                },
                "task_wall_completeness": (timing.get("task_wall") or {}).get("completeness"),
                "observed_requests": (row["requests"] or {}).get("observed_requests"),
                "complete_usage_requests": (row["requests"] or {}).get("complete_usage_requests"),
                "known_total_tokens_lower_bound": (row["requests"] or {}).get(
                    "known_total_tokens_lower_bound"
                ),
                "priced_requests": costs["priced_requests"] if costs else None,
                "expected_requests": costs["expected_requests"] if costs else None,
                "product_cost_lower_bound_by_currency": _json(
                    {item["currency"]: item["amount"] for item in costs["known_amounts"]}
                    if costs
                    else {}
                ),
            }
        )
    return rows


def _report_md(data: dict, rows: list[dict]) -> str:
    lines = [
        f"# RealTask-v1 {data['campaign_id']}",
        "",
        f"类型 `{data['report_kind']}` · 范围 `{data['suite']}/{data['split']}` · 封存 {data['sealed_trials']}/{data['planned_trials']}。",
        f"冻结清单 `{data['frozen_manifest_sha256']}`。报告 `{data['report_sha256']}`。",
        f"估值 `{data['valuation']['id']}` · `{data['valuation']['kind']}` · {data['valuation']['currency']}。",
        "",
        "## 指标",
        "",
    ]
    for name, variant in data["variants"].items():
        planned = variant["planned_trials"]
        time = variant["timing"]
        ended = time["task_wall_all_ended_seconds"]
        successful = time["task_wall_successful_seconds"]
        money = variant["product_model_cost"]
        known = money["known_lower_bound_by_currency"]
        request = variant["requests"]
        repeat = variant["case_repetition"]
        interval = repeat["success_rate_interval_95"]
        interval_text = " / ".join(map(_rate, interval)) if interval is not None else "缺失"
        assisted = variant["other_autonomy_lanes"]
        lines.extend(
            [
                f"### {name}",
                "",
                f"- 自主成功 {variant['successful_trials']}/{planned}，冻结范围完成率 {_rate(variant['autonomous_success_rate'])}，覆盖 {variant['decided_trials']}/{planned}。",
                f"- 案例簇 95% 区间 {interval_text}。重复全成功 {repeat['all_repetitions_successful']}/{repeat['planned_cases']}，结果不一致 {repeat['inconsistent_repetitions']}。",
                f"- 人工辅助 {assisted['human_assisted']['observed_trials']}，外部控制器辅助 {assisted['external_controller_assisted']['observed_trials']}，自主性未知 {assisted['unknown']['observed_trials']}。",
                f"- 已结束根任务 p50/p95 {_display(ended['p50'])} / {_display(ended['p95'])} 秒，覆盖 {ended['observed']}/{planned}，超时 {time['timeouts']}，取消 {time['cancelled']}。",
                f"- 成功根任务 p50/p95 {_display(successful['p50'])} / {_display(successful['p95'])} 秒，覆盖 {successful['observed']}/{successful['expected']}。",
                f"- 产品模型估价 USD {_display(money['total_usd'])}，覆盖 {money['complete_trials']}/{planned}，分币种下界 `{_json(known)}`。",
                f"- 每次尝试 USD {_display(money['usd_per_attempt'])}，每成功的有效成本 USD {_display(money['effective_usd_per_success'])}，成功试次自身平均 USD {_display(money['successful_trial_usd_average'])}。",
                f"- 已观测请求 {request['observed_requests']}，用量完整请求 {request['complete_usage_requests']}，已知 token 下界 {_display(request['known_total_tokens_lower_bound'])}。",
                "",
                "| 截止秒 | 自主成功 / 冻结试次 | 完成比例下界 |",
                "| ---: | ---: | ---: |",
                *[
                    f"| {point['seconds']} | {point['verified_successes']}/{planned} | {_rate(point['rate'])} |"
                    for point in time["completion_curve_lower_bound"]
                ],
                "",
            ]
        )
    lines.extend(
        [
            "## 试次",
            "",
            "| Variant | 案例 | 重复编号 | 状态 | 验收 | 自主成功 | 根任务秒 | 估价覆盖 |",
            "| --- | --- | ---: | --- | --- | --- | ---: | --- |",
            *[
                "| "
                + " | ".join(
                    _display(row[key])
                    for key in (
                        "variant_id",
                        "case_id",
                        "repetition",
                        "status",
                        "effective_verifier_verdict",
                        "autonomous_success",
                        "task_wall_seconds",
                        "product_cost",
                    )
                )
                + " |"
                for row in rows
            ],
            "",
            "失败、未开始及未判定试次保留在冻结分母。详细身份、独立成本范围和证据摘要见同目录 JSON。",
            *(["脚本诊断采用合成用量。"] if data["mode"] == "scripted" else []),
        ]
    )
    return "\n".join(lines) + "\n"


def _comparison_md(data: dict) -> str:
    lines = [
        f"# RealTask-v1 {data['comparison_type']} 比较",
        "",
        f"门禁状态 `{data['status']}` · 比较计划 `{data['comparison_plan_sha256']}`。",
        "",
    ]
    if "baseline_acceptance" in data:
        lines.extend(
            [
                f"基线接纳 `{data['baseline_acceptance']}` · 登记 `{data['baseline_registration_sha256']}`。",
                *[f"- 接纳限制：{value}" for value in data["baseline_limitations"]],
                "",
            ]
        )
    if data["differences"]:
        lines.extend(
            [
                "| 不可比字段 | 参考 | 候选 |",
                "| --- | --- | --- |",
                *[
                    f"| {name} | `{_json(pair[0])}` | `{_json(pair[1])}` |"
                    for name, pair in data["differences"].items()
                ],
            ]
        )
    else:
        lines.extend(
            [
                f"质量 `{data['gates']['quality']}` · 时间 `{data['gates']['time']}` · 费用 `{data['gates']['cost']}` · 证据 `{data['gates']['evidence']}`。",
                f"严重约束失败 {len(data['gates']['severe_constraint_failures'])}。冻结 {data['planned_pairs']} 对，{data['planned_case_clusters']} 个案例簇。",
                "",
                "| 指标 | 点估计 | 95% 区间 | 配对试次 | 案例簇 |",
                "| --- | ---: | --- | ---: | ---: |",
                *[
                    f"| {name} | {_display(value['estimate'])} | {_display(value['interval_95'])} | {value['paired_trials']} | {value['case_clusters']} |"
                    for name, value in data["metrics"].items()
                ],
                "",
                "耗时比较只取双方成功的同题配对。费用主门槛按全部尝试的产品模型费用除以成功数。",
            ]
        )
    return "\n".join(lines) + "\n"


PAIR_FIELDS = (
    "trial_id",
    "autonomous_success",
    "autonomy",
    "task_wall_seconds",
    "product_model_usd",
    "scope_ok",
)


def _comparison_csv(data: dict) -> list[dict]:
    return [
        {"case_id": pair["case_id"], "repetition": pair["repetition"]}
        | {
            f"{lane}_{name}": (pair[lane] or {}).get(name)
            for lane in ("reference", "candidate")
            for name in PAIR_FIELDS
        }
        for pair in data["pairs"]
    ]


def write_bundle(destination: Path, data: dict, *, comparison: bool = False) -> None:
    rows = _comparison_csv(data) if comparison else _trial_csv(data)
    headings = (
        list(rows[0])
        if rows
        else [
            "case_id",
            "repetition",
            *(f"{lane}_{name}" for lane in ("reference", "candidate") for name in PAIR_FIELDS),
        ]
    )
    markdown = _comparison_md(data) if comparison else _report_md(data, rows)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("report destination already exists")
    with tempfile.TemporaryDirectory(prefix=".report-", dir=destination.parent) as temporary:
        stage = Path(temporary) / "bundle"
        stage.mkdir()
        (stage / "report.json").write_text(
            json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (stage / "report.md").write_text(markdown, encoding="utf-8")
        with (stage / ("pairs.csv" if comparison else "trials.csv")).open(
            "w", encoding="utf-8", newline=""
        ) as stream:
            writer = csv.DictWriter(stream, fieldnames=headings, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        stage.rename(destination)


def _output(path: Path, *campaigns: Path) -> Path:
    destination = private_path(path)
    if any(destination.is_relative_to(source) for source in campaigns):
        raise ValueError("reports must be outside all input campaigns")
    return destination


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render")
    render.add_argument("campaign", type=Path)
    render.add_argument("output", type=Path)
    render.add_argument(
        "--price", type=Path, help="derive a separate valuation from sealed ledgers"
    )
    for name in ("freeze-compare", "compare"):
        command = commands.add_parser(name)
        command.add_argument("reference", type=Path)
        command.add_argument("candidate", type=Path)
        command.add_argument("output", type=Path)
    freeze = commands.choices["freeze-compare"]
    freeze.add_argument("--reference-variant", required=True)
    freeze.add_argument("--candidate-variant", required=True)
    freeze.add_argument("--allow-subject-change", action="store_true")
    commands.choices["compare"].add_argument("--plan", type=Path, required=True)
    legacy = commands.add_parser("legacy")
    legacy.add_argument("directory", type=Path)
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "render":
            source = campaign_directory(args.campaign)
            destination = _output(args.output, source)
            price = read(args.price, PriceSnapshot) if args.price else None
            data = report(Evidence.load(source), price)
            write_bundle(destination, data)
            print(
                _json({"report_sha256": data["report_sha256"], "report_kind": data["report_kind"]})
            )
        elif args.command == "legacy":
            print(_json(read_legacy_report(args.directory)))
        else:
            reference = campaign_directory(args.reference)
            candidate = campaign_directory(args.candidate)
            destination = _output(args.output, reference, candidate)
            if args.command == "freeze-compare":
                if any((candidate / "trials").iterdir()):
                    raise ValueError("comparison must be frozen before candidate admission")
                plan = freeze_comparison(
                    open_campaign(reference),
                    args.reference_variant,
                    open_campaign(candidate),
                    args.candidate_variant,
                    allow_subject_change=args.allow_subject_change,
                )
                publish(destination, plan)
                print(_json({"comparison_plan_sha256": plan.sha256}))
            else:
                plan = read(args.plan, ComparisonPlan)
                data = compare(plan, Evidence.load(reference), Evidence.load(candidate))
                data["comparison_sha256"] = digest(data)
                write_bundle(destination, data, comparison=True)
                print(
                    _json(
                        {"comparison_sha256": data["comparison_sha256"], "status": data["status"]}
                    )
                )
                return 0 if data["status"] == "pass" else 1
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(2, "report inputs, evidence, or destination failed validation\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
