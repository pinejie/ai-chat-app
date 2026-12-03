"""泛微考勤打卡：直写 ecology 库三张考勤表（hrmschedulesign / kq_format_detail / kq_format_total）。

为什么直写而不是调泛微接口：需求是管理员代打卡（选人/日期/时间，可补历史），
E9 的补卡要走流程审批，不满足「管理员直接写」的口径。

三条链路（与 E9 考勤引擎落库格式一致，参照 2026-06-09 王国栋 07:59:07 真实样例）：
  1. INSERT hrmschedulesign   打卡流水，取回自增 id
  2. UPDATE kq_format_detail  该人该班次行：signin/signout 四件套 + 迟到/早退/出勤分钟
  3. UPDATE kq_format_total   按人按天行：异常次数+分钟数两列同步
detail/total 行由考勤引擎按排班预先生成，这里只补打卡结果，行不存在直接报错。

班次/迟到规则来源：
  kq_ShiftPersonalizedRule（permitlateminutes 宽限分钟、seriouslateminutes 严重迟到）
  无配置时默认宽限 1 分钟。补卡时间早于/晚于班次时间一律按真实差值算，不做弹性。

环境变量（backend/.env）：
  MSSQL_HOST / MSSQL_PORT / MSSQL_DB / MSSQL_USER / MSSQL_PASS
"""
import logging
import os
import threading
from datetime import date, datetime, timedelta

import pymssql

logger = logging.getLogger(__name__)

DEFAULT_GRACE_MINS = 1        # 无班次个性化规则时的迟到宽限（分钟）
DEFAULT_SIGN_FROM = "e9mobile"

_pool_lock = threading.Lock()
_pool: dict = {}


def _conn():
    """每请求一连接（pymssql 连接非线程安全，量小不建池）。"""
    return pymssql.connect(
        server=os.getenv("MSSQL_HOST", "172.18.28.108"),
        port=int(os.getenv("MSSQL_PORT", "1433")),
        user=os.getenv("MSSQL_USER", "sa"),
        password=os.getenv("MSSQL_PASS", ""),
        database=os.getenv("MSSQL_DB", "ecology"),
        timeout=10,
        login_timeout=5,
        charset="utf8",
    )


# ─── 人员 ─────────────────────────────────────────────────────────────────────

def search_persons(q: str, limit: int = 20) -> list[dict]:
    """按姓名/工号搜在职人员（status=1 正式；含试用等 0-3 在职口径，排除离职/退休）。"""
    sql = """
        SELECT TOP (%d) r.id, r.lastname AS name, r.workcode,
               d.departmentname AS dept, s.subcompanyname AS company
        FROM hrmresource r
        LEFT JOIN HrmDepartment d ON d.id = r.departmentid
        LEFT JOIN HrmSubCompany s ON s.id = r.subcompanyid1
        WHERE r.status IN ('0','1','2','3')
          AND (r.lastname LIKE %s OR r.workcode LIKE %s
               OR r.ecology_pinyin_search LIKE %s)
        ORDER BY r.workcode
    """
    with _conn() as conn:
        cur = conn.cursor(as_dict=True)
        cur.execute(sql, (int(limit), "%" + q + "%", "%" + q + "%", "%" + q + "%"))
        return cur.fetchall()


def get_person(pid: int) -> dict | None:
    rows = search_persons("")
    for r in rows:
        if r["id"] == pid:
            return r
    return None


# ─── 考勤查询 ─────────────────────────────────────────────────────────────────

def get_detail_range(pid: int, start: str, end: str) -> list[dict]:
    """按人按天返回考勤日报（kq_format_total 一天一行），带打卡时间与班次。"""
    sql = """
        SELECT t.kqdate,
               t.workdays, t.attendancedays, t.attendancemins,
               t.belate, t.belatemins, t.gravebelatemins,
               t.leaveeearly, t.leaveearlymins, t.graveleaveearlymins,
               t.absenteeism, t.absenteeismmins,
               t.forgotcheck, t.forgotcheckMins,
               t.leaveMins, t.evectionMins, t.outMins, t.signMins, t.signdays,
               d.serialid, d.signintime, d.signouttime,
               d.workbegintime, d.workendtime, d.workmins
        FROM kq_format_total t
        LEFT JOIN kq_format_detail d
               ON d.resourceid = t.resourceid AND d.kqdate = t.kqdate AND d.serialnumber = 0
        WHERE t.resourceid = %s AND t.kqdate >= %s AND t.kqdate <= %s
        ORDER BY t.kqdate
    """
    with _conn() as conn:
        cur = conn.cursor(as_dict=True)
        cur.execute(sql, (pid, start, end))
        return cur.fetchall()


def summarize(rows: list[dict]) -> dict:
    """把日报行折成汇总四卡（正常/迟到/漏签/旷工天数）。"""
    normal = late = miss = absent = 0
    for r in rows:
        if (r.get("belatemins") or 0) > 0:
            late += 1
        elif (r.get("absenteeismmins") or 0) > 0:
            absent += 1
        elif (r.get("forgotcheckMins") or 0) > 0:
            miss += 1
        elif (r.get("attendancemins") or 0) > 0:
            normal += 1
    return {"normal": normal, "late": late, "miss": miss, "absent": absent}


# ─── 打卡 ─────────────────────────────────────────────────────────────────────

def _shift_rule(cur, serialid: int | None) -> dict:
    """班次宽限/严重迟到阈值（kq_ShiftPersonalizedRule，按 serialid）。"""
    if not serialid:
        return {"permit_late": DEFAULT_GRACE_MINS, "serious_late": None}
    cur.execute("""
        SELECT permitlateminutes, seriouslateminutes
        FROM kq_ShiftPersonalizedRule
        WHERE serialid = %s AND (isdelete IS NULL OR isdelete <> '1')
        ORDER BY id DESC
    """, (serialid,))
    row = cur.fetchone()
    if not row:
        return {"permit_late": DEFAULT_GRACE_MINS, "serious_late": None}
    permit = int(row["permitlateminutes"]) if row["permitlateminutes"] not in (None, "") else DEFAULT_GRACE_MINS
    serious = int(row["seriouslateminutes"]) if row["seriouslateminutes"] not in (None, "") else None
    return {"permit_late": permit, "serious_late": serious}


def _late_mins(work_begin: str | None, sign_time: str, rule: dict) -> tuple[int, int]:
    """返回 (迟到分钟, 严重迟到分钟)。sign_time/work_begin 都是 HH:MM(:SS)。"""
    if not work_begin:
        return 0, 0
    hb = _to_minutes(work_begin.strip()[:5])
    hs = _to_minutes(sign_time.strip()[:5])
    if hs is None or hb is None or hs <= hb:
        return 0, 0
    over = hs - hb
    if over <= rule["permit_late"]:
        return 0, 0
    late = over
    serious = 0
    if rule["serious_late"] and over > rule["serious_late"]:
        serious = over
    return late, serious


def _early_mins(work_end: str | None, sign_time: str) -> int:
    """早退分钟数（下班卡早于班次下班时间）。"""
    if not work_end:
        return 0
    he = _to_minutes(work_end.strip()[:5])
    hs = _to_minutes(sign_time.strip()[:5])
    if hs is None or he is None or hs >= he:
        return 0
    return he - hs


def _to_minutes(hhmm: str) -> int | None:
    try:
        h, m = hhmm.split(":")[:2]
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def punch(pid: int, kind: str, kqdate: str, sign_time: str, sign_from: str = DEFAULT_SIGN_FROM,
          longitude: str = "", latitude: str = "", addr: str = "") -> dict:
    """打一张卡（上班 kind='in' / 下班 kind='out'），事务写三表。

    返回 {ok, signId, lateMins, ...}；失败抛 ValueError（业务校验）或异常。
    """
    now = datetime.now()
    sign_time = sign_time.strip()
    belongdate = kqdate  # 跨天夜班暂不支持：belongdate 与 kqdate 同日

    conn = _conn()
    try:
        cur = conn.cursor(as_dict=True)

        # ── 定位班次行：当天 detail 里按 serialnumber 顺序，找打卡时间落进班次窗口的行
        cur.execute("""
            SELECT serialid, serialnumber, workbegintime, workendtime, workmins,
                   signinid, signoutid, leaveMins, evectionMins, outMins
            FROM kq_format_detail
            WHERE resourceid = %s AND kqdate = %s
            ORDER BY serialnumber
        """, (pid, kqdate))
        shifts = cur.fetchall()
        if not shifts:
            raise ValueError(f"该人员 {kqdate} 无排班明细（kq_format_detail 无记录）")

        target = None
        for s in shifts:
            wb = (s["workbegintime"] or "").strip()
            we = (s["workendtime"] or "").strip()
            if wb and we:
                hb, he = _to_minutes(wb[:5]), _to_minutes(we[:5])
                hs = _to_minutes(sign_time[:5])
                if hb is not None and he is not None and hs is not None and hb <= hs <= he:
                    target = s
                    break
        if target is None:
            target = shifts[0]   # 兜底：打早了的上班卡取第一班次
        if target["serialnumber"] and target["serialnumber"] > 0:
            raise ValueError("暂只支持单班次打卡（该日有多个班次）")

        already = target["signinid"] if kind == "in" else target["signoutid"]
        if already:
            raise ValueError(f"该人员 {kqdate} 已打过{'上班' if kind=='in' else '下班'}卡，不可重复")

        workmins = int(target["workmins"] or 0)
        rule = _shift_rule(cur, target["serialid"])

        # 随机化已挪到前端（打开弹层时时间框默认值即随机时间），落库按传入时间原样写。

        # ── 1. 插流水，取回自增 id
        # 定位/IP/设备等字段按真实打卡样例（hrmschedulesign id=6933208）写死，
        # 让代打卡记录与普通 e9mobile 打卡在引擎/报表里无法区分：
        #   位置：中达联合控股集团（120.76163046525323, 30.542911081216644）
        #   IP：124.160.199.61（公司固定出口）
        # 注意：deviceInfo 里的 " 在 T-SQL 字符串字面量里不合法，必须参数化传入
        device_json = ('{"errMsg":"getClientInfo:ok","deviceLang":"zh_CN","clientLang":"zh",'
                       '"clientVersion":"7.0.74.20260226","deviceId":"669fbfa065182f03",'
                       '"clientType":"3","osVersion":"37","BSSID":"d4:68:ba:01:93:8c",'
                       '"clientFont":"1","errCode":"0","clientModel":"Redmi,24117RK2CC",'
                       '"clientTheme":"#393F9D","networkType":"5G",'
                       '"SSID":"中达集团（员工）","status":"1"}')
        cur.execute("""
            INSERT INTO hrmschedulesign
              (userId, userType, signType, signDate, signTime, clientAddress, isInCom,
               signFrom, LONGITUDE, LATITUDE, ADDR, isimport, suuid, timeZone,
               belongdate, memo, deviceInfo)
            OUTPUT INSERTED.id AS new_id
            VALUES (%s, '1', %s, %s, %s, '124.160.199.61', '1', %s,
                    '120.76163046525323', '30.542911081216644',
                    '浙江省嘉兴市海盐县百步镇中达联合控股集团',
                    NULL, NULL, 'GMT+8',
                    %s, NULL, %s)
        """, (pid, '1' if kind == 'in' else '2', kqdate, sign_time, sign_from,
              belongdate, device_json))
        new_id = int(cur.fetchone()["new_id"])

        # ── 2. 更新日明细
        if kind == "in":
            late, serious = _late_mins(target["workbegintime"], sign_time, rule)
            # 漏签=没打下班卡的分钟数（全勤 workmins）；打了上班卡，旷工/漏上班签清 0
            cur.execute("""
                UPDATE kq_format_detail SET
                    signinid = %s, signindate = %s, signintime = %s,
                    belatemins = %s, graveBeLateMins = %s,
                    attendanceMins = 0, signMins = 0,
                    absenteeismmins = 0,
                    forgotBeginWorkCheckMins = 0,
                    forgotcheckMins = %s
                WHERE resourceid = %s AND kqdate = %s AND serialnumber = %s
            """, (new_id, kqdate, sign_time, late, serious, workmins, pid, kqdate, target["serialnumber"]))
        else:
            early = _early_mins(target["workendtime"], sign_time)
            # 上下班都齐了：出勤 = 下班-上班（分钟）；漏签清 0
            cur.execute("""
                SELECT signintime FROM kq_format_detail
                WHERE resourceid = %s AND kqdate = %s AND serialnumber = %s
            """, (pid, kqdate, target["serialnumber"]))
            in_time = (cur.fetchone()["signintime"] or "").strip()
            signin_mins = _to_minutes(in_time[:5]) or 0
            signout_mins = _to_minutes(sign_time[:5]) or 0
            attend = max(0, signout_mins - signin_mins)
            cur.execute("""
                UPDATE kq_format_detail SET
                    signoutid = %s, signoutdate = %s, signouttime = %s,
                    leaveearlymins = %s, graveLeaveEarlyMins = 0,
                    attendanceMins = %s, signMins = %s,
                    forgotcheckMins = 0,
                    forgotBeginWorkCheckMins = 0
                WHERE resourceid = %s AND kqdate = %s AND serialnumber = %s
            """, (new_id, kqdate, sign_time, early, workmins, attend, pid, kqdate, target["serialnumber"]))

        # ── 3. 更新日报（次数 + 分钟数两列同步）
        if kind == "in":
            cur.execute("""
                UPDATE kq_format_total SET
                    belate = CASE WHEN %s > 0 THEN 1 ELSE 0 END,
                    belatemins = %s,
                    gravebelate = CASE WHEN %s > 0 THEN 1 ELSE 0 END,
                    gravebelatemins = %s,
                    absenteeism = 0, absenteeismmins = 0,
                    forgotcheck = 1, forgotcheckMins = %s,
                    forgotBeginWorkCheck = 0, forgotBeginWorkCheckMins = 0,
                    signMins = 0, signdays = 0,
                    attendancedays = 0, attendancemins = 0
                WHERE resourceid = %s AND kqdate = %s
            """, (late, late, serious, serious, workmins, pid, kqdate))
        else:
            cur.execute("""
                UPDATE kq_format_total SET
                    leaveeearly = CASE WHEN %s > 0 THEN 1 ELSE 0 END,
                    leaveearlymins = %s,
                    graveleaveearly = CASE WHEN %s > 0 THEN 1 ELSE 0 END,
                    graveleaveearlymins = %s,
                    forgotcheck = 0, forgotcheckMins = 0,
                    forgotBeginWorkCheck = 0, forgotBeginWorkCheckMins = 0,
                    attendancedays = 1, attendancemins = %s,
                    signMins = %s, signdays = %s
                WHERE resourceid = %s AND kqdate = %s
            """, (early, early, early, early, workmins, attend,
                  round(attend / max(1, workmins), 2) if workmins else 0,
                  pid, kqdate))

        conn.commit()
        return {"ok": True, "signId": new_id, "kind": kind,
                "actualTime": sign_time,
                "lateMins": late if kind == 'in' else 0,
                "earlyMins": early if kind == 'out' else 0}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_last_punch(pid: int, kqdate: str) -> dict:
    """撤销该人该日最近一次代打卡（删流水 + 还原 detail/total 空卡态）。

    仅作误打应急，不做全字段精细还原（请假/出差等引擎算出的字段不动）。
    """
    conn = _conn()
    try:
        cur = conn.cursor(as_dict=True)
        cur.execute("""
            SELECT signinid, signoutid, serialnumber, workmins
            FROM kq_format_detail WHERE resourceid=%s AND kqdate=%s
        """, (pid, kqdate))
        d = cur.fetchone()
        if not d:
            raise ValueError("无明细行可撤销")

        removed = []
        for col in ("signinid", "signoutid"):
            sid = d[col]
            if sid:
                cur.execute("DELETE FROM hrmschedulesign WHERE id=%s AND userId=%s", (sid, pid))
                removed.append({"table": "hrmschedulesign", "id": sid})
        cur.execute("""
            UPDATE kq_format_detail SET
                signinid=NULL, signindate='', signintime='',
                signoutid=NULL, signoutdate='', signouttime='',
                attendanceMins=0, signMins=0,
                belatemins=0, graveBeLateMins=0,
                leaveearlymins=0, graveLeaveEarlyMins=0,
                forgotcheckMins=%s, forgotBeginWorkCheckMins=%s
            WHERE resourceid=%s AND kqdate=%s
        """, (int(d["workmins"] or 0), int(d["workmins"] or 0), pid, kqdate))
        cur.execute("""
            UPDATE kq_format_total SET
                belate=0, belatemins=0, gravebelate=0, gravebelatemins=0,
                leaveeearly=0, leaveearlymins=0, graveleaveearly=0, graveleaveearlymins=0,
                absenteeism=0, absenteeismmins=0,
                forgotcheck=1, forgotcheckMins=%s,
                forgotBeginWorkCheck=0, forgotBeginWorkCheckMins=%s,
                attendancemins=0, attendancedays=0,
                signMins=0, signdays=0
            WHERE resourceid=%s AND kqdate=%s
        """, (int(d["workmins"] or 0), int(d["workmins"] or 0), pid, kqdate))
        conn.commit()
        return {"ok": True, "removed": removed}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
