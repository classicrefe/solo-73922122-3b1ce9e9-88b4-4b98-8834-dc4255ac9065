"""纸本展品解说场亮灯计划服务。

展务流程：
1. 登记各件纸本展品当天光照额度（POST /exhibits）；
2. 登记当天最多 18 场解说安排（POST /sessions），每场含顺序、是否必开灯、
   全程亮灯对每件展品的预计用量；系统自动排计划：必开场排足，再选出各件
   额度内可开灯的最多可选场；
3. 登记亮过的场次（POST /lighting-records，不带 amounts）→ 按预计用量记账，
   该场移出计划，并在同一事务内重排；
4. 补录/更正实测（POST /lighting-records，带 amounts）→ 同场最新读数替换
   原扣量，同事务重排；连续更正同一件展品、且待排场次与其他展品余量未变时，
   首次求解后复用断点表缓存，后续更正只按新余量查表、不再搜索场次组合；
5. 若已用量 + 剩余必开场预计用量超额：照常记账，撤下旧计划并指出超额展品。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query

from .db import connect, init_db, tx
from .planner import (
    EPS,
    BreakpointTable,
    CacheKey,
    PlanCache,
    build_breakpoint_table,
    cache_fingerprint,
    select_optional_sessions,
)
from .schemas import (
    ExhibitIn,
    ExhibitStatus,
    LightingRecordIn,
    PlanItem,
    PlanOut,
    PlanResult,
    SessionIn,
    SessionOut,
)

MAX_SESSIONS_PER_DAY = 18
DB_PATH = os.environ.get("APP_DB", "./data/exhibition.db")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return date.today().isoformat()


# ---------------------------------------------------------------- 数据读取

def _load_exhibits(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM exhibits ORDER BY code").fetchall()
    return {r["code"]: r for r in rows}


def _usage(conn: sqlite3.Connection, day: str) -> dict[str, float]:
    """当天已用量 = 各场 active 亮灯记录之和。"""
    rows = conn.execute(
        """
        SELECT ra.exhibit_code AS code, COALESCE(SUM(ra.amount), 0) AS total
        FROM lighting_records lr
        JOIN record_amounts ra ON ra.record_id = lr.id
        WHERE lr.day = ? AND lr.active = 1
        GROUP BY ra.exhibit_code
        """,
        (day,),
    ).fetchall()
    return {r["code"]: float(r["total"]) for r in rows}


def _load_sessions(conn: sqlite3.Connection, day: str) -> list[dict]:
    sessions = conn.execute(
        "SELECT * FROM sessions WHERE day = ? ORDER BY seq", (day,)
    ).fetchall()
    est_rows = conn.execute(
        "SELECT * FROM session_estimates WHERE day = ?", (day,)
    ).fetchall()
    estimates: dict[str, dict[str, float]] = {}
    for r in est_rows:
        estimates.setdefault(r["session_code"], {})[r["exhibit_code"]] = float(r["amount"])
    return [
        {
            "code": s["code"],
            "seq": s["seq"],
            "mandatory": bool(s["mandatory"]),
            "estimates": estimates.get(s["code"], {}),
        }
        for s in sessions
    ]


def _completed_codes(conn: sqlite3.Connection, day: str) -> set[str]:
    rows = conn.execute(
        "SELECT session_code FROM lighting_records WHERE day = ? AND active = 1",
        (day,),
    ).fetchall()
    return {r["session_code"] for r in rows}


def _exhibit_status(
    exhibits: dict[str, sqlite3.Row],
    used: dict[str, float],
    committed: dict[str, float],
) -> list[ExhibitStatus]:
    out = []
    for code, ex in exhibits.items():
        u = used.get(code, 0.0)
        c = committed.get(code, 0.0)
        quota = float(ex["daily_quota"])
        out.append(
            ExhibitStatus(
                code=code,
                name=ex["name"],
                daily_quota=quota,
                used=round(u, 6),
                committed_mandatory=round(c, 6),
                remaining=round(quota - u, 6),
                over_quota=(u + c) > quota + EPS,
            )
        )
    return out


def _plan_out(conn: sqlite3.Connection, plan_row: sqlite3.Row) -> PlanOut:
    items = conn.execute(
        """
        SELECT pi.session_code, pi.kind, s.seq
        FROM plan_items pi JOIN sessions s
          ON s.day = ? AND s.code = pi.session_code
        WHERE pi.plan_id = ? ORDER BY s.seq
        """,
        (plan_row["day"], plan_row["id"]),
    ).fetchall()
    return PlanOut(
        id=plan_row["id"],
        day=plan_row["day"],
        status=plan_row["status"],
        reason=plan_row["reason"],
        items=[PlanItem(session_code=i["session_code"], seq=i["seq"], kind=i["kind"]) for i in items],
    )


def _active_plan(conn: sqlite3.Connection, day: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM plans WHERE day = ? AND status = 'active'", (day,)
    ).fetchone()


# ---------------------------------------------------------------- 重排

def _replan(
    conn: sqlite3.Connection,
    day: str,
    cache_view,
    changed: set[str] | None = None,
) -> PlanResult:
    """在事务内调用：按当前已用量重排当天计划；超额则撤下旧计划。

    changed：本次记账导致已用量发生变化的展品编码集合。恰好只有一件展品
    变化（典型的连续更正同一件展品实测）且待排场次、其他展品余量未变时，
    走 PlanCache 断点表查表，不再搜索场次组合；其余情形按原分支限界求解。
    """
    exhibits = _load_exhibits(conn)
    exhibit_codes = list(exhibits)
    quotas = {c: float(exhibits[c]["daily_quota"]) for c in exhibit_codes}
    used = _usage(conn, day)
    completed = _completed_codes(conn, day)
    remaining = [s for s in _load_sessions(conn, day) if s["code"] not in completed]
    mandatory = [s for s in remaining if s["mandatory"]]
    optional = [s for s in remaining if not s["mandatory"]]

    # 剩余必开场的预计占用
    committed: dict[str, float] = {}
    for s in mandatory:
        for code, amount in s["estimates"].items():
            committed[code] = committed.get(code, 0.0) + amount

    status_list = _exhibit_status(exhibits, used, committed)
    over = [st for st in status_list if st.over_quota]

    current = _active_plan(conn, day)
    if over:
        # 照常记账（调用方已写入记录），撤下旧计划并指出超额展品
        if current is not None:
            conn.execute(
                "UPDATE plans SET status = 'withdrawn', reason = ? WHERE id = ?",
                ("超额撤下: " + ",".join(st.code for st in over), current["id"]),
            )
        return PlanResult(plan_status="withdrawn", plan=None, over_quota_exhibits=over)

    caps = {
        c: quotas[c] - used.get(c, 0.0) - committed.get(c, 0.0)
        for c in exhibit_codes
    }
    variable = next(iter(changed)) if changed and len(changed) == 1 else None
    if variable is not None and variable in quotas:
        # 连续更正同一件展品：条件指纹覆盖待排场次、各件额度与其他展品已用量；
        # 命中即按该展品新余量查表，未命中则建表（一次枚举）并暂存于事务视图。
        fp = cache_fingerprint(day, variable, remaining, quotas, used)
        key = CacheKey(day=day, variable=variable, fingerprint=fp)

        def _build() -> BreakpointTable:
            return build_breakpoint_table(optional, exhibit_codes, variable, caps)

        table, _ = cache_view.get_or_build(key, _build)
        chosen = table.query(caps[variable])
    else:
        base = {c: used.get(c, 0.0) + committed.get(c, 0.0) for c in exhibit_codes}
        chosen = select_optional_sessions(optional, base, quotas)

    if current is not None:
        conn.execute(
            "UPDATE plans SET status = 'superseded', reason = 'replan' WHERE id = ?",
            (current["id"],),
        )
    cur = conn.execute(
        "INSERT INTO plans(day, status, reason, created_at) VALUES (?, 'active', NULL, ?)",
        (day, _now()),
    )
    plan_id = cur.lastrowid
    for s in mandatory:
        conn.execute(
            "INSERT INTO plan_items(plan_id, session_code, kind) VALUES (?, ?, 'mandatory')",
            (plan_id, s["code"]),
        )
    for code in chosen:
        conn.execute(
            "INSERT INTO plan_items(plan_id, session_code, kind) VALUES (?, ?, 'optional')",
            (plan_id, code),
        )
    plan_row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    return PlanResult(
        plan_status="active",
        plan=_plan_out(conn, plan_row),
        over_quota_exhibits=[],
    )


# ---------------------------------------------------------------- 应用工厂

def create_app(db_path: str = DB_PATH) -> FastAPI:
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    app = FastAPI(
        title="纸本展品解说场亮灯计划",
        version="1.0.0",
        description="登记光照额度与解说场次，自动排定可全程亮灯的场次；"
        "亮灯记账、实测补录/更正与重排在同一事务生效。",
    )
    app.state.db_path = db_path
    app.state.plan_cache = PlanCache()
    init_db(connect(db_path))

    def get_conn():
        conn = connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    DayParam = Query(default_factory=_today, description="业务日期，缺省为当天")

    # ------------------------------------------------------------ 展品

    @app.post("/exhibits", status_code=201, tags=["exhibits"])
    def create_exhibit(body: ExhibitIn, conn=Depends(get_conn)):
        """登记一件纸本展品当天光照额度。"""
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO exhibits(code, name, daily_quota) VALUES (?, ?, ?)",
                    (body.code, body.name, body.daily_quota),
                )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"展品 {body.code} 已存在")
        # 额度维度变化，所有业务日的旧断点表均失效
        app.state.plan_cache.clear()
        return {"code": body.code, "name": body.name, "daily_quota": body.daily_quota}

    @app.get("/exhibits", response_model=list[ExhibitStatus], tags=["exhibits"])
    def list_exhibits(day: str = DayParam, conn=Depends(get_conn)):
        """各展品当天额度、已用量与剩余额度。"""
        exhibits = _load_exhibits(conn)
        return _exhibit_status(exhibits, _usage(conn, day), {})

    # ------------------------------------------------------------ 场次

    @app.post("/sessions", status_code=201, tags=["sessions"])
    def create_sessions(body: list[SessionIn], day: str = DayParam, conn=Depends(get_conn)):
        """批量登记当天解说场次（累计不超过 18 场），登记后自动重排计划。"""
        exhibits = _load_exhibits(conn)
        if not body:
            raise HTTPException(400, "场次列表不能为空")
        codes = [s.code for s in body]
        seqs = [s.seq for s in body]
        if len(set(codes)) != len(codes):
            raise HTTPException(400, "场次编码重复")
        if len(set(seqs)) != len(seqs):
            raise HTTPException(400, "场次顺序重复")
        for s in body:
            unknown = set(s.estimates) - set(exhibits)
            if unknown:
                raise HTTPException(400, f"场次 {s.code} 引用了未登记的展品: {sorted(unknown)}")
            if any(v < 0 for v in s.estimates.values()):
                raise HTTPException(400, f"场次 {s.code} 预计用量不能为负")

        view = app.state.plan_cache.view()
        try:
            with tx(conn):
                existing = conn.execute(
                    "SELECT COUNT(*) AS n FROM sessions WHERE day = ?", (day,)
                ).fetchone()["n"]
                if existing + len(body) > MAX_SESSIONS_PER_DAY:
                    raise HTTPException(400, f"当天场次累计不得超过 {MAX_SESSIONS_PER_DAY} 场")
                try:
                    for s in body:
                        conn.execute(
                            "INSERT INTO sessions(day, code, seq, mandatory, created_at)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (day, s.code, s.seq, int(s.mandatory), _now()),
                        )
                        for ex_code, amount in s.estimates.items():
                            conn.execute(
                                "INSERT INTO session_estimates(day, session_code, exhibit_code, amount)"
                                " VALUES (?, ?, ?, ?)",
                                (day, s.code, ex_code, amount),
                            )
                except sqlite3.IntegrityError as e:
                    raise HTTPException(409, f"场次编码或顺序与已有场次冲突: {e}")
                result = _replan(conn, day, view)
            app.state.plan_cache.commit_view(view)
        except Exception:
            app.state.plan_cache.discard_view(view)
            raise
        # 待排场次变化，条件指纹随之改变，旧缓存表不会再被命中；新计划用新指纹建表
        return {"day": day, "created": len(body), "plan_result": result}

    @app.get("/sessions", response_model=list[SessionOut], tags=["sessions"])
    def list_sessions(day: str = DayParam, conn=Depends(get_conn)):
        """当天场次列表：状态（已完成/待排）及是否在当前计划内。"""
        sessions = _load_sessions(conn, day)
        completed = _completed_codes(conn, day)
        plan = _active_plan(conn, day)
        in_plan: dict[str, str] = {}
        if plan is not None:
            rows = conn.execute(
                "SELECT session_code, kind FROM plan_items WHERE plan_id = ?", (plan["id"],)
            ).fetchall()
            in_plan = {r["session_code"]: r["kind"] for r in rows}
        return [
            SessionOut(
                code=s["code"],
                seq=s["seq"],
                mandatory=s["mandatory"],
                estimates=s["estimates"],
                status="completed" if s["code"] in completed else "pending",
                in_plan=in_plan.get(s["code"]),
            )
            for s in sessions
        ]

    # ------------------------------------------------------------ 亮灯记录

    @app.post("/lighting-records", status_code=201, tags=["lighting"])
    def create_lighting_record(body: LightingRecordIn, day: str = DayParam, conn=Depends(get_conn)):
        """登记亮过的场次 / 补录、更正实测。

        - 不带 amounts：按该场预计用量记账（kind=estimated）；
        - 带 amounts：按实测读数记账（kind=actual）；
        - 同一场再次登记时，最新读数替换原扣量（旧记录留痕但不再计入）。
        记账与重排在同一事务提交；若已用量加剩余必开场预计用量超额，
        照常记账，撤下旧计划并返回超额展品。
        """
        if body.amounts is not None and any(v < 0 for v in body.amounts.values()):
            raise HTTPException(400, "实测读数不能为负")
        view = app.state.plan_cache.view()
        try:
            with tx(conn):
                session = conn.execute(
                    "SELECT * FROM sessions WHERE day = ? AND code = ?", (day, body.session_code)
                ).fetchone()
                if session is None:
                    raise HTTPException(404, f"当天不存在场次 {body.session_code}")
                exhibits = _load_exhibits(conn)
                if body.amounts is not None:
                    unknown = set(body.amounts) - set(exhibits)
                    if unknown:
                        raise HTTPException(400, f"读数引用了未登记的展品: {sorted(unknown)}")

                prev = conn.execute(
                    "SELECT * FROM lighting_records WHERE day = ? AND session_code = ? AND active = 1",
                    (day, body.session_code),
                ).fetchone()
                replaced = None
                if prev is not None:
                    rows = conn.execute(
                        "SELECT exhibit_code, amount FROM record_amounts WHERE record_id = ?",
                        (prev["id"],),
                    ).fetchall()
                    replaced = {
                        "record_id": prev["id"],
                        "kind": prev["kind"],
                        "amounts": {r["exhibit_code"]: float(r["amount"]) for r in rows},
                    }
                    conn.execute("UPDATE lighting_records SET active = 0 WHERE id = ?", (prev["id"],))
                prev_amounts = replaced["amounts"] if replaced is not None else {}

                if body.amounts is None:
                    kind = "estimated"
                    rows = conn.execute(
                        "SELECT exhibit_code, amount FROM session_estimates WHERE day = ? AND session_code = ?",
                        (day, body.session_code),
                    ).fetchall()
                    amounts = {r["exhibit_code"]: float(r["amount"]) for r in rows}
                else:
                    kind = "actual"
                    amounts = {k: float(v) for k, v in body.amounts.items()}

                cur = conn.execute(
                    "INSERT INTO lighting_records(day, session_code, kind, note, active, created_at)"
                    " VALUES (?, ?, ?, ?, 1, ?)",
                    (day, body.session_code, kind, body.note, _now()),
                )
                record_id = cur.lastrowid
                for ex_code, amount in amounts.items():
                    conn.execute(
                        "INSERT INTO record_amounts(record_id, exhibit_code, amount) VALUES (?, ?, ?)",
                        (record_id, ex_code, amount),
                    )
                # 本次记账导致已用量变化的展品（旧扣量与新读数按 EPS 比对）
                changed = {
                    c for c in set(prev_amounts) | set(amounts)
                    if abs(prev_amounts.get(c, 0.0) - amounts.get(c, 0.0)) > EPS
                }
                plan_result = _replan(conn, day, view, changed)
                usage = _usage(conn, day)
            app.state.plan_cache.commit_view(view)
        except Exception:
            # 事务已回滚，暂存断点表一并丢弃：失败请求的数据不得影响后续排程
            app.state.plan_cache.discard_view(view)
            raise
        return {
            "record_id": record_id,
            "day": day,
            "session_code": body.session_code,
            "kind": kind,
            "applied_amounts": amounts,
            "replaced": replaced,
            "usage_after": usage,
            "plan_result": plan_result,
        }

    @app.get("/lighting-records", tags=["lighting"])
    def list_lighting_records(day: str = DayParam, conn=Depends(get_conn)):
        """当天全部亮灯记录（含被替换留痕的旧记录）。"""
        records = conn.execute(
            "SELECT * FROM lighting_records WHERE day = ? ORDER BY id", (day,)
        ).fetchall()
        amounts = conn.execute(
            """
            SELECT ra.record_id, ra.exhibit_code, ra.amount
            FROM record_amounts ra JOIN lighting_records lr ON lr.id = ra.record_id
            WHERE lr.day = ?
            """,
            (day,),
        ).fetchall()
        by_record: dict[int, dict[str, float]] = {}
        for r in amounts:
            by_record.setdefault(r["record_id"], {})[r["exhibit_code"]] = float(r["amount"])
        return [
            {
                "record_id": r["id"],
                "session_code": r["session_code"],
                "kind": r["kind"],
                "note": r["note"],
                "active": bool(r["active"]),
                "created_at": r["created_at"],
                "amounts": by_record.get(r["id"], {}),
            }
            for r in records
        ]

    # ------------------------------------------------------------ 计划与总览

    @app.get("/plan/current", response_model=PlanOut | None, tags=["plan"])
    def current_plan(day: str = DayParam, conn=Depends(get_conn)):
        """当前生效的亮灯计划；超额被撤下时为 null。"""
        plan = _active_plan(conn, day)
        return _plan_out(conn, plan) if plan is not None else None

    @app.get("/status", tags=["plan"])
    def status(day: str = DayParam, conn=Depends(get_conn)):
        """当天总览：各展品用量、场次状态、当前计划、超额展品。"""
        exhibits = _load_exhibits(conn)
        used = _usage(conn, day)
        completed = _completed_codes(conn, day)
        remaining = [s for s in _load_sessions(conn, day) if s["code"] not in completed]
        committed: dict[str, float] = {}
        for s in remaining:
            if s["mandatory"]:
                for code, amount in s["estimates"].items():
                    committed[code] = committed.get(code, 0.0) + amount
        ex_status = _exhibit_status(exhibits, used, committed)
        plan = _active_plan(conn, day)
        return {
            "day": day,
            "exhibits": ex_status,
            "plan": _plan_out(conn, plan) if plan is not None else None,
            "over_quota_exhibits": [st for st in ex_status if st.over_quota],
        }

    return app


app = create_app()
