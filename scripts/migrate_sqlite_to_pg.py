#!/usr/bin/env python3
"""将现有观市 SQLite 数据库（personal.sqlite3 / research.sqlite3）与 llm_providers.json 幂等迁移至 PostgreSQL。"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auth_service
import action_center
import briefings
import plan_reminders
import personal_records
import db_backend
import llm_provider
import research_history
import workbench_v2

# 按外键依赖顺序排列，确保迁移无约束冲突。
PUBLIC_SHARED_TABLES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("archives", ("day", "mode", "strategy", "created", "fingerprint", "verified", "origin", "snapshot", "compact", "report"), "day"),
    ("attempts", ("id", "day", "at", "status", "message"), "id"),
    ("holdouts", ("id", "starts", "ends", "registered", "fingerprint"), "id"),
    ("fundamentals", ("code", "day", "fetched", "result"), "code, day"),
    ("strategy_settings", ("id", "budget"), "id"),
    ("research_experiments", ("id", "asof", "horizon", "model_name", "created", "result"), "id"),
    ("list_versions", ("name", "starts", "members"), "name, starts"),
    ("trading_calendar", ("day", "is_open", "source", "updated_at"), "day"),
    ("runtime_state", ("id", "stage", "day", "status", "message", "next_retry_at", "updated_at"), "id"),
    ("selection_observations", ("day", "version", "recorded_at", "revision", "ranking"), "day, version"),
    ("industry_classifications", ("code", "standard", "industry", "effective_date", "observed_at", "source"), "code, standard, effective_date"),
    ("pending_backfill_days", ("day", "discovered_at", "last_error", "updated_at"), "day"),
    ("challengers", ("through", "dataset_sha256", "artifact"), "through"),
    ("pool_archives", ("id", "name", "day", "stock_count", "members_sha256", "created_at", "payload"), "id"),
    ("ledger_days", ("day", "prev_day", "forward", "consecutive", "recorded_at"), "day"),
    ("auto_ledgers", ("horizon", "cash_cents", "peak_equity_cents", "max_drawdown", "has_equity_marks", "gap_tainted"), "horizon"),
    ("auto_periods", ("id", "horizon", "signal_date", "status", "start_equity_cents", "end_equity_cents", "exit_date"), "id"),
    ("auto_lots", ("id", "horizon", "period_id", "code", "name", "acquired_date", "quantity", "held_sessions", "last_date", "last_close_cents", "last_adj_factor"), "id"),
    ("auto_orders", ("id", "horizon", "period_id", "submitted_date", "code", "name", "side", "quantity", "status", "settled_date", "fill_price_cents", "fee_cents", "message"), "id"),
    ("auto_sizing", ("order_id", "budget_cents", "signal_price_cents"), "order_id"),
    ("auto_records", ("id", "horizon", "day", "detail"), "id"),
)

PERSONAL_TABLES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("subscriptions", ("name",), "name"),
    ("watchlist", ("code", "name", "added_date", "horizon", "reason"), "code"),
    ("decision_notes", ("id", "report_date", "code", "name", "horizon", "stance", "reason_tag", "note", "report_sha256", "is_retrospective", "created_at", "reviewed_at"), "id"),
    ("ledger_days", ("day", "prev_day", "forward", "consecutive", "recorded_at"), "day"),
    ("manual_account", ("id", "cash_cents", "position_cap_pct"), "id"),
    ("manual_lots", ("id", "code", "name", "acquired_date", "quantity", "cost_cents", "last_date", "last_close_cents", "last_adj_factor", "ex_rights_tainted"), "id"),
    ("manual_orders", ("id", "submitted_date", "submitted_at", "code", "name", "side", "quantity", "reserved_cents", "status", "settled_date", "fill_price_cents", "fee_cents", "message"), "id"),
    ("corporate_actions", ("id", "code", "announce_date", "record_date", "ex_date", "pay_date", "cash_per_10_cents", "bonus_per_10", "transfer_per_10", "tax_cents", "source_note", "created_at"), "id"),
    ("ledger_events", ("id", "action_id", "lot_id", "code", "ex_date", "pay_date", "old_quantity", "added_shares", "gross_dividend_cents", "tax_cents", "cash_settled", "created_at"), "id"),
    ("manual_lot_breaks", ("lot_id", "break_date", "resolved_action_id"), "lot_id, break_date"),
    ("dividend_settlements", ("action_id", "code", "ex_date", "pay_date", "gross_dividend_cents", "tax_cents", "settled_gross_cents", "deducted_tax_cents", "cash_settled", "updated_at"), "action_id"),
    # Workbench 2.0/2.2 个人模拟账户、自选、计划、条件单、候选快照及自动量化策略舱表（按外键顺序）。
    ("v2_account", ("id", "initial_cash", "cash", "seeded_watchlist", "created_at", "updated_at", "fill_sequence"), "id"),
    ("v2_watchlist", ("code", "name", "note", "added_price", "added_at", "sort_order"), "code"),
    ("v2_positions", ("code", "name", "quantity", "locked_today_qty", "locked_date", "corp_baseline_date", "avg_cost", "cost_basis_cents", "last_price", "last_price_date", "updated_at"), "code"),
    ("v2_position_events", ("account_sequence", "code", "name", "operation", "trade_date", "occurred_at", "quantity_before", "quantity_after", "sellable_before", "sellable_after", "cost_before_cents", "cost_after_cents", "cost_source", "before_basis_date", "cash_delta_cents", "capital_delta_cents", "cash_after_cents", "capital_after_cents"), "account_sequence, code"),
    ("v2_orders", ("id", "code", "name", "side", "order_type", "limit_price", "quantity", "frozen_cash", "status", "filled_price", "filled_amount", "fee", "realized_pnl", "submitted_at", "submitted_trade_date", "filled_trade_date", "filled_at", "fill_sequence", "corp_basis_date", "before_basis_date", "source_snapshot_id", "settled_at", "note"), "id"),
    ("v2_equity_curve", ("day", "total_assets", "cash", "market_value", "nav", "benchmark_close", "benchmark_nav", "updated_at"), "day"),
    ("v2_trade_plans", ("id", "plan_date", "target_date", "price_basis_date", "source_snapshot_id", "code", "name", "direction", "trigger_price", "stop_price", "quantity", "rationale", "linked_order_id", "outcome_status", "outcome_note", "verification_json", "created_at"), "id"),
    ("v2_ai_cache", ("cache_key", "trade_date", "model", "source", "content", "created_at"), "cache_key"),
    ("v2_conditional_orders", ("id", "code", "name", "side", "cond_type", "oco_group_id", "parent_order_id", "source_snapshot_id", "trigger_price", "trail_pct", "extreme_price", "last_ratchet_date", "attached_stop_price", "order_price_mode", "quantity", "linked_plan_id", "triggered_order_id", "status", "expire_date", "note", "trigger_note", "created_at", "updated_at"), "id"),
    ("v2_corp_actions_applied", getattr(workbench_v2, "CORP_ACTIONS_APPLIED_COLUMNS", (
        "scope_key", "code", "name", "ex_date", "bonus_per_10", "cash_per_10", "pre_qty", "post_qty",
        "cash_credited", "plan_text", "applied_at", "record_date", "pay_date", "entitled_qty",
        "cash_confirmation_source", "cash_confirmed_at", "cash_posted_at", "cash_fill_sequence",
        "cash_cost_reduction_cents", "share_listing_date", "share_record_date", "bonus_entitled_qty",
        "bonus_status", "bonus_posted_at", "bonus_cost_basis", "bonus_highest_price", "bonus_stop_price",
        "bonus_opened_date",
    )), "scope_key, code, ex_date"),
    ("v2_alert_settings", ("id", "enabled", "channel_type", "webhook_url", "secret_token", "notify_order_fill", "notify_cond_trigger", "notify_price_alert", "notify_stop_warning", "notify_quant_rebalance", "updated_at"), "id"),
    ("v2_alert_logs", ("id", "dedup_key", "category", "title", "body", "status", "error_msg", "created_at", "target_hash", "event_key", "attempts", "attempted_at", "lease_until", "next_attempt_at", "expires_at", "attempt_history", "read_at", "handled_at"), "id"),
    ("v2_job_health", ("job", "checked_at", "status", "requested", "valid", "missing", "consecutive_misses", "last_success_at", "reason"), "job"),
    ("v2_price_alerts", ("id", "code", "name", "rule_type", "threshold", "corp_adjusted_date", "note", "status", "triggered_value", "evidence_json", "triggered_at", "created_at", "updated_at"), "id"),
    ("v2_candidate_snapshots", ("id", "snapshot_date", "code", "name", "industry", "pool", "mode", "rule_version", "rank_num", "total_score", "dimensions_json", "rating", "rating_label", "signal_close", "pct_change", "entry_low", "entry_high", "stop_loss_price", "resistance_price", "min_lot", "min_lot_cost", "reference_budget", "affordable_flag", "entry_reason", "invalidation_rule", "risk_flags_json", "provenance", "stance", "stance_note", "created_at", "updated_at"), "id"),
    ("v2_candidate_runs", ("snapshot_date", "mode", "pool", "provenance", "status", "item_count", "universe_source", "coverage_note", "error_message", "recorded_at", "updated_at", "risk_history_json"), "snapshot_date, mode"),
    ("v2_quant_bots", ("id", "name", "strategy_id", "status", "pool", "initial_cash", "cash", "params_json", "started_date", "last_run_date", "last_rebalance_date", "last_synced_at", "regime_state", "regime_note", "realized_pnl", "peak_equity", "max_drawdown_pct", "total_trades", "win_trades", "closed_trades", "created_at", "execution_version", "predecessor_id", "archived_at", "force_rebalance_date"), "id"),
    ("v2_quant_positions", ("bot_id", "code", "name", "quantity", "avg_cost", "opened_date", "last_buy_date", "highest_price", "stop_price", "entry_reason"), "bot_id, code"),
    ("v2_quant_orders", ("id", "bot_id", "trade_date", "signal_date", "code", "name", "side", "quantity", "exec_price", "amount", "fee", "status", "realized_pnl", "reason", "created_at"), "id"),
    ("v2_quant_signals", ("id", "bot_id", "version", "signal_date", "available_at", "target_date", "code", "name", "side", "seq", "rank_num", "weight", "params_json", "reason", "status", "decision", "order_id", "budget_fen", "evidence_json", "processed_at"), "id"),
    ("v2_quant_nav", ("bot_id", "day", "equity", "cash", "market_value", "return_pct", "benchmark_close", "benchmark_return_pct", "position_count", "regime_note"), "bot_id, day"),
    *((table, columns, module.KEYS[table]) for module in (action_center, plan_reminders, briefings, personal_records)
      for table, columns in module.TABLES.items()),
)

RESEARCH_TABLES: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("build_state", ("id", "pid", "status", "error", "revision"), "id"),
    ("extension", ("id", "pid", "target", "status", "error"), "id"),
    ("quality", ("id", "revision", "slots", "priced", "amount", "turnover", "pe", "pb", "missing_etf"), "id"),
    ("span", ("start", "end", "warmup_start"), None),
    ("calendar", ("date", "previous", "week"), "date"),
    ("weeks", ("week", "anchor", "stamp"), "week"),
    ("members", ("stamp", "code", "name"), "stamp, code"),
    ("zz500_weeks", ("week", "anchor", "stamp"), "week"),
    ("zz500_members", ("stamp", "code", "name"), "stamp, code"),
    ("symbols", ("code", "done"), "code"),
    ("securities", ("code", "name", "ipo_date", "out_date", "security_type", "status"), "code"),
    ("gap_notes", ("date", "code", "name", "reason", "evidence"), "date, code"),
    ("revision_notes", ("id", "detected_at", "date", "code", "kind", "old_value", "new_value", "source"), "id"),
    ("industries", research_history.INDUSTRY_COLUMNS, "code, effective_date"),
    ("financials", research_history.FINANCIAL_COLUMNS, "code, stat_date, pub_date"),
    ("enrichment_state", research_history.ENRICHMENT_STATE_COLUMNS, "code, scope"),
)

UPSERT_SEED_TABLES = frozenset({"auto_ledgers", "manual_account", "v2_account", "v2_alert_settings", "strategy_settings", "runtime_state", "build_state", "extension", "quality"})

V2_ACCOUNT_TABLES = (
    "v2_account", "v2_positions", "v2_position_events", "v2_orders", "v2_equity_curve",
    "v2_trade_plans", "v2_conditional_orders", "v2_plan_reminders",
)

SERIAL_TABLES: dict[str, tuple[str, ...]] = {
    "public": ("attempts", "holdouts", "pool_archives", "auto_periods", "auto_lots", "auto_orders", "auto_records"),
    "personal": ("decision_notes", "manual_lots", "manual_orders", "corporate_actions", "ledger_events", "v2_orders", "v2_trade_plans", "v2_conditional_orders", "v2_alert_logs", "v2_price_alerts", "v2_candidate_snapshots", "v2_quant_bots", "v2_quant_orders", "v2_quant_signals"),
    "research": ("revision_notes",),
}


def _quote_col(col: str) -> str:
    return f'"{col}"' if col == "end" else col


def _sqlite_has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _quant_id_map(dst, schema: str, table: str, columns: tuple[str, ...], rows: list[list]) -> dict[int, int]:
    # 已有舱可能和源舱同号。重跑时按创建信息识别已迁入的舱，不依赖会变化的现金和状态。
    keys = {
        "v2_quant_bots": ("name", "strategy_id", "pool", "initial_cash", "params_json", "started_date",
                          "created_at", "execution_version"),
        "v2_quant_orders": columns[1:],
        "v2_quant_signals": ("bot_id", "signal_date", "version", "code", "side", "seq"),
    }[table]
    fields = [c for c in keys if c in columns]
    indexes = [columns.index(c) for c in fields]
    source = {r[0]: tuple(r[i] for i in indexes) for r in rows}
    dst.execute(f"LOCK TABLE {schema}.{table} IN SHARE ROW EXCLUSIVE MODE")
    select_cols = ", ".join(("id", *fields))
    existing = {r[0]: tuple(r[1:]) for r in dst.execute(
        f"SELECT {select_cols} FROM {schema}.{table} ORDER BY id DESC"
    )}
    # 先匹配目标中已有同业务键记录（同号优先，再复用异号），剩余新记录才尝试保留原号或分配新号。
    mapping = {i: i for i, key in source.items() if i in existing and existing[i] == key}
    available: dict[tuple, list[int]] = {}
    for i, key in existing.items():
        if i not in mapping:
            available.setdefault(key, []).append(i)
    used = set(existing)
    next_id = max(max(source), max(existing, default=0)) + 1
    for i in sorted(source.keys() - mapping.keys()):
        matches = available.get(source[i])
        if matches:
            mapping[i] = matches.pop()
        elif i not in used:
            mapping[i] = i
            used.add(i)
        else:
            mapping[i] = next_id
            used.add(next_id)
            next_id += 1
    return mapping


def _remap_quant_rows(dst, schema, table, columns, rows, quant_ids):
    def remap(field, parent):
        if field not in columns:
            return
        idx = columns.index(field)
        ids = quant_ids.get(parent, {})
        for row in rows:
            old_id = row[idx]
            if old_id is not None:
                if old_id not in ids:
                    raise ValueError(f"{table}.{field}={old_id} 缺少对应的源记录 {parent}")
                row[idx] = ids[old_id]

    # 先换算外键，再按目标舱识别订单和信号。前身舱需要本表的完整映射。
    remap("bot_id", "v2_quant_bots")
    remap("order_id", "v2_quant_orders")
    if "id" in columns:
        quant_ids[table] = _quant_id_map(dst, schema, table, columns, rows)
        remap("id", table)
        remap("predecessor_id", table)


def _copy_table(
    src: sqlite3.Connection,
    dst: db_backend.PgConnection,
    *,
    schema: str,
    table: str,
    columns: tuple[str, ...],
    conflict_cols: str | None,
    quant_ids: dict[str, dict[int, int]] | None = None,
    preserve_manual_actions: bool = False,
) -> int:
    if not _sqlite_has_table(src, table):
        return 0
    src_cols = {str(r[1]) for r in src.execute(f"PRAGMA table_info({table})").fetchall()}
    eff_cols = tuple(c for c in columns if c in src_cols)
    if not eff_cols:
        return 0
    col_sql = ", ".join(_quote_col(c) for c in eff_cols)
    select = f"SELECT {col_sql} FROM {table}"
    if quant_ids is not None and table == "v2_corp_actions_applied":
        # 手动账本与自动舱共用权益表：始终按舱号映射重映射 bot:*，仅在保留目标手动账本时跳过非 bot:* 记录。
        bot_id_map = quant_ids.get("v2_quant_bots", {})
        query = select + " WHERE scope_key LIKE 'bot:%'" if preserve_manual_actions else select
        rows = []
        for scope, *values in src.execute(query):
            if isinstance(scope, str) and scope.startswith("bot:"):
                raw_id = scope.removeprefix("bot:")
                old_id = int(raw_id) if raw_id.isdigit() else None
                if old_id is not None and scope == f"bot:{old_id}" and old_id in bot_id_map:
                    rows.append((f"bot:{bot_id_map[old_id]}", *values))
                elif not preserve_manual_actions and not bot_id_map:
                    # 源库无 v2_quant_bots 行时（如单表迁移测试）保留原 scope_key。
                    rows.append((scope, *values))
                else:
                    raise ValueError(f"权益记录缺少对应的源自动舱：{scope}")
            else:
                rows.append((scope, *values))
    elif quant_ids is not None and table.startswith("v2_quant_"):
        rows = [list(r) for r in src.execute(select)]
        if rows:
            _remap_quant_rows(dst, schema, table, eff_cols, rows, quant_ids)
    else:
        rows = [tuple(r) for r in src.execute(select)]
    if not rows:
        return 0

    placeholders = ", ".join("?" for _ in eff_cols)
    if conflict_cols is None:
        sql = f"INSERT INTO {schema}.{table}({col_sql}) VALUES({placeholders})"
    elif table in UPSERT_SEED_TABLES:
        pk_set = {c.strip() for c in conflict_cols.split(",")}
        updates = ", ".join(f"{_quote_col(c)} = excluded.{_quote_col(c)}" for c in eff_cols if c not in pk_set)
        sql = f"INSERT INTO {schema}.{table}({col_sql}) VALUES({placeholders}) ON CONFLICT({conflict_cols}) DO UPDATE SET {updates}"
    else:
        # 不指定目标列以同时覆盖主键与全部二级 UNIQUE 约束，避免跨库重跑触发唯一键异常。
        sql = f"INSERT INTO {schema}.{table}({col_sql}) VALUES({placeholders}) ON CONFLICT DO NOTHING"

    dst.executemany(sql, rows)
    return len(rows)


def _check_copied_row_count(
    schema: str,
    table: str,
    *,
    before_count: int,
    source_count: int,
    after_count: int,
    allow_conflict_skip: bool,
) -> None:
    if after_count < before_count:
        raise RuntimeError(f"表 {schema}.{table} 迁移后行数异常回退：{after_count} < {before_count}")
    if after_count >= source_count:
        return
    if allow_conflict_skip and before_count > 0 and after_count > 0:
        return
    raise RuntimeError(f"表 {schema}.{table} 迁移行数不足：{after_count} < {source_count}")


def _reset_sequence(dst: db_backend.PgConnection, schema: str, table: str) -> None:
    max_id = dst.execute(f"SELECT MAX(id) FROM {schema}.{table}").fetchone()[0]
    if max_id is None:
        dst.execute(f"SELECT setval(pg_get_serial_sequence('{schema}.{table}', 'id'), 1, false)")
    else:
        dst.execute(f"SELECT setval(pg_get_serial_sequence('{schema}.{table}', 'id'), ?, true)", (int(max_id),))


def migrate(
    pg_target: str,
    *,
    personal_db: Path | None = None,
    research_db: Path | None = None,
    llm_config: Path | None = None,
    admin_email: str | None = None,
    admin_password: str | None = None,
    admin_name: str = "管理员",
    update_admin_password: bool = False,
    replace_research: bool = False,
) -> dict:
    """将本地 SQLite 与模型配置迁入 PostgreSQL 并逐项校验行数与研究库版本一致性。"""
    report: dict = {"public": {}, "user_schema": None, "personal": {}, "research": {}, "llm_migrated": False}

    with closing(db_backend.connect(pg_target)) as pg:
        db_backend.init_pg_core(pg)
        auth_service.ensure_auth_schema(pg)

        target_schema = "public"
        if admin_email:
            if not admin_password:
                raise ValueError("创建或校验管理员账户时请通过 GUANSHI_BOOTSTRAP_ADMIN_PASSWORD 或 --password-stdin 提供密码")
            admin_user = auth_service.ensure_admin_user(
                pg,
                email=admin_email,
                password=admin_password,
                display_name=admin_name,
                update_password=update_admin_password,
            )
            target_schema = str(admin_user["schema_name"])
            report["admin_user"] = {"id": admin_user["id"], "email": admin_user["email"], "schema_name": target_schema}
        else:
            first_admin = pg.execute("SELECT schema_name FROM public.auth_users ORDER BY id ASC LIMIT 1").fetchone()
            if first_admin is not None and first_admin[0]:
                target_schema = str(first_admin[0])
        report["user_schema"] = target_schema

        if personal_db is not None and personal_db.is_file():
            with closing(sqlite3.connect(personal_db.as_uri() + "?mode=ro", uri=True)) as src:
                with db_backend.transaction(pg):
                    for table, cols, conflict in PUBLIC_SHARED_TABLES:
                        before_count = int(pg.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0])
                        count = _copy_table(src, pg, schema="public", table=table, columns=cols, conflict_cols=conflict)
                        pg_count = int(pg.execute(f"SELECT COUNT(*) FROM public.{table}").fetchone()[0])
                        _check_copied_row_count(
                            "public",
                            table,
                            before_count=before_count,
                            source_count=count,
                            after_count=pg_count,
                            allow_conflict_skip=(conflict is not None and table not in UPSERT_SEED_TABLES),
                        )
                        report["public"][table] = pg_count
                    for seq_table in SERIAL_TABLES["public"]:
                        _reset_sequence(pg, "public", seq_table)

                    preserved_tables: tuple[str, ...] = ()
                    if _sqlite_has_table(src, "v2_account") and src.execute("SELECT 1 FROM v2_account WHERE id = 1").fetchone():
                        # 首次迁入和撮合使用同一账户边界，连尚未初始化的账户也要串行。
                        pg.execute(f"LOCK TABLE {target_schema}.v2_account IN EXCLUSIVE MODE")
                        existing = pg.execute(f"""
                            SELECT 1 FROM {target_schema}.v2_account
                            WHERE id = 1 AND (
                                created_at <> updated_at OR cash <> initial_cash OR fill_sequence <> 0
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_orders)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_positions)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_position_events)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_equity_curve)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_trade_plans)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_conditional_orders)
                                OR EXISTS (SELECT 1 FROM {target_schema}.v2_plan_reminders)
                                OR EXISTS (
                                    SELECT 1 FROM {target_schema}.v2_corp_actions_applied
                                    WHERE scope_key IN ('manual', 'manual_cond') OR scope_key LIKE 'manual:topup:%'
                                )
                            )
                        """).fetchone()
                        # 现金、库存、成交、计划、提醒与入账记录来自同一份快照，整组保留已使用的目标账本。
                        if existing is not None:
                            preserved_tables = V2_ACCOUNT_TABLES
                            report["v2_account_ledger"] = "target_preserved"

                    # 目标即便未动手动账本也可能已存在自动舱，始终启用舱号重映射并延后迁移混合权益表。
                    quant_ids: dict[str, dict[int, int]] = {}
                    personal_tables = sorted(PERSONAL_TABLES, key=lambda spec: spec[0] == "v2_corp_actions_applied")
                    for table, cols, conflict in personal_tables:
                        before_count = int(pg.execute(f"SELECT COUNT(*) FROM {target_schema}.{table}").fetchone()[0])
                        count = 0
                        if table not in preserved_tables:
                            count = _copy_table(src, pg, schema=target_schema, table=table, columns=cols,
                                                conflict_cols=conflict, quant_ids=quant_ids,
                                                preserve_manual_actions=bool(preserved_tables))
                        pg_count = int(pg.execute(f"SELECT COUNT(*) FROM {target_schema}.{table}").fetchone()[0])
                        _check_copied_row_count(
                            target_schema,
                            table,
                            before_count=before_count,
                            source_count=count,
                            after_count=pg_count,
                            allow_conflict_skip=(conflict is not None and table not in UPSERT_SEED_TABLES),
                        )
                        report["personal"][table] = pg_count
                    for seq_table in SERIAL_TABLES["personal"]:
                        if seq_table not in preserved_tables:
                            _reset_sequence(pg, target_schema, seq_table)

        if llm_config is not None and llm_config.is_file():
            active_id, providers = llm_provider._load_raw_store(llm_config)
            if providers or active_id is not None:
                llm_provider._save_raw_store(llm_provider.PgConfigStore(pg.dsn), active_id, providers)
                report["llm_migrated"] = True
                report["llm_provider_count"] = len(providers)
                report["llm_active_id"] = active_id

        if research_db is not None and research_db.is_file():
            db_backend.init_pg_research(pg)
            sync_mode = "atomic_replace"
            sync_res: dict | None = None
            if not replace_research:
                ro_uri = research_db.expanduser().resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(ro_uri, uri=True, timeout=30)) as rsrc:
                    rsrc.row_factory = sqlite3.Row
                    rsrc.execute("BEGIN")
                    try:
                        src_cov = research_history.coverage(rsrc)
                    finally:
                        rsrc.rollback()
                if src_cov.get("status") != "ready":
                    raise ValueError("源 SQLite 研究库尚未就绪，拒绝迁移至 PostgreSQL")
                dst_span = int(pg.execute("SELECT COUNT(*) FROM research.span").fetchone()[0])
                dst_bars = int(pg.execute("SELECT COUNT(*) FROM research.bars").fetchone()[0])
                if dst_span > 0 or dst_bars > 0:
                    with closing(research_history.open_research(pg_target)) as pg_res:
                        dst_cov = research_history.coverage(pg_res)
                        if (
                            dst_cov.get("status") == "ready"
                            and dst_cov.get("revision") == src_cov.get("revision")
                            and dst_cov.get("rows") == src_cov.get("rows")
                        ):
                            try:
                                verified = research_history._verify_research_sync(pg_res, src_cov)
                            except RuntimeError:
                                verified = None
                            if verified is not None:
                                sync_mode = "already_synced"
                                sync_res = {
                                    "status": verified["status"],
                                    "start": verified.get("start"),
                                    "end": verified.get("end"),
                                    "rows": verified.get("rows"),
                                    "revision": verified.get("revision"),
                                    "core_etfs_ready": verified.get("core_etfs_ready"),
                                    "industry_symbols": verified.get("industry_symbols"),
                                    "financial_symbols": verified.get("financial_symbols"),
                                    "financial_rows": verified.get("financial_rows"),
                                    "has_zz500": verified.get("has_zz500"),
                                    "zz500_weeks_done": verified.get("zz500_weeks_done"),
                                }
            if sync_res is None:
                # 首次空库迁移、版本变更或目标校验不一致时均走咨询锁 + 单事务原子替换与指纹核验。
                sync_res = research_history.sync_sqlite_research_to_pg(research_db, pg_target)
            report["research_coverage"] = sync_res
            report["research_sync_mode"] = sync_mode
            report["research"]["bars"] = int(pg.execute("SELECT COUNT(*) FROM research.bars").fetchone()[0])
            for table, _cols, _conflict in RESEARCH_TABLES:
                report["research"][table] = int(pg.execute(f"SELECT COUNT(*) FROM research.{table}").fetchone()[0])

    report["migrated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="将观市 SQLite 归档、三年研究库与模型配置迁移至 PostgreSQL")
    parser.add_argument("--sqlite-dir", type=Path, help="包含 personal.sqlite3 / research.sqlite3 / llm_providers.json 的目录")
    parser.add_argument("--personal-db", type=Path)
    parser.add_argument("--research-db", type=Path)
    parser.add_argument("--llm-config", type=Path)
    parser.add_argument("--admin-email", help="初始化首位管理员邮箱（绑定 user_1 继承既有数据）")
    parser.add_argument("--admin-name", default="管理员")
    parser.add_argument("--password-stdin", action="store_true", help="从标准输入读取管理员密码（避免出现在命令行历史）")
    parser.add_argument("--update-admin-password", action="store_true", help="若管理员已存在则同步更新其密码")
    parser.add_argument("--replace-research", action="store_true", help="单事务原子替换 PostgreSQL research.* 并核对版本指纹")
    args = parser.parse_args()

    personal = args.personal_db if args.personal_db is not None else (args.sqlite_dir / "personal.sqlite3" if args.sqlite_dir is not None else None)
    research = args.research_db if args.research_db is not None else (args.sqlite_dir / "research.sqlite3" if args.sqlite_dir is not None else None)
    llm_cfg = args.llm_config if args.llm_config is not None else (args.sqlite_dir / "llm_providers.json" if args.sqlite_dir is not None else None)

    admin_pwd = None
    if args.password_stdin:
        admin_pwd = sys.stdin.read().rstrip("\r\n")
    elif os.environ.get("GUANSHI_BOOTSTRAP_ADMIN_PASSWORD"):
        admin_pwd = os.environ["GUANSHI_BOOTSTRAP_ADMIN_PASSWORD"]

    result = migrate(
        db_backend.POSTGRES_SENTINEL,
        personal_db=personal,
        research_db=research,
        llm_config=llm_cfg,
        admin_email=args.admin_email,
        admin_password=admin_pwd,
        admin_name=args.admin_name,
        update_admin_password=args.update_admin_password,
        replace_research=args.replace_research,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
