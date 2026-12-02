type Scalar = string | number | null;
type Statement = { bind(...args: Scalar[]): Statement; first<T>(): Promise<T | null>; all<T>(): Promise<{ results: T[] }>; run(): Promise<unknown> };
// batch 的返回值里只有 `meta.changes` 有用：它告诉我们这条 `INSERT OR IGNORE` 到底
// 插进去了（1）还是撞上已有主键被忽略（0）。类型只声明这一项，别的一概不碰。
type BatchResult = { meta?: { changes?: number } };
type Env = {
  DB: { prepare(sql: string): Statement; batch(statements: Statement[]): Promise<BatchResult[]> };
  RAW: { put(key: string, content: ArrayBuffer): Promise<unknown>; head(key: string): Promise<{ size: number } | null>; get(key: string): Promise<{ body: ReadableStream } | null> };
  LINKMINING_TOKEN?: string;
  LINKMINING_READ_TOKEN?: string;
};

class ApiError extends Error {
  constructor(readonly status: number, readonly code: string) { super(code); }
}

const maxAsset = 8 * 1024 * 1024;
const hashPattern = /^[a-f0-9]{64}$/;
const idPattern = /^[a-f0-9-]{36}$/;
// 允许放弃的只有两种已确认的结论：站点结构上没有入口，或者站点已经不存在。
// `blocked`（暂时不知道）、`disallowed`（robots 拒绝）、`not_found` 都必须保留。
const entryStatuses = new Set(["pending", "found", "no_entry", "not_found", "blocked", "dead", "disallowed"]);
const droppableEntryStatuses = new Set(["no_entry", "dead"]);
const resourceStatuses = new Set(["initial", "active", "dropped"]);
// 站点存活判定。transient 和 dead 必须分开：5xx/超时当死站会误杀正在维护的站点。
const siteVerdicts = new Set(["alive", "parked", "blocked", "transient", "dead"]);
// 提交状态。`no_reply` 和 `rejected` 必须分开：前者还能催，后者只能换站。
// `removed` 是曾经收录又被删掉——它说明这个入口不能再用，和"还没提交"完全不同。
const submissionStatuses = new Set(["submitted", "approved", "rejected", "no_reply", "removed"]);
const response = (body: unknown, status = 200) => Response.json(body, { status, headers: { "Cache-Control": "no-store" } });

async function digest(content: BufferSource) {
  return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", content)))
    .map((value) => value.toString(16).padStart(2, "0")).join("");
}

async function bytes(request: Request, limit: number) {
  if (Number(request.headers.get("content-length")) > limit) throw new ApiError(413, "body_too_large");
  const reader = request.body?.getReader();
  const result = new Uint8Array(limit);
  let offset = 0;
  if (reader) {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      if (offset + value.length > limit) {
        await reader.cancel();
        throw new ApiError(413, "body_too_large");
      }
      result.set(value, offset);
      offset += value.length;
    }
  }
  return result.buffer.slice(0, offset);
}

async function json(request: Request) {
  const buffer = await bytes(request, 2 * 1024 * 1024);
  try { return { body: JSON.parse(new TextDecoder().decode(buffer)), fingerprint: await digest(buffer) }; }
  catch { throw new ApiError(400, "invalid_json"); }
}

const writes = {
  source: ["INSERT INTO sources VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET metadata=excluded.metadata", 4],
  discovery: ["INSERT OR IGNORE INTO discoveries (run_id,source_id,query,position,title,snippet) VALUES (?, ?, ?, ?, ?, ?)", 6],
  blob: ["INSERT OR IGNORE INTO blobs VALUES (?, ?)", 2],
  asset: ["INSERT OR IGNORE INTO assets VALUES (?, ?, ?, ?, ?, ?, ?, ?)", 8],
  observation: ["INSERT INTO asset_observations (run_id,asset_id,commit_sha) VALUES (?, ?, ?) ON CONFLICT DO NOTHING", 3],
  validators: [`INSERT INTO asset_validators VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id,identity)
    DO UPDATE SET asset_id=excluded.asset_id, etag=excluded.etag, last_modified=excluded.last_modified`, 5],
  record: ["INSERT OR IGNORE INTO records VALUES (?, ?, ?, ?, ?, ?)", 6],
  domain: ["INSERT OR IGNORE INTO domains VALUES (?, ?)", 2],
  resource: ["INSERT OR IGNORE INTO resources (id,hostname,category,website_url,submission_url,source_page_url,target_url) VALUES (?, ?, ?, ?, ?, ?, ?)", 7],
  relation: ["INSERT OR IGNORE INTO resource_sources VALUES (?, ?, ?)", 3],
} as const;

const validCount = (n: unknown) => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
const validHash = (value: unknown) => typeof value === "string" && hashPattern.test(value);

type Job = { id: string; kind: string; payload: object };

function enqueue(env: Env, run: string, jobs: Job[]) {
  const statements = [];
  for (let offset = 0; offset < jobs.length; offset += 24) {
    const chunk = jobs.slice(offset, offset + 24);
    const bindings = chunk.flatMap((job) => {
      if (!job || !validHash(job.id) || !["search", "repo", "asset", "import"].includes(job.kind)
          || !job.payload || typeof job.payload !== "object") throw new ApiError(400, "invalid_job");
      return [run, job.id, job.kind, JSON.stringify(job.payload)];
    });
    statements.push(env.DB.prepare(`INSERT OR IGNORE INTO jobs (run_id,id,kind,payload)
      VALUES ${chunk.map(() => "(?, ?, ?, ?)").join(", ")}`).bind(...bindings));
  }
  return statements;
}

async function applyBatch(env: Env, run: string, request: Request) {
  const { body, fingerprint } = await json(request);
  if (!body || !validHash(body.job_id) || !validHash(body.batch_id) || !validCount(body.cursor)
      || !validCount(body.attempts) || !validCount(body.next_cursor) || !validCount(body.retry_at)
      || (body.next_payload != null && typeof body.next_payload !== "object")
      || body.next_cursor < body.cursor || !["pending", "retry", "failed", "done"].includes(body.state)
      || (body.error != null && (typeof body.error !== "string" || body.error.length > 240))
      || !Array.isArray(body.writes) || body.writes.length > 40
      || !Array.isArray(body.jobs) || body.jobs.length > 24) throw new ApiError(400, "invalid_batch");
  const previous = () => env.DB.prepare("SELECT fingerprint FROM applied_batches WHERE run_id=? AND job_id=? AND batch_id=?")
    .bind(run, body.job_id, body.batch_id).first<{ fingerprint: string }>();
  const existing = await previous();
  if (existing) {
    if (existing.fingerprint !== fingerprint) throw new ApiError(409, "batch_conflict");
    // 重放同一批：什么都没写，新增数就是 0。这不是"未知"，是确定没有新增。
    return response({ applied: true, replayed: true, created: 0, linked: 0 });
  }
  const statements = [env.DB.prepare("INSERT INTO applied_batches VALUES (?, ?, ?, ?, ?, ?)")
    .bind(run, body.job_id, body.batch_id, fingerprint, body.cursor, body.attempts)];
  // 记住 resource / relation 两条写在 statements 里的下标，跑完按 `meta.changes` 数出
  // 真正插进去几行。这两条都是 `INSERT OR IGNORE`：命中已有主键时 changes 为 0。
  // 重跑同一个查询时，"这次采到 40 条"和"这次新增 3 条"是两件事，只有后者值得看。
  const resourceIndexes: number[] = [];
  const relationIndexes: number[] = [];
  for (const write of body.writes) {
    if (!Array.isArray(write) || !Object.hasOwn(writes, write[0])) throw new ApiError(400, "invalid_write");
    const [name, ...fields] = write;
    const [sql, count] = writes[name as keyof typeof writes];
    if (fields.length !== count || fields.some((v) => v !== null && typeof v !== "string" && typeof v !== "number")
        || (["discovery", "observation"].includes(name) && fields[0] !== run)) throw new ApiError(400, "invalid_fields");
    if (name === "blob") {
      if (!validHash(fields[0]) || !validCount(fields[1])) throw new ApiError(400, "invalid_blob");
      const object = await env.RAW.head(fields[0]);
      if (object?.size !== fields[1]) throw new ApiError(409, "missing_blob");
    }
    if (name === "resource") resourceIndexes.push(statements.length);
    if (name === "relation") relationIndexes.push(statements.length);
    statements.push(env.DB.prepare(sql).bind(...fields));
  }
  statements.push(...enqueue(env, run, body.jobs));
  statements.push(env.DB.prepare("UPDATE jobs SET state=?, cursor=?, attempts=?, retry_at=?, error=?, payload=COALESCE(?,payload) WHERE run_id=? AND id=?")
    .bind(body.state, body.next_cursor, body.attempts + Number(["retry", "failed"].includes(body.state)),
      body.retry_at, body.error ?? null, body.next_payload ? JSON.stringify(body.next_payload) : null, run, body.job_id));
  const inserted = (indexes: number[], results: BatchResult[]) =>
    indexes.filter((index) => Number(results[index]?.meta?.changes ?? 0) > 0).length;
  let results: BatchResult[];
  try {
    results = await env.DB.batch(statements);
  } catch (error) {
    const committed = await previous();
    if (committed?.fingerprint === fingerprint) return response({ applied: true, replayed: true, created: 0, linked: 0 });
    if (committed || String(error).includes("job checkpoint changed")) throw new ApiError(409, "batch_conflict");
    throw error;
  }
  return response({
    applied: true,
    created: inserted(resourceIndexes, results),
    linked: inserted(relationIndexes, results),
  });
}

async function resources(env: Env, params: URLSearchParams) {
  const conditions = ["r.id > ?"];
  const values: Scalar[] = [params.get("after") || ""];
  // 归并之后默认只看代表行：一个目录站的不同详情页算一个站。要看全量加
  // `include_merged=true`（归并命令自己要用它算当前状态）。
  if (params.get("include_merged") !== "true") conditions.push("r.merged_into IS NULL");
  for (const [name, column] of [
    ["domain", "hostname"],
    ["category", "category"],
    ["status", "status"],
    ["entry_status", "entry_status"],
    ["site_kind", "site_kind"],
  ]) {
    const value = params.get(name);
    if (value) { conditions.push(`r.${column} = ?`); values.push(value); }
  }
  const source = params.get("source");
  if (source) {
    conditions.push(`EXISTS (SELECT 1 FROM resource_sources f JOIN records fr ON fr.id=f.record_id
      JOIN assets fa ON fa.id=fr.asset_id JOIN sources fs ON fs.id=fa.source_id
      WHERE f.resource_id=r.id AND (fs.id=? OR fs.channel=?))`);
    values.push(source, source);
  }
  // 有候选入口地址的：外部清单导入的站带着一个没验证过的 URL。要把它们挑出来
  // 逐个验证，否则只能按 entry_status 全量翻一遍库（8000+ 条）。
  if (params.get("has_submission") === "true") {
    conditions.push("r.submission_url IS NOT NULL AND r.submission_url <> ''");
  }
  const { results } = await env.DB.prepare(`SELECT r.*,
    (SELECT json_group_array(json_object('source_id', s.id, 'source_url', s.url, 'asset_url', a.final_url,
        'asset_hash', a.blob_hash, 'locator', rec.locator, 'parser_version', rec.version,
        'claims', json(rs.claims)))
      FROM resource_sources rs JOIN records rec ON rec.id=rs.record_id
      JOIN assets a ON a.id=rec.asset_id JOIN sources s ON s.id=a.source_id
      WHERE rs.resource_id=r.id) AS sources
    FROM resources r WHERE ${conditions.join(" AND ")} ORDER BY r.id LIMIT 50`)
    .bind(...values).all<{ id: string; sources: string }>();
  return response({ items: results.map((row) => ({ ...row, sources: JSON.parse(row.sources) })),
    after: results.length === 50 ? results[49].id : null });
}

async function entries(env: Env, params: URLSearchParams) {
  const conditions = ["1=1"];
  const values: Scalar[] = [];
  const conditioned = params.get("conditioned");
  if (conditioned === "false") conditions.push("e.conditioned_at IS NULL");
  if (conditioned === "true") conditions.push("e.conditioned_at IS NOT NULL");
  // 到期复检：只取上次判定早于这个日期的入口。传日期而不是天数，
  // 是因为"今天"由调用方定——Worker 里取 now 会和 CLI 的时区对不上。
  const conditionedBefore = params.get("conditioned_before");
  if (conditionedBefore) {
    conditions.push("e.conditioned_at IS NOT NULL AND date(e.conditioned_at) <= ?");
    values.push(conditionedBefore);
  }
  // 入口页改版过的：`page_changed_at` 是"和上一次的指纹不同"的时间戳，
  // 由 `/resources/analyze` 在写入时算出来，不需要额外扫一遍。
  if (params.get("changed") === "true") conditions.push("e.page_changed_at IS NOT NULL");
  for (const [name, column] of [["capability", "capability"], ["cost", "cost"]]) {
    const value = params.get(name);
    if (value) { conditions.push(`e.${column} = ?`); values.push(value); }
  }
  const after = params.get("after") || "";
  if (after) { conditions.push("e.id > ?"); values.push(after); }
  const { results } = await env.DB.prepare(
    `SELECT e.*, r.hostname, r.entry_status, r.site_verdict, r.site_kind
       FROM resource_entries e JOIN resources r ON r.id=e.resource_id
      WHERE ${conditions.join(" AND ")} ORDER BY e.id LIMIT 50`,
  ).bind(...values).all<{ id: string }>();
  return response({
    items: results,
    after: results.length === 50 ? results[results.length - 1].id : null,
  });
}

async function recordConditions(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 200) throw new ApiError(400, "invalid_conditions");
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    if (!item || typeof item.id !== "string" || !item.id) throw new ApiError(400, "invalid_conditions");
    const entryId: string = item.id;
    const pick = (key: string) => (typeof item[key] === "string" ? (item[key] as string).slice(0, 40) : null);
    // 条件复检本来就要抓入口页，顺手把内容指纹一起写回来——这是 page_hash 的日常
    // 来源（入口发现只跑过一轮，靠它才补得满库）。改版判定规则与 `/resources/analyze`
    // 里那条 INSERT 必须一致：只有"这次取到指纹"且"和旧指纹不同"才算改版。
    const pageHash = typeof item.page_hash === "string" ? item.page_hash.slice(0, 64) : null;
    const pageHashLen = typeof item.page_hash_len === "number" ? Math.trunc(item.page_hash_len) : null;
    statements.push(env.DB.prepare(
      `UPDATE resource_entries
          SET cost=?, price_hint=?, registration=?, reciprocal=?, fields_json=?,
              condition_evidence=?, conditioned_at=datetime('now'),
              page_changed_at = CASE
                WHEN ? IS NOT NULL AND page_hash IS NOT NULL AND ? <> page_hash
                THEN datetime('now') ELSE page_changed_at END,
              previous_page_hash = CASE
                WHEN ? IS NOT NULL AND page_hash IS NOT NULL AND ? <> page_hash
                THEN page_hash ELSE previous_page_hash END,
              page_hash=COALESCE(?, page_hash),
              page_hash_len=COALESCE(?, page_hash_len),
              page_hashed_at = CASE WHEN ? IS NULL THEN page_hashed_at
                                    ELSE datetime('now') END
        WHERE id=?`,
    ).bind(
      pick("cost"),
      pick("price_hint"),
      pick("registration"),
      pick("reciprocal"),
      Array.isArray(item.fields) ? JSON.stringify(item.fields).slice(0, 500) : null,
      item.evidence ? JSON.stringify(item.evidence).slice(0, 4000) : null,
      pageHash,
      pageHash,
      pageHash,
      pageHash,
      pageHash,
      pageHashLen,
      pageHash,
      entryId,
    ));
  }
  await env.DB.batch(statements);
  return response({ updated: items.length });
}

async function recordLinkChecks(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 200) throw new ApiError(400, "invalid_link_checks");
  const verdicts = new Set(["dofollow", "nofollow", "missing", "unreachable"]);
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    if (!item || typeof item.source_url !== "string" || typeof item.target_url !== "string") {
      throw new ApiError(400, "invalid_link_checks");
    }
    if (typeof item.verdict !== "string" || !verdicts.has(item.verdict)) throw new ApiError(400, "invalid_link_checks");
    const pick = (key: string, limit = 2000) => (typeof item[key] === "string" ? (item[key] as string).slice(0, limit) : null);
    // 每次验证存一行，不覆盖：同一条链接可能这次 dofollow、下次被改成 nofollow。
    statements.push(env.DB.prepare(
      `INSERT INTO link_checks
        (id, source_url, target_url, verdict, found, link_count, dofollow_count,
         rel_values, destination, target_final_url, redirect_hops, evidence)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).bind(
      crypto.randomUUID(),
      pick("source_url")!,
      pick("target_url")!,
      item.verdict,
      item.found ? 1 : 0,
      typeof item.link_count === "number" ? item.link_count : 0,
      typeof item.dofollow_count === "number" ? item.dofollow_count : 0,
      Array.isArray(item.rel_values) ? JSON.stringify(item.rel_values).slice(0, 500) : null,
      pick("destination", 64),
      pick("target_final_url"),
      typeof item.redirect_hops === "number" ? item.redirect_hops : 0,
      item.evidence ? JSON.stringify(item.evidence).slice(0, 4000) : null,
    ));
  }
  await env.DB.batch(statements);
  return response({ created: items.length });
}

async function recordSubmissions(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 200) throw new ApiError(400, "invalid_submissions");
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    const text = (key: string, limit = 2000) => (typeof item[key] === "string" && (item[key] as string).trim()
      ? (item[key] as string).trim().slice(0, limit) : null);
    const entryId = text("entry_id", 128);
    const resourceId = text("resource_id", 64);
    const entryUrl = text("entry_url");
    if (!entryId || !resourceId || !entryUrl) throw new ApiError(400, "invalid_submissions");
    if (typeof item.status !== "string" || !submissionStatuses.has(item.status)) {
      throw new ApiError(400, "invalid_submissions");
    }
    // 一个入口一行，按 entry_id 覆盖。submitted_at 只在"重新进入 submitted"时刷新：
    // 首次提交的时间是复检间隔的基准，后续改成 approved 不该把它推后。
    // 反过来 removed/rejected 之后又提交，那是一次新的提交，日期必须重算。
    statements.push(env.DB.prepare(
      `INSERT INTO submissions
        (id, entry_id, resource_id, entry_url, status, published_url, note, submitted_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')), datetime('now'))
       ON CONFLICT(entry_id) DO UPDATE SET
         status=excluded.status,
         resource_id=excluded.resource_id,
         entry_url=excluded.entry_url,
         published_url=COALESCE(excluded.published_url, submissions.published_url),
         note=COALESCE(excluded.note, submissions.note),
         submitted_at=CASE
           WHEN excluded.status='submitted' AND submissions.status<>'submitted'
             THEN COALESCE(excluded.submitted_at, datetime('now'))
           ELSE submissions.submitted_at END,
         updated_at=datetime('now')`,
    ).bind(
      crypto.randomUUID(),
      entryId,
      resourceId,
      entryUrl,
      item.status,
      text("published_url"),
      text("note", 500),
      text("submitted_at", 40),
    ));
  }
  await env.DB.batch(statements);
  return response({ recorded: items.length });
}

async function latestLinkChecks(env: Env, params: URLSearchParams) {
  // 每个 (来源页, 目标) 只要最近一次。复检调度问的是"这条链接上次什么时候看的"，
  // 不需要全部历史——历史留在 link_checks 里，要看趋势再按 pair 查。
  //
  // 用相关子查询取 id 而不是 JOIN MAX(checked_at)：同一秒内验两次时
  // checked_at 完全相同，JOIN 会返回两行，"上次什么时候看的"就成了歧义。
  const conditions = ["1=1"];
  const values: Scalar[] = [];
  const source = params.get("source_url");
  if (source) { conditions.push("lc.source_url = ?"); values.push(source); }
  const { results } = await env.DB.prepare(
    `SELECT lc.source_url, lc.target_url, lc.verdict, lc.destination, lc.checked_at
       FROM link_checks lc
      WHERE lc.id = (SELECT l2.id FROM link_checks l2
                      WHERE l2.source_url = lc.source_url AND l2.target_url = lc.target_url
                      ORDER BY l2.checked_at DESC, l2.rowid DESC LIMIT 1)
        AND ${conditions.join(" AND ")}
      ORDER BY lc.checked_at DESC LIMIT 2000`,
  ).bind(...values).all();
  return response({ items: results, count: results.length });
}

async function submissions(env: Env, params: URLSearchParams) {
  const conditions = ["1=1"];
  const values: Scalar[] = [];
  for (const [name, column] of [["status", "s.status"], ["resource_id", "s.resource_id"], ["entry_id", "s.entry_id"]]) {
    const value = params.get(name);
    if (value) { conditions.push(`${column} = ?`); values.push(value); }
  }
  const raw = Number(params.get("limit"));
  const limit = Number.isFinite(raw) && raw > 0 ? Math.min(Math.trunc(raw), 2000) : 200;
  // entry_id 有唯一约束，所以这张表的行数不会超过入口数（当前 621）。
  // 不设游标分页：一次全取比翻页简单，且 2000 的上限已经高于任何可能行数。
  const { results } = await env.DB.prepare(
    `SELECT s.*, r.hostname, e.capability
       FROM submissions s
       LEFT JOIN resources r ON r.id = s.resource_id
       LEFT JOIN resource_entries e ON e.id = s.entry_id
      WHERE ${conditions.join(" AND ")}
      ORDER BY s.submitted_at DESC, s.entry_id LIMIT ?`,
  ).bind(...values, limit).all();
  return response({ items: results, count: results.length });
}

async function analyzeResources(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 200) throw new ApiError(400, "invalid_analysis");
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    if (!item || typeof item.id !== "string" || !hashPattern.test(item.id)) throw new ApiError(400, "invalid_analysis");
    if (typeof item.entry_status !== "string" || !entryStatuses.has(item.entry_status)) throw new ApiError(400, "invalid_analysis");
    const status = typeof item.status === "string" ? item.status : "initial";
    if (!resourceStatuses.has(status)) throw new ApiError(400, "invalid_analysis");
    // 只有已确认的结论才允许把资源标成 dropped，避免把抓取失败当成没有入口。
    if (status === "dropped" && !droppableEntryStatuses.has(item.entry_status)) throw new ApiError(400, "invalid_analysis");
    // `submission_url` 只在新结论真的找到入口时才覆盖。入口分析是**发现**步骤，
    // 它找不到入口（blocked / disallowed / not_found）不代表原来那个地址不存在——
    // 2026-12-01 跑新导入的 1253 个站时，一条 `UPDATE ... submission_url=NULL` 把
    // 导入表里人工填的入口地址洗掉了 868 条，Reddit 的 `r/SaaS` 就是这么没的。
    statements.push(env.DB.prepare(
      `UPDATE resources SET site_kind=?, opportunity=?, capabilities=?, entry_status=?, entry_reason=?,
        entry_checked_at=datetime('now'), submission_url=COALESCE(?, submission_url), status=?
        WHERE id=?`
    ).bind(
      typeof item.site_kind === "string" ? item.site_kind : null,
      typeof item.opportunity === "string" ? item.opportunity : null,
      typeof item.capabilities === "string" ? item.capabilities : null,
      item.entry_status,
      typeof item.entry_reason === "string" ? item.entry_reason.slice(0, 500) : null,
      typeof item.submission_url === "string" ? item.submission_url : null,
      status,
      item.id,
    ));

    // 入口按 (resource, capability) 一行。重跑要清掉站点上已经不存在的入口，
    // 但不能整表 DELETE 再重建：那会把 Phase 4 判出来的 cost / registration /
    // fields_json / condition_evidence 一起清空（2026-11-30 实测 628 行只剩 4 行）。
    // 改成先 upsert 本次发现的入口，再删掉不在本次结果里的旧入口。
    const entries = Array.isArray(item.entries) ? item.entries : [];
    // 取到局部变量：闭包里访问 item.id 会丢掉前面 typeof 的收窄，tsc 报 unknown。
    const resourceId: string = item.id;
    const keep: string[] = [];
    entries.slice(0, 24).forEach((raw, index) => {
      const entry = raw as Record<string, unknown>;
      if (!entry || typeof entry.url !== "string" || typeof entry.capability !== "string") return;
      const url = entry.url.slice(0, 2000);
      if (!url) return;
      const capability: string = entry.capability;
      // id 用 resource + capability：一个资源的一种能力只留一条，换 URL 时替换而不是堆积。
      const entryId = `${resourceId}:${capability}`.slice(0, 128);
      keep.push(entryId);
      statements.push(env.DB.prepare(
        `INSERT INTO resource_entries
          (id, resource_id, entry_url, capability, method, score, evidence, is_primary,
           http_status, final_url, verified_at, page_hash, page_hash_len, page_hashed_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?, ?,
                 CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END)
         ON CONFLICT(id) DO UPDATE SET
           entry_url=excluded.entry_url,
           method=excluded.method,
           score=excluded.score,
           evidence=excluded.evidence,
           is_primary=excluded.is_primary,
           http_status=excluded.http_status,
           final_url=excluded.final_url,
           verified_at=excluded.verified_at,
           -- 只有"这一轮取到了新指纹"且"和旧指纹不同"才算改版。没取到内容时传 NULL，
           -- 抓取失败不是页面变了；COALESCE 保留旧值。
           page_changed_at = CASE
             WHEN excluded.page_hash IS NOT NULL
              AND resource_entries.page_hash IS NOT NULL
              AND excluded.page_hash <> resource_entries.page_hash
             THEN datetime('now') ELSE resource_entries.page_changed_at END,
           previous_page_hash = CASE
             WHEN excluded.page_hash IS NOT NULL
              AND resource_entries.page_hash IS NOT NULL
              AND excluded.page_hash <> resource_entries.page_hash
             THEN resource_entries.page_hash ELSE resource_entries.previous_page_hash END,
           page_hash=COALESCE(excluded.page_hash, resource_entries.page_hash),
           page_hash_len=COALESCE(excluded.page_hash_len, resource_entries.page_hash_len),
           page_hashed_at=COALESCE(excluded.page_hashed_at, resource_entries.page_hashed_at)`
      ).bind(
        entryId,
        resourceId,
        url,
        capability.slice(0, 32),
        typeof entry.method === "string" ? entry.method.slice(0, 24) : "homepage",
        typeof entry.score === "number" ? entry.score : 0,
        entry.evidence ? JSON.stringify(entry.evidence).slice(0, 4000) : null,
        index === 0 ? 1 : 0,
        typeof entry.http_status === "number" ? entry.http_status : null,
        typeof entry.final_url === "string" ? entry.final_url.slice(0, 2000) : null,
        typeof entry.page_hash === "string" ? entry.page_hash.slice(0, 64) : null,
        typeof entry.page_hash_len === "number" ? Math.trunc(entry.page_hash_len) : null,
        typeof entry.page_hash === "string" ? entry.page_hash.slice(0, 64) : null,
      ));
    });
    statements.push(keep.length
      ? env.DB.prepare(
        `DELETE FROM resource_entries WHERE resource_id=? AND id NOT IN (${keep.map(() => "?").join(",")})`,
      ).bind(resourceId, ...keep)
      : env.DB.prepare("DELETE FROM resource_entries WHERE resource_id=?").bind(resourceId));
  }
  await env.DB.batch(statements);
  return response({ updated: statements.length });
}

async function mergeResources(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 500) throw new ApiError(400, "invalid_merge");
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    const id = typeof item.id === "string" ? item.id : "";
    if (!id) throw new ApiError(400, "invalid_merge");
    // `merged_into` 传 null 表示撤销归并——`merge-sites --undo` 走同一条路径，
    // 不需要为"反向操作"另开一个接口。
    const into = typeof item.merged_into === "string" && item.merged_into
      ? item.merged_into.slice(0, 128) : null;
    if (into === id) throw new ApiError(400, "invalid_merge");
    statements.push(env.DB.prepare("UPDATE resources SET merged_into=? WHERE id=?").bind(into, id));
  }
  await env.DB.batch(statements);
  return response({ updated: items.length });
}

async function recordSiteChecks(env: Env, request: Request) {
  const { body } = await json(request);
  const items = body && (body as { items?: unknown }).items;
  if (!Array.isArray(items) || items.length === 0 || items.length > 200) throw new ApiError(400, "invalid_checks");
  const statements: Statement[] = [];
  for (const raw of items) {
    const item = raw as Record<string, unknown>;
    if (!item || typeof item.id !== "string" || !hashPattern.test(item.id)) throw new ApiError(400, "invalid_checks");
    if (typeof item.verdict !== "string" || !siteVerdicts.has(item.verdict)) throw new ApiError(400, "invalid_checks");
    const resourceId: string = item.id;
    const verdict: string = item.verdict;
    const stamp = typeof item.checked_at === "string" && item.checked_at ? item.checked_at : new Date().toISOString();
    const reason = typeof item.reason === "string" ? item.reason.slice(0, 200) : null;
    // 规则切换后的账目对平（Python 侧 `reconcile-sites`）：只改 resources 上的投影，
    // **不写 site_checks**。那是一次真实的检测历史，没有新检测就不能覆盖它——
    // 否则 `checked_at` 那天留下的取证会被一条"重算结论"替换掉，等于伪造记录。
    if (item.reconciled === true) {
      statements.push(env.DB.prepare(
        "UPDATE resources SET site_verdict=?, site_failures=?, site_reason=? WHERE id=?",
      ).bind(
        verdict,
        typeof item.site_failures === "number" && item.site_failures > 0
          ? Math.min(Math.round(item.site_failures), 999) : 0,
        reason,
        resourceId,
      ));
      continue;
    }
    // 同一天同一站只留一条：复检覆盖当天结论，历史按天累积，复检时能看出"连续失败"。
    statements.push(env.DB.prepare(
      `INSERT OR REPLACE INTO site_checks
        (id, resource_id, checked_at, verdict, reason, dns_ok, address, http_status,
         final_url, elapsed_ms, content_kind, evidence)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
    ).bind(
      `${resourceId}:${stamp.slice(0, 10)}`,
      resourceId,
      stamp,
      verdict,
      reason,
      item.dns_ok ? 1 : 0,
      typeof item.address === "string" ? item.address.slice(0, 64) : null,
      typeof item.http_status === "number" ? item.http_status : null,
      typeof item.final_url === "string" ? item.final_url.slice(0, 2000) : null,
      typeof item.elapsed_ms === "number" ? Math.round(item.elapsed_ms) : null,
      typeof item.content_kind === "string" ? item.content_kind.slice(0, 24) : null,
      item.evidence ? JSON.stringify(item.evidence).slice(0, 4000) : null,
    ));
    // site_reason 是最近一次的投影，只给复检调度用（按原因分级间隔）。
    // 判定规则仍在 Python：Worker 只存，改阈值和分档不用动这里。
    statements.push(env.DB.prepare(
      "UPDATE resources SET site_verdict=?, site_checked_at=?, site_failures=?, site_reason=? WHERE id=?",
    ).bind(
      verdict,
      stamp,
      typeof item.site_failures === "number" && item.site_failures > 0
        ? Math.min(Math.round(item.site_failures), 999) : 0,
      reason,
      resourceId,
    ));
  }
  await env.DB.batch(statements);
  return response({ updated: items.length });
}

async function dispatch(request: Request, env: Env) {
  const url = new URL(request.url);
  const path = url.pathname.split("/").slice(1);
  const method = request.method;
  if (!env.LINKMINING_TOKEN) throw new ApiError(503, "token_unconfigured");
  const token = request.headers.get("authorization");
  const encoder = new TextEncoder();
  const provided = await digest(encoder.encode(token ?? ""));
  const expected = await digest(encoder.encode(`Bearer ${env.LINKMINING_TOKEN}`));
  if (provided !== expected) {
    const reader = method === "GET" && env.LINKMINING_READ_TOKEN
      ? await digest(encoder.encode(`Bearer ${env.LINKMINING_READ_TOKEN}`)) : null;
    if (provided !== reader) throw new ApiError(401, "unauthorized");
  }

  if (path.join("/") === "v1/health" && method === "GET") {
    await env.DB.prepare("SELECT id FROM runs LIMIT 1").first();
    return response({ ok: true });
  }
  if (path.length === 3 && path[0] === "v1" && path[1] === "assets" && method === "PUT") {
    const key = path[2];
    if (!validHash(key)) throw new ApiError(400, "invalid_hash");
    const data = await bytes(request, maxAsset);
    if (await digest(data) !== key) throw new ApiError(400, "hash_mismatch");
    if (!await env.RAW.head(key)) await env.RAW.put(key, data);
    return response({ key, size: data.byteLength });
  }
  if (path.length === 3 && path[0] === "v1" && path[1] === "assets" && method === "GET") {
    if (!validHash(path[2])) throw new ApiError(400, "invalid_hash");
    const object = await env.RAW.get(path[2]);
    if (!object) throw new ApiError(404, "asset_not_found");
    return new Response(object.body, { headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" } });
  }
  if (path.join("/") === "v1/asset-validators" && method === "GET") {
    const source = url.searchParams.get("source");
    const identity = url.searchParams.get("identity");
    if (!validHash(source) || !identity) throw new ApiError(400, "invalid_asset_lookup");
    const row = await env.DB.prepare(`SELECT av.asset_id, av.etag, av.last_modified, a.final_url, a.format, a.blob_hash
      FROM asset_validators av JOIN assets a ON a.id=av.asset_id WHERE av.source_id=? AND av.identity=?`)
      .bind(source, identity).first();
    return response({ asset: row });
  }
  if (path.join("/") === "v1/resources" && method === "GET") return resources(env, url.searchParams);
  if (path.join("/") === "v1/entries" && method === "GET") return entries(env, url.searchParams);
  if (path.join("/") === "v1/entries/conditions" && method === "POST") return recordConditions(env, request);
  if (path.join("/") === "v1/link-checks" && method === "POST") return recordLinkChecks(env, request);
  if (path.join("/") === "v1/link-checks/latest" && method === "GET") return latestLinkChecks(env, url.searchParams);
  if (path.join("/") === "v1/submissions" && method === "POST") return recordSubmissions(env, request);
  if (path.join("/") === "v1/submissions" && method === "GET") return submissions(env, url.searchParams);
  if (path.join("/") === "v1/resources/analysis" && method === "POST") return analyzeResources(env, request);
  if (path.join("/") === "v1/resources/merge" && method === "POST") return mergeResources(env, request);
  if (path.join("/") === "v1/sites/checks" && method === "POST") return recordSiteChecks(env, request);
  if (path[0] === "v1" && path[1] === "runs") {
    if (path.length === 2 && method === "POST") {
      const { body } = await json(request);
      if (!body || typeof body.id !== "string" || !idPattern.test(body.id)
          || !["google", "github", "all", "import"].includes(body.source)
          || !body.config || typeof body.config !== "object"
          || !Array.isArray(body.jobs) || body.jobs.length > 80) throw new ApiError(400, "invalid_run");
      await env.DB.batch([
        env.DB.prepare("INSERT OR IGNORE INTO runs(id,source,config) VALUES (?, ?, ?)").bind(body.id, body.source, JSON.stringify(body.config)),
        ...enqueue(env, body.id, body.jobs),
      ]);
      return response({ id: body.id }, 201);
    }
    const id = path[2] || "";
    if (!idPattern.test(id)) throw new ApiError(404, "not_found");
    if (path.length === 4 && path[3] === "batches" && method === "POST") return applyBatch(env, id, request);
    if (path.length === 5 && path[3] === "jobs" && method === "GET" && validHash(path[4])) {
      const job = await env.DB.prepare("SELECT * FROM jobs WHERE run_id=? AND id=?").bind(id, path[4]).first<{ payload: string }>();
      if (!job) throw new ApiError(404, "job_not_found");
      return response({ ...job, payload: JSON.parse(job.payload) });
    }
    if (path.length === 4 && path[3] === "jobs" && method === "GET") {
      const job = await env.DB.prepare(`SELECT * FROM jobs WHERE run_id=? AND state IN ('pending','retry') AND retry_at<=unixepoch()
        ORDER BY retry_at, kind, id LIMIT 1`).bind(id).first<{ payload: string }>();
      return response({ job: job && { ...job, payload: JSON.parse(job.payload) } });
    }
    if (path.length === 3 && method === "GET") {
      const run = await env.DB.prepare("SELECT * FROM runs WHERE id=?").bind(id).first<{ config: string }>();
      if (!run) throw new ApiError(404, "run_not_found");
      const { results: jobs } = await env.DB.prepare("SELECT kind,state,count(*) AS count FROM jobs WHERE run_id=? GROUP BY kind,state").bind(id).all<{ kind: string; state: string; count: number }>();
      const { results: errors } = await env.DB.prepare("SELECT id,kind,state,attempts,retry_at,error FROM jobs WHERE run_id=? AND error IS NOT NULL ORDER BY id LIMIT 100").bind(id).all();
      const metrics = await env.DB.prepare(`SELECT
        (SELECT count(*) FROM discoveries WHERE run_id=?1) AS discoveries,
        (SELECT count(*) FROM asset_observations WHERE run_id=?1) AS assets,
        (SELECT count(*) FROM records r JOIN asset_observations o ON o.asset_id=r.asset_id WHERE o.run_id=?1) AS records,
        (SELECT count(*) FROM records r JOIN asset_observations o ON o.asset_id=r.asset_id WHERE o.run_id=?1 AND r.issue IS NOT NULL) AS isolated,
        (SELECT count(DISTINCT rs.resource_id) FROM resource_sources rs JOIN records r ON r.id=rs.record_id
          JOIN asset_observations o ON o.asset_id=r.asset_id WHERE o.run_id=?1) AS resources,
        (SELECT count(*) FROM resource_sources rs JOIN records r ON r.id=rs.record_id
          JOIN asset_observations o ON o.asset_id=r.asset_id WHERE o.run_id=?1) AS resource_observations`).bind(id).first();
      const active = jobs.some((job) => ["retry", "pending"].includes(job.state));
      const failed = jobs.some((job) => job.state === "failed");
      const done = jobs.some((job) => job.state === "done");
      const status = active ? "in_progress" : failed ? (done ? "partial" : "failed") : "complete";
      return response({ ...run, status, config: JSON.parse(run.config), jobs, errors, metrics });
    }
  }
  throw new ApiError(404, "not_found");
}

export default {
  async fetch(request: Request, env: Env) {
    try { return await dispatch(request, env); }
    catch (error) {
      if (error instanceof ApiError) return response({ error: error.code }, error.status);
      console.error("LinkMining storage operation failed", error instanceof Error ? error.name : "unknown");
      return response({ error: "storage_failure" }, 503);
    }
  },
};
