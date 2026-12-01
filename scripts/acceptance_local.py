"""A9 本地验收：迁移、鉴权、R2 上传、幂等写入、恢复、导出。

原来 A9 要求"本地 + 独立远端 Cloudflare 环境各跑一遍"，远端那半要单独一套
Worker / D1 / R2。2026-12-01 改成只做本地验收：跑的是同一份 Worker 代码、同一套
迁移脚本、同一个 R2 绑定（wrangler dev 的本地模拟）。差别只剩 Cloudflare 的调度和
网络，那不是我们的代码能验收的部分。

用法（先在另一个终端 `cd worker && npx wrangler dev`）：

    python scripts/acceptance_local.py
    python scripts/acceptance_local.py --keep     # 保留测试数据，方便排查

脚本会在库里造两个临时运行和一条 `acceptance-test.example` 资源，跑完删掉。
"""

import argparse
import csv
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import uuid

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = os.environ.get("LINKMINING_URL", "http://127.0.0.1:8787")
WORKER = ROOT / "worker"
# 验收要跑在哪个 D1 状态目录上。默认是 wrangler dev 的主状态；跑"全新状态"验收时
# 指向 dev:test 用的 `../tmp/test-state`，否则 SQL 校验查的是另一个库，
# 会出现"接口说写成功、库里查不到"的假失败。
PERSIST = os.environ.get("LINKMINING_D1_PERSIST")

# 幂等/冲突用一个作业，恢复场景必须换一个：批次写入会把作业置成 done，
# 而 `check_batch_progress` 触发器只接受 pending/retry 状态的作业。
RUN_ID = str(uuid.uuid4())
JOB_ID = hashlib.sha256(b"acceptance-job").hexdigest()
BATCH_ID = hashlib.sha256(b"acceptance-batch").hexdigest()
RUN2_ID = str(uuid.uuid4())
JOB2_ID = hashlib.sha256(b"acceptance-job-2").hexdigest()

ASSET_BODY = b"linkmining acceptance fixture\n"
ASSET_HASH = hashlib.sha256(ASSET_BODY).hexdigest()
RESOURCE_ID = "acc-test-resource"
RECORD_ID = "acc-test-record"
ASSET_ID = "acc-test-asset"
SOURCE_ID = "acc-test-source"

results = []


def load_token():
    if os.environ.get("LINKMINING_TOKEN"):
        return os.environ["LINKMINING_TOKEN"]
    path = WORKER / ".dev.vars"
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("LINKMINING_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("找不到 token：设 LINKMINING_TOKEN，或在 worker/.dev.vars 里写")


def check(name, fn):
    """跑一项检查，记录结果，不中断——验收报告要一次看全。"""
    try:
        detail = fn()
    except AssertionError as error:
        results.append((name, False, str(error)))
        print(f"  FAIL  {name}：{error}")
    except Exception as error:  # noqa: BLE001 - 验收脚本要跑完全部检查
        results.append((name, False, f"{type(error).__name__}: {error}"))
        print(f"  FAIL  {name}：{type(error).__name__}: {error}")
    else:
        results.append((name, True, detail or ""))
        print(f"  ok    {name}{('：' + detail) if detail else ''}")


def d1(command):
    """在本地 D1 上跑一条（或几条）SQL，返回 stdout。"""
    npx = shutil.which("npx")
    if not npx:
        raise AssertionError("找不到 npx")
    args = [npx, "wrangler", "d1", "execute", "DB", "--local", "--command", command]
    if PERSIST:
        args.extend(["--persist-to", PERSIST])
    result = subprocess.run(
        args, cwd=WORKER, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        raise AssertionError((result.stderr or result.stdout).strip()[:200])
    return result.stdout


def batch_body(run=RUN_ID, job=JOB_ID, **overrides):
    body = {
        "job_id": job,
        "batch_id": BATCH_ID,
        "cursor": 0,
        "attempts": 0,
        "next_cursor": 1,
        "retry_at": 0,
        "state": "done",
        "writes": [
            ["source", SOURCE_ID, "acceptance", "https://acceptance.local", "{}"],
            ["discovery", run, SOURCE_ID, "acceptance", 1, "验收样本", None],
            ["blob", ASSET_HASH, len(ASSET_BODY)],
            ["asset", ASSET_ID, SOURCE_ID, ASSET_HASH, "acceptance",
             "https://acceptance.local/a.csv", "https://acceptance.local/a.csv", "csv", None],
            ["observation", run, ASSET_ID, None],
            ["record", RECORD_ID, ASSET_ID, "v1", "acceptance:1", "{}", None],
            # `resources.hostname` 外键指向 `domains`，顺序不能反——D1 的本地实例
            # 是开着外键约束的（这次验收就是被它挡下来的）。
            ["domain", "acceptance-test.example", "https://acceptance-test.example"],
            ["resource", RESOURCE_ID, "acceptance-test.example", "testing",
             "https://acceptance-test.example", None, None, None],
            ["relation", RESOURCE_ID, RECORD_ID, "{}"],
        ],
        "jobs": [],
    }
    body.update(overrides)
    return body


def column_exists(table, column):
    """查一列能不能读——列不存在时 SQLite 直接报错，`d1()` 会抛 AssertionError。"""
    d1(f"SELECT {column} FROM {table} LIMIT 1")
    return f"{table}.{column}"


def expect(actual, wanted):
    assert actual == wanted, f"期望 {wanted}，实际 {actual}"
    return f"{actual}"


def same(left, right):
    assert left == right, f"内容不一致：{len(left)} 字节 vs {len(right)} 字节"
    return f"{len(left)} 字节"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="保留测试数据不清理")
    args = parser.parse_args()
    token = load_token()
    client = httpx.Client(timeout=30, trust_env=False)
    auth = {"Authorization": f"Bearer {token}"}

    print(f"目标 {BASE}\n")

    print("[1] 迁移")
    check("resources.merged_into 存在（0013）", lambda: column_exists("resources", "merged_into"))
    check("resource_entries.page_hash 存在（0012）",
          lambda: column_exists("resource_entries", "page_hash"))

    print("\n[2] 鉴权")
    check("无 token 读被拒", lambda: expect(
        client.get(f"{BASE}/v1/resources").status_code, 401))
    check("错 token 读被拒", lambda: expect(
        client.get(f"{BASE}/v1/resources", headers={"Authorization": "Bearer wrong"}).status_code, 401))
    check("无 token 写被拒", lambda: expect(
        client.post(f"{BASE}/v1/resources/merge", json={"items": []}).status_code, 401))
    check("正确 token 可读", lambda: expect(
        client.get(f"{BASE}/v1/resources", headers=auth).status_code, 200))

    print("\n[3] R2 上传")
    check("上传对象", lambda: expect(
        client.put(f"{BASE}/v1/assets/{ASSET_HASH}", content=ASSET_BODY, headers=auth).status_code, 200))
    check("重复上传幂等", lambda: expect(
        client.put(f"{BASE}/v1/assets/{ASSET_HASH}", content=ASSET_BODY, headers=auth).status_code, 200))
    check("哈希不匹配被拒", lambda: expect(
        client.put(f"{BASE}/v1/assets/{'0' * 64}", content=ASSET_BODY, headers=auth).status_code, 400))
    check("取回内容一致", lambda: same(
        client.get(f"{BASE}/v1/assets/{ASSET_HASH}", headers=auth).content, ASSET_BODY))

    print("\n[4] 写入与查询")
    check("建运行（带作业）", lambda: expect(
        client.post(f"{BASE}/v1/runs", headers=auth,
                    json={"id": RUN_ID, "source": "import", "config": {},
                          "jobs": [{"id": JOB_ID, "kind": "import", "payload": {}}]}).status_code, 201))
    check("提交批次", lambda: expect(
        client.post(f"{BASE}/v1/runs/{RUN_ID}/batches", headers=auth,
                    json=batch_body()).status_code, 200))

    def run_metrics():
        body = client.get(f"{BASE}/v1/runs/{RUN_ID}", headers=auth).json()
        metrics = body["metrics"]
        assert metrics["resources"] == 1, f"resources={metrics['resources']}"
        assert metrics["records"] == 1, f"records={metrics['records']}"
        assert body["status"] == "complete", f"status={body['status']}"
        return f"resources={metrics['resources']} status={body['status']}"

    check("运行指标可查", run_metrics)

    def resource_visible():
        items = client.get(f"{BASE}/v1/resources", headers=auth,
                           params={"domain": "acceptance-test.example"}).json()["items"]
        assert len(items) == 1, f"查到 {len(items)} 条"
        return f"hostname={items[0]['hostname']}"

    check("资源可查", resource_visible)

    print("\n[5] 幂等与冲突")
    check("同一批次重放不重复写", lambda: replay_is_noop(client, auth))
    check("同 batch_id 不同内容被拒（409）", lambda: expect(
        client.post(f"{BASE}/v1/runs/{RUN_ID}/batches", headers=auth,
                    json=batch_body(next_cursor=2)).status_code, 409))
    check("作业已完成后再提交被拒（409）", lambda: expect(
        client.post(f"{BASE}/v1/runs/{RUN_ID}/batches", headers=auth,
                    json=batch_body(batch_id=hashlib.sha256(b"stale").hexdigest())).status_code, 409))

    print("\n[6] 恢复：对象已上传但 D1 未登记")
    check("建第二个运行", lambda: expect(
        client.post(f"{BASE}/v1/runs", headers=auth,
                    json={"id": RUN2_ID, "source": "import", "config": {},
                          "jobs": [{"id": JOB2_ID, "kind": "import", "payload": {}}]}).status_code, 201))
    check("blob 大小不符被拒（409）", lambda: expect(
        client.post(f"{BASE}/v1/runs/{RUN2_ID}/batches", headers=auth,
                    json=batch_body(run=RUN2_ID, job=JOB2_ID,
                                    batch_id=hashlib.sha256(b"size-mismatch").hexdigest(),
                                    writes=[["blob", ASSET_HASH, len(ASSET_BODY) + 1]])).status_code, 409))
    check("对象已在 R2，补登记即恢复", lambda: expect(
        client.post(f"{BASE}/v1/runs/{RUN2_ID}/batches", headers=auth,
                    json=batch_body(run=RUN2_ID, job=JOB2_ID,
                                    batch_id=hashlib.sha256(b"recover").hexdigest())).status_code, 200))

    print("\n[7] 导出")
    check("CSV 导出行数 > 0", lambda: export_rows())

    if not args.keep:
        print("\n[8] 清理")
        check("删除测试数据", cleanup)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n{passed}/{len(results)} 项通过")
    for name, ok, detail in results:
        if not ok:
            print(f"  FAIL {name}：{detail}")
    return 0 if passed == len(results) else 1


def replay_is_noop(client, auth):
    before = d1(f"SELECT count(*) AS n FROM resources WHERE id='{RESOURCE_ID}'")
    body = client.post(f"{BASE}/v1/runs/{RUN_ID}/batches", headers=auth, json=batch_body()).json()
    assert body.get("applied") is True, body
    after = d1(f"SELECT count(*) AS n FROM resources WHERE id='{RESOURCE_ID}'")
    assert '"n": 1' in before and '"n": 1' in after, "重放后行数变了"
    return "applied=true，行数不变"


def export_rows():
    """导出里必须能找到刚写进去的那条资源——只看"行数 > 0"在空库上也成立不了，
    在满库上也证明不了写进去的东西出得来。"""
    output = ROOT / "tmp" / "acceptance-export.csv"
    output.parent.mkdir(exist_ok=True)
    # CLI 认的是 `LINKMINING_WORKER_URL`（`--worker-url` 的默认值来源），
    # 不是本脚本用的 `LINKMINING_URL`。两个都要给，否则导出会打到 8787 那个库上，
    # 明明验的是 8788 的空库，导出却是满库的 11560 行。
    env = {**os.environ, "LINKMINING_URL": BASE, "LINKMINING_WORKER_URL": BASE,
           "LINKMINING_TOKEN": load_token(), "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-m", "linkmining.cli", "export", "--format", "csv",
         "--output", str(output)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )
    assert result.returncode == 0, (result.stderr or result.stdout).strip()[:300]
    with output.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    hosts = {row.get("hostname") for row in rows}
    assert "acceptance-test.example" in hosts, f"导出 {len(rows)} 行，没有测试资源"
    return f"{len(rows)} 行，含测试资源"


def cleanup():
    """删掉测试数据。**一条一条执行**，不拼成一条多语句命令。

    拼在一起会整批报 `FOREIGN KEY constraint failed`：`wrangler d1 execute --command`
    把多条语句当成一批跑，外键检查不在每条之后立刻做，于是"先删子表再删父表"的顺序
    就不起作用了。实测同样这 12 条，逐条执行全部成功、拼成一条就失败。
    """
    statements = [
        f"DELETE FROM applied_batches WHERE run_id IN ('{RUN_ID}', '{RUN2_ID}')",
        f"DELETE FROM asset_observations WHERE run_id IN ('{RUN_ID}', '{RUN2_ID}')",
        f"DELETE FROM discoveries WHERE run_id IN ('{RUN_ID}', '{RUN2_ID}')",
        f"DELETE FROM jobs WHERE run_id IN ('{RUN_ID}', '{RUN2_ID}')",
        f"DELETE FROM runs WHERE id IN ('{RUN_ID}', '{RUN2_ID}')",
        f"DELETE FROM resource_sources WHERE resource_id='{RESOURCE_ID}'",
        f"DELETE FROM resources WHERE id='{RESOURCE_ID}'",
        f"DELETE FROM records WHERE id='{RECORD_ID}'",
        f"DELETE FROM assets WHERE id='{ASSET_ID}'",
        f"DELETE FROM blobs WHERE hash='{ASSET_HASH}'",
        "DELETE FROM domains WHERE hostname='acceptance-test.example'",
        f"DELETE FROM sources WHERE id='{SOURCE_ID}'",
    ]
    for statement in statements:
        d1(statement)
    return f"{len(statements)} 条语句"


if __name__ == "__main__":
    sys.exit(main())
