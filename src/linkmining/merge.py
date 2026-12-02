"""目录站归并：一个站只留一条资源。

问题是资源身份含 `target_url`：同一个目录站的不同详情页（`addons.mozilla.org` 的 26 个
插件页、`reddit.com` 的 71 个帖子页）各自成了独立资源。对外链机会来说它们算 1 个站，
于是 13915 条资源只对应 11560 个域名，多出来的 2355 条会被重复检测、重复分析。

**归并不删数据**：被归并的行留在库里，`merged_into` 指向代表行。默认查询隐藏它们，
`include_merged=true` 能看全。撤掉只需要把 `merged_into` 清空。

**入口行不跟着搬**。`submissions.entry_id` 引用的是入口 id（`<resource_id>:<capability>`），
把入口改挂到代表资源上会让已经记过的提交记录指向不存在的入口。所以归并只作用于
「资源」这一层，入口层的去重由 `plan --one-per-site` 负责。
"""


def canonical_of(rows):
    """同一 hostname 下选哪一条当代表。

    优先级：有入口的 > 没判过入口的 > 判过但没有入口的。理由很直接——代表行将来
    要承担"这个站还能不能投"的判断，手里有入口的那条信息最多。同档按 id 取最小，
    保证同一批数据每次算出来的结果一样（否则每次跑都会换代表行，白写一堆更新）。
    """

    def rank(row):
        status = row.get("entry_status") or ""
        tier = 0 if status == "found" else 1 if not status else 2
        return (tier, row.get("id") or "")

    return min(rows, key=rank)


def plan_merge(rows):
    """算出要写回的 `merged_into`，返回 [{id, merged_into}]。

    `rows` 要包含 `merged_into`（当前值），这样才能同时算出"该合并的"和
    "已经合并错/该撤销的"——只算前一半，代表行换了之后旧指针会一直留着。
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        host = row.get("hostname") or ""
        if not host:
            continue
        groups.setdefault(host, []).append(row)

    desired = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        canonical = canonical_of(group)
        canonical_id = canonical.get("id")
        for row in group:
            row_id = row.get("id")
            if not row_id or row_id == canonical_id:
                continue
            desired[row_id] = canonical_id

    changes = []
    for row in rows:
        row_id = row.get("id")
        if not row_id:
            continue
        want = desired.get(row_id)
        have = row.get("merged_into") or None
        if want != have:
            changes.append({"id": row_id, "merged_into": want})
    return changes


def unmerge(rows):
    """撤销全部归并：把有 `merged_into` 的行都清空。"""
    return [{"id": row["id"], "merged_into": None}
            for row in rows if row.get("id") and row.get("merged_into")]


def summarize(rows, changes):
    """归并后的形状：资源条数、站点数、本次改了几条。"""
    hosts = {row.get("hostname") for row in rows if row.get("hostname")}
    merged = sum(1 for row in rows if row.get("merged_into"))
    touched = sum(1 for change in changes if change["merged_into"])
    return {"resources": len(rows), "sites": len(hosts),
            "merged_before": merged, "changing": len(changes), "merging": touched,
            "unmerging": len(changes) - touched}
