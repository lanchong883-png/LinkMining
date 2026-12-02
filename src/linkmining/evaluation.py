"""判定质量评估（R2-02）：把"准确率"从印象变成可重复的数字。

五类存活结论跑完 13915 条之后，没有任何东西能回答"这批判定准不准"。抽样看一眼
说"大概八成对"不算结论——换个样本、换个人看，数字就变。

这个模块给两件事：

  1. `stratified_sample()`：按结论分层抽样，抽样由 `sha256(seed:id)` 排序决定。
     不用 `random`：同一个库、同一个 seed，谁抽都是同一批；换台机器、换个遍历
     顺序也还是同一批。评估集要能复算，第一步是样本本身稳定。
  2. `metrics()`：从"预测 vs 人工标注"算每类 precision / recall / F1、混淆矩阵
     和总体准确率。

标注这件事没法自动化——要判"这个站是不是真的死了"，只能人去看。这个模块不假装
能替代它，只负责让标注结果可以反复算。

**注意循环论证**：`dead` 的标注如果靠"再抓一次还是失败"，那算出来的只是复现性，
不是准确率。真值要隔一段时间回看，或者人工确认域名已注销。文档里写清楚。
"""

import hashlib

VERDICTS = ("alive", "parked", "blocked", "transient", "dead")
UNLABELED = "unlabeled"


def rank_key(resource_id, seed="lm"):
    """抽样排序键。同一个 (seed, id) 永远得到同一个位置。"""
    return hashlib.sha256(f"{seed}:{resource_id}".encode()).hexdigest()


def stratified_sample(rows, per_verdict=10, seed="lm"):
    """按结论分层抽样，每类取前 `per_verdict` 条。

    分层是必须的：库里 82.9% 是 `alive`，均匀抽样抽到的几乎全是 `alive`，
    `parked`（17 条）、`transient` 这些少数类根本进不了样本，而它们恰恰最容易判错。
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        verdict = row.get("site_verdict") or UNLABELED
        groups.setdefault(verdict, []).append(row)
    picked = []
    for verdict in (*VERDICTS, UNLABELED):
        bucket = sorted(groups.get(verdict, []), key=lambda row: rank_key(row["id"], seed))
        picked.extend(bucket[:per_verdict])
    return picked


def _divide(numerator, denominator):
    return round(numerator / denominator, 3) if denominator else None


def metrics(pairs):
    """从 (预测, 标注) 算分类指标。

    `pairs` 里标注为空的行会被跳过并计入 `unlabeled`——评估集填了一半就开始算，
    最容易把数字算得比实际好看。

    每项只取前两个元素，后面可以带宿主名和 id（`read_site_labels` 返回四元组，
    `misjudged` 要用后两项）。只认二元组会让 CLI 那条路直接崩——2026-11-30 实测：
    `evaluate-sites` 一跑就 `too many values to unpack`，说明这个命令此前从没被
    端到端跑过，之前的 20 条是手工算的。
    """
    usable = [(item[0], item[1]) for item in pairs if item[1] in VERDICTS]
    skipped = [item[1] for item in pairs if item[1] not in VERDICTS]
    matrix: dict[str, dict[str, int]] = {}
    for predicted, label in usable:
        matrix.setdefault(label, {}).setdefault(predicted, 0)
        matrix[label][predicted] += 1
    per_class: dict[str, dict] = {}
    for verdict in VERDICTS:
        tp = sum(1 for predicted, label in usable if predicted == verdict and label == verdict)
        predicted_count = sum(1 for predicted, _label in usable if predicted == verdict)
        labeled_count = sum(1 for _predicted, label in usable if label == verdict)
        per_class[verdict] = {
            "support": labeled_count,                 # 人工标注里属于这类的条数
            "predicted": predicted_count,             # 系统判成这类的条数
            "precision": _divide(tp, predicted_count),
            "recall": _divide(tp, labeled_count),
            "f1": _divide(2 * tp, predicted_count + labeled_count),
        }
    correct = sum(1 for predicted, label in usable if predicted == label)
    return {
        "total": len(usable),
        "correct": correct,
        "accuracy": _divide(correct, len(usable)),
        "unlabeled": len(skipped),
        "per_class": per_class,
        "confusion": matrix,   # 行是人工标注，列是系统判定
    }


def misjudged(pairs):
    """只列出判错的，带上宿主名方便人工复核。pairs 里第三项可选。"""
    out = []
    for item in pairs:
        predicted, label = item[0], item[1]
        if label not in VERDICTS or predicted == label:
            continue
        out.append({
            "predicted": predicted,
            "label": label,
            "hostname": item[2] if len(item) > 2 else "",
            "id": item[3] if len(item) > 3 else "",
        })
    return out
