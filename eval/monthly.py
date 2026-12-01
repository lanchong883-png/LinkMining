"""一条命令跑完一整轮评估：抽样 → 第三方观测 → 出读数 → dead 回看。

这个脚本存在的理由：评估如果每次都要人记着按顺序敲四条命令，那"不需要人"就是假的。
定时任务只需要跑这一条。

## 顺序不能换

    sample → oracle → report → dead_watch

`report` 依赖 `oracle` 的输出，`oracle` 依赖 `sample` 的输入。任何一步失败就停下——
带着坏数据算出来的准确率，比没有准确率更糟：它会让人以为系统退步了，去改本来没问题的规则。

## 配置在 `eval/schedule.json`

周期、样本量、目标区间、回看间隔都在那里。**改配置，不要改脚本里的默认值**，
否则下次换人接手时会看到两套互相矛盾的数。

## 用法

    python eval/monthly.py              # 跑完整一轮
    python eval/monthly.py --dry-run    # 只打印将要做什么
    python eval/monthly.py --skip-oracle  # 已有观测结果，只重算报告
"""

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = str(ROOT / ".venv" / "Scripts" / "python.exe")
EVAL = ROOT / "eval"


def load_config(path):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    if "sample" not in config or "target" not in config:
        raise SystemExit(f"配置不完整：{path} 缺 sample 或 target")
    return config


def run(args, label):
    print(f"\n== {label}", flush=True)
    print(f"$ {' '.join(args)}", flush=True)
    result = subprocess.run(args, cwd=ROOT)
    if result.returncode != 0:
        raise SystemExit(f"\n{label} 失败（exit {result.returncode}）。"
                         "不继续——后面的读数会建立在坏数据上。")
    print(f"-- {label} 完成", flush=True)


def population(db_path):
    """库内各类总数，给 report 算加权整体准确率用。"""
    if not Path(db_path).exists():
        return ""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT site_verdict, COUNT(*) FROM resources "
        "WHERE merged_into IS NULL AND site_verdict IS NOT NULL "
        "GROUP BY site_verdict"
    ).fetchall()
    con.close()
    return ",".join(f"{verdict}={count}" for verdict, count in rows)


def latest_snapshot():
    found = sorted(EVAL.glob("dead-snapshot-*.json"))
    return found[-1] if found else None


def snapshot_age_days(path):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    created = (payload.get("created_at") or "")[:10]
    try:
        return (datetime.now(UTC).date() - date.fromisoformat(created)).days
    except ValueError:
        return 10**6


def main():
    parser = argparse.ArgumentParser(description="跑一整轮评估")
    parser.add_argument("--config", default=str(EVAL / "schedule.json"))
    parser.add_argument("--dry-run", action="store_true", help="只打印计划")
    parser.add_argument("--skip-oracle", action="store_true",
                        help="复用已有观测结果，只重算报告")
    args = parser.parse_args()

    config = load_config(args.config)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    sample_csv = EVAL / f"sample-{today}.csv"
    oracle_csv = EVAL / f"sample-{today}.oracle.csv"

    print(f"评估 {today}")
    print(f"  样本：每类 {config['sample']['per_class']} 条，种子 {config['sample']['seed']}")
    print(f"  目标：±{config['target']['half_width']:.0%}（{config['target']['confidence']:.0%} 置信）")
    print(f"  输出：{sample_csv.name} / {oracle_csv.name}")

    snap = latest_snapshot()
    due = bool(snap) and snapshot_age_days(snap) >= config["cadence"]["dead_recheck_after_days"]
    if snap:
        age = snapshot_age_days(snap)
        print(f"  dead 快照：{snap.name}（{age} 天前，"
              f"{'到期，本轮回看' if due else '未到期，跳过回看'}）")
    else:
        print("  dead 快照：无，本轮冻结第一份")

    if args.dry_run:
        print("\n（dry-run，不执行）")
        return

    if not sample_csv.exists():
        run([PYTHON, str(EVAL / "sample.py"),
             "--db", config["db"],
             "--output", str(sample_csv),
             "--per-class", str(config["sample"]["per_class"]),
             "--seed", str(config["sample"]["seed"])], "抽样")
    else:
        print(f"\n== 抽样\n样本已存在，复用 {sample_csv.name}")

    if args.skip_oracle and oracle_csv.exists():
        print(f"\n== 观测\n复用已有结果 {oracle_csv.name}")
    else:
        oracle_args = [PYTHON, str(EVAL / "oracle.py"),
                       "--input", str(sample_csv),
                       "--output", str(oracle_csv),
                       "--cache", config["oracle"]["cache"],
                       "--workers", str(config["oracle"]["workers"]),
                       "--timeout", str(config["oracle"]["timeout"])]
        if config["oracle"].get("retry_errors"):
            oracle_args.append("--retry-errors")
        run(oracle_args, "第三方观测")

    run([PYTHON, str(EVAL / "report.py"),
         "--input", str(oracle_csv),
         "--population", population(config["db"]),
         "--target", str(config["target"]["half_width"])], "读数")

    if due and snap:
        out = EVAL / f"dead-recheck-{today}.csv"
        run([PYTHON, str(EVAL / "dead_watch.py"),
             "--recheck", str(snap), "--out", str(out)], f"dead 回看（{snap.name}）")

    snapshot = EVAL / f"dead-snapshot-{today}.json"
    if not snapshot.exists():
        run([PYTHON, str(EVAL / "dead_watch.py"),
             "--from-db", config["db"], "--out", str(snapshot)], "冻结 dead 快照")

    print(f"\n== 完成 {datetime.now(UTC).strftime('%H:%M:%SZ')}")
    print(f"  读数：{oracle_csv.name}（报告见上方输出）")
    print(f"  下次回看：{snapshot.name} 满 "
          f"{config['cadence']['dead_recheck_after_days']} 天后")


if __name__ == "__main__":
    sys.exit(main())
