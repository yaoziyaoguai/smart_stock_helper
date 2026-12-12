"""按工作空间和任务保留最近一轮健康状态，时间均为上海时间。"""
import db_backend


JOBS = ('patrol', 'freeze', 'strategy', 'daily')


def record(db, job: str, checked_at: str, requested: int, valid: int, reason: str = '') -> None:
    if job not in JOBS or not 0 <= valid <= requested:
        raise ValueError('任务类型或巡检计数无效')
    missing = requested - valid
    if not requested:
        status = 'idle'
    elif not valid:
        status = 'failed'
    elif missing:
        status = 'partial'
    else:
        status = 'ok'
    # 并发工作线程不重复累计同一轮漏查；迟到的旧轮次不能覆盖最新结果。
    prefix = f'{db.current_schema}.' if db_backend.is_postgres_conn(db) else ''
    with db_backend.transaction(db):
        db.execute(f"""
            INSERT INTO {prefix}v2_job_health(job, checked_at, status, requested, valid, missing,
                                              consecutive_misses, last_success_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job) DO UPDATE SET
                checked_at=excluded.checked_at, status=excluded.status,
                requested=excluded.requested, valid=excluded.valid, missing=excluded.missing,
                consecutive_misses=CASE
                    WHEN excluded.status='ok' THEN 0
                    WHEN excluded.status='idle' THEN v2_job_health.consecutive_misses
                    ELSE v2_job_health.consecutive_misses + 1 END,
                last_success_at=COALESCE(excluded.last_success_at, v2_job_health.last_success_at),
                reason=excluded.reason
            WHERE excluded.checked_at > v2_job_health.checked_at
               OR (excluded.checked_at = v2_job_health.checked_at AND excluded.status='ok'
                   AND v2_job_health.status <> 'ok')
        """, (job, checked_at, status, requested, valid, missing, int(missing > 0),
              checked_at if status == 'ok' else None, reason))


def read(db) -> dict:
    jobs = dict.fromkeys(JOBS)
    # 未升级的独立空间不能经 search_path 读到 public 的个人巡检结果。
    if db_backend.has_table(db, 'v2_job_health', current_schema_only=True):
        for row in db.execute('SELECT * FROM v2_job_health'):
            jobs[row['job']] = dict(row)
    delivery = dict(unknown=0, sending=0, failed=0)
    if db_backend.has_table(db, 'v2_alert_logs', current_schema_only=True):
        for state, count in db.execute("""SELECT status, COUNT(*) FROM v2_alert_logs
                                          WHERE status IN ('unknown','sending','failed') GROUP BY status"""):
            delivery[state] = count
    return {'jobs': jobs, 'delivery': delivery}
