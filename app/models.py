"""领域逻辑：标注解析与校验、时间轴切片、裁决、换表保留、金标导出、版本对比。

时间轴约定：区间均为 [start_ms, end_ms)，含起点、不含终点。
同一标注员的区间互不重叠，未被区间覆盖的位置即该标注员「缺标」。

切片（slice）：把两侧所有区间端点（含 0 与录音时长）排序后，相邻端点构成
的最小单元。每个切片内 A/B 两侧标签恒定，状态只有三种：
- agreed   两侧都标了且标签一致 -> 直接采用
- conflict 两侧都标了但标签不同 -> 需审核员裁决
- missing  至少一侧缺标        -> 仍算缺标，不能当成无人声

版本对比（预测评估）：
- 评测员在录音页同时上传旧版/新版预测 CSV（沿用标注表格式，两份都须覆盖
  整段录音）；只在两名标注员都有标签的时段计分，以有人声为正类，按毫秒计 F1。
- 确定标签（双方一致 + 有效裁决）直接采用；每处待裁分歧「整段只取一个标签」
  且两版共用，因此一次裁决会同时作用于两版。
- 在未裁分歧上搜索使结论确定（新版胜/旧版胜/平局）所需的最少裁决次数；
  若无论怎么裁都同一结论，直接显示；否则推荐按最优决策树下一处要裁的分歧。
"""
from __future__ import annotations

import bisect
import csv
import io
import sqlite3
from dataclasses import dataclass
from fractions import Fraction
from typing import Optional

from .db import transaction

VOICE = "voice"
SILENCE = "silence"
LABELS = (VOICE, SILENCE)
LABEL_CN = {VOICE: "有人声", SILENCE: "无人声"}
CN_TO_LABEL = {"有人声": VOICE, "无人声": SILENCE,
               "voice": VOICE, "silence": SILENCE}

AGREED = "agreed"
CONFLICT = "conflict"
MISSING = "missing"
STATE_CN = {AGREED: "双方一致", CONFLICT: "有分歧", MISSING: "缺标"}


class ValidationError(ValueError):
    """输入数据不合法（无效的表不应改动任何既有数据）。"""


class StaleVersionError(Exception):
    """页面基于旧版本提交：表已换新，旧页面的裁决/换表提交一律退回。"""


# --------------------------------------------------------------------------- #
# CSV 解析与校验
# --------------------------------------------------------------------------- #
def parse_label(raw: str) -> str:
    key = raw.strip()
    if key not in CN_TO_LABEL:
        raise ValidationError(f"标签只能是「有人声/无人声」（或 voice/silence），收到：{raw!r}")
    return CN_TO_LABEL[key]


def parse_csv_text(text: str) -> list[tuple[int, int, str]]:
    """解析标注 CSV。允许带表头 start_ms,end_ms,label，也允许不带表头。"""
    rows: list[tuple[int, int, str]] = []
    reader = csv.reader(io.StringIO(text))
    header_seen = False
    for line_no, raw in enumerate(reader, start=1):
        if not raw or all(not cell.strip() for cell in raw):
            continue  # 跳过空行
        cells = [cell.strip() for cell in raw]
        if not header_seen and cells == ["start_ms", "end_ms", "label"]:
            header_seen = True
            continue
        header_seen = True
        if len(cells) != 3:
            raise ValidationError(f"第 {line_no} 行应有 3 列 start_ms,end_ms,label，实际 {len(cells)} 列")
        try:
            start_ms = int(cells[0])
            end_ms = int(cells[1])
        except ValueError as exc:
            raise ValidationError(f"第 {line_no} 行起止毫秒必须是整数") from exc
        rows.append((start_ms, end_ms, parse_label(cells[2])))
    return rows


def validate_rows(rows: list[tuple[int, int, str]], duration_ms: int) -> list[tuple[int, int, str]]:
    """校验：边界合法（含起点不含终点、不超出录音）且同人区间不重叠。"""
    if not isinstance(duration_ms, int) or duration_ms <= 0:
        raise ValidationError("录音时长必须是正整数毫秒")
    ordered = sorted(rows, key=lambda r: (r[0], r[1]))
    prev_end = 0
    for start_ms, end_ms, label in ordered:
        if label not in LABELS:
            raise ValidationError(f"非法标签 {label!r}")
        if start_ms < 0:
            raise ValidationError(f"区间 [{start_ms}, {end_ms}) 起点不能为负")
        if end_ms <= start_ms:
            raise ValidationError(f"区间 [{start_ms}, {end_ms}) 必须满足 起点 < 终点")
        if end_ms > duration_ms:
            raise ValidationError(
                f"区间 [{start_ms}, {end_ms}) 超出录音时长 {duration_ms}ms"
            )
        if start_ms < prev_end:
            raise ValidationError(
                f"同一标注员的区间重叠：[{start_ms}, {end_ms}) 与前一区间（终点 {prev_end}）相交"
            )
        prev_end = end_ms
    return ordered


def decode_upload(file_storage) -> str:
    try:
        return file_storage.read().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("CSV 文件必须是 UTF-8 编码") from exc


# --------------------------------------------------------------------------- #
# 时间轴切片
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Interval:
    start_ms: int
    end_ms: int
    label: str


def _label_at(intervals: list[Interval], point: int) -> Optional[str]:
    """返回覆盖 point 的区间标签（区间互不重叠），缺标返回 None。"""
    starts = [iv.start_ms for iv in intervals]
    idx = bisect.bisect_right(starts, point) - 1
    if idx >= 0 and intervals[idx].end_ms > point:
        return intervals[idx].label
    return None


def label_at(intervals: list[Interval], point: int) -> Optional[str]:
    """公开的只读查询：point 位置上的标签，缺标返回 None。"""
    return _label_at(intervals, point)


def _label_at_prepared(
    intervals: list[Interval], starts: list[int], point: int
) -> Optional[str]:
    """同 _label_at，但复用已算好的起点数组（批量查询时避免重复建表）。"""
    idx = bisect.bisect_right(starts, point) - 1
    if idx >= 0 and intervals[idx].end_ms > point:
        return intervals[idx].label
    return None


def build_slices(
    intervals_a: list[Interval],
    intervals_b: list[Interval],
    duration_ms: int,
) -> list[dict]:
    boundaries = {0, duration_ms}
    for iv in (*intervals_a, *intervals_b):
        boundaries.add(iv.start_ms)
        boundaries.add(iv.end_ms)
    points = sorted(boundaries)

    slices: list[dict] = []
    for start_ms, end_ms in zip(points, points[1:]):
        label_a = _label_at(intervals_a, start_ms)
        label_b = _label_at(intervals_b, start_ms)
        if label_a is not None and label_b is not None:
            if label_a == label_b:
                state, result = AGREED, label_a
            else:
                state, result = CONFLICT, None
        else:
            state, result = MISSING, None
        slices.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "label_a": label_a,
                "label_b": label_b,
                "state": state,
                "result": result,  # 已定标签；None 表示尚无确定标签
            }
        )
    return slices


# --------------------------------------------------------------------------- #
# 数据存取辅助
# --------------------------------------------------------------------------- #
def _intervals(rows) -> list[Interval]:
    return [Interval(r["start_ms"], r["end_ms"], r["label"]) for r in rows]


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    job = conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise ValidationError(f"任务 #{job_id} 不存在")
    return job


def _current_annotations(conn: sqlite3.Connection, job: sqlite3.Row, annotator: str):
    version = job["version_a"] if annotator == "A" else job["version_b"]
    return conn.execute(
        "SELECT * FROM annotation WHERE job_id = ? AND annotator = ? AND version = ?"
        " ORDER BY start_ms",
        (job["id"], annotator, version),
    ).fetchall()


def build_view(conn: sqlite3.Connection, job: sqlite3.Row) -> list[dict]:
    """构造当前版本下的时间轴视图，并挂上有效裁决。"""
    rows_a = _current_annotations(conn, job, "A")
    rows_b = _current_annotations(conn, job, "B")
    slices = build_slices(_intervals(rows_a), _intervals(rows_b), job["duration_ms"])

    active = conn.execute(
        "SELECT * FROM adjudication WHERE job_id = ? AND active = 1"
        " ORDER BY start_ms",
        (job["id"],),
    ).fetchall()

    for sl in slices:
        if sl["state"] != CONFLICT:
            continue
        for adj in active:
            if adj["start_ms"] == sl["start_ms"] and adj["end_ms"] == sl["end_ms"]:
                sl["result"] = adj["label"]
                sl["adjudication_id"] = adj["id"]
                break
    return slices


def gold_ready(slices: list[dict]) -> bool:
    """全段每个切片都有确定标签后才允许导出金标。"""
    return all(sl["result"] is not None for sl in slices)


def gold_csv(slices: list[dict]) -> str:
    if not gold_ready(slices):
        raise ValidationError("仍有切片没有确定标签（分歧未裁决或存在缺标），不能生成金标")
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["start_ms", "end_ms", "label"])
    merged_start = merged_end = None
    merged_label = None
    for sl in slices:  # 切片本身已按时间排列
        if merged_label is not None and sl["result"] == merged_label and sl["start_ms"] == merged_end:
            merged_end = sl["end_ms"]
        else:
            if merged_label is not None:
                writer.writerow([merged_start, merged_end, LABEL_CN[merged_label]])
            merged_start, merged_end, merged_label = sl["start_ms"], sl["end_ms"], sl["result"]
    if merged_label is not None:
        writer.writerow([merged_start, merged_end, LABEL_CN[merged_label]])
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# 建任务
# --------------------------------------------------------------------------- #
def create_job(
    conn: sqlite3.Connection,
    name: str,
    duration_ms: int,
    rows_a: list[tuple[int, int, str]],
    rows_b: list[tuple[int, int, str]],
) -> int:
    name = (name or "").strip() or "未命名录音"
    # 两张表都先校验通过，再写库；任一非法则不产生任何改动
    rows_a = validate_rows(rows_a, duration_ms)
    rows_b = validate_rows(rows_b, duration_ms)
    cur = conn.execute(
        "INSERT INTO job (name, duration_ms, version_a, version_b) VALUES (?, ?, 1, 1)",
        (name, duration_ms),
    )
    job_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO annotation (job_id, annotator, version, start_ms, end_ms, label)"
        " VALUES (?, 'A', 1, ?, ?, ?)",
        [(job_id, s, e, lab) for s, e, lab in rows_a],
    )
    conn.executemany(
        "INSERT INTO annotation (job_id, annotator, version, start_ms, end_ms, label)"
        " VALUES (?, 'B', 1, ?, ?, ?)",
        [(job_id, s, e, lab) for s, e, lab in rows_b],
    )
    return job_id


# --------------------------------------------------------------------------- #
# 换表：保留原判未变部分的裁决；作废部分永不恢复
# --------------------------------------------------------------------------- #
def _merge_pieces(pieces: list[tuple[int, int, str, Optional[str], Optional[str]]]):
    """把相邻且标签/原判依据完全相同的保留片段合并回一个裁决区间。"""
    merged: list[list] = []
    for s, e, label, basis_a, basis_b in sorted(pieces):
        if (
            merged
            and merged[-1][1] == s
            and merged[-1][2] == label
            and merged[-1][3] == basis_a
            and merged[-1][4] == basis_b
        ):
            merged[-1][1] = e
        else:
            merged.append([s, e, label, basis_a, basis_b])
    return merged


def replace_table(
    conn: sqlite3.Connection,
    job_id: int,
    annotator: str,
    new_rows: list[tuple[int, int, str]],
    expected_version_a: int,
    expected_version_b: int,
) -> None:
    if annotator not in ("A", "B"):
        raise ValidationError("标注员只能是 A 或 B")
    job = get_job(conn, job_id)
    if job["version_a"] != expected_version_a or job["version_b"] != expected_version_b:
        raise StaleVersionError("表已换新，旧页面的提交已退回，请刷新后再操作")

    # 先校验新表；非法则直接抛错，库内原标注与裁决保持不变
    new_rows = validate_rows(new_rows, job["duration_ms"])

    other = "B" if annotator == "A" else "A"
    other_rows = _current_annotations(conn, job, other)
    new_intervals = [Interval(s, e, lab) for s, e, lab in new_rows]
    new_slices = build_slices(
        new_intervals if annotator == "A" else _intervals(other_rows),
        new_intervals if annotator == "B" else _intervals(other_rows),
        job["duration_ms"],
    )

    old_active = conn.execute(
        "SELECT * FROM adjudication WHERE job_id = ? AND active = 1",
        (job_id,),
    ).fetchall()

    # 在新时间轴上找出「双方原判都没变」且被旧裁决覆盖的部分
    kept_pieces: list[tuple[int, int, str, Optional[str], Optional[str]]] = []
    for sl in new_slices:
        if sl["state"] != CONFLICT:
            continue
        for old in old_active:
            inter_s = max(sl["start_ms"], old["start_ms"])
            inter_e = min(sl["end_ms"], old["end_ms"])
            if (
                inter_s < inter_e
                and old["basis_a"] == sl["label_a"]
                and old["basis_b"] == sl["label_b"]
            ):
                kept_pieces.append(
                    (inter_s, inter_e, old["label"], sl["label_a"], sl["label_b"])
                )
    kept = _merge_pieces(kept_pieces)

    # 旧有效裁决一律标记作废（作废记录不会随原判改回而恢复）；
    # 能保留的部分以新裁决区间重新落库。
    conn.execute(
        "UPDATE adjudication SET active = 0, void_reason = ?, voided_at = datetime('now')"
        " WHERE job_id = ? AND active = 1",
        (f"table_replaced_{annotator}", job_id),
    )
    conn.executemany(
        "INSERT INTO adjudication (job_id, start_ms, end_ms, label, basis_a, basis_b, active)"
        " VALUES (?, ?, ?, ?, ?, ?, 1)",
        [(job_id, s, e, label, ba, bb) for s, e, label, ba, bb in kept],
    )

    side_version_col = "version_a" if annotator == "A" else "version_b"
    old_version = job[side_version_col]
    new_version = old_version + 1
    conn.execute(
        "DELETE FROM annotation WHERE job_id = ? AND annotator = ? AND version = ?",
        (job_id, annotator, old_version),
    )
    conn.executemany(
        "INSERT INTO annotation (job_id, annotator, version, start_ms, end_ms, label)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(job_id, annotator, new_version, s, e, lab) for s, e, lab in new_rows],
    )
    conn.execute(
        f"UPDATE job SET {side_version_col} = ? WHERE id = ?",
        (new_version, job_id),
    )


# --------------------------------------------------------------------------- #
# 裁决
# --------------------------------------------------------------------------- #
def adjudicate(
    conn: sqlite3.Connection,
    job_id: int,
    start_ms: int,
    end_ms: int,
    label: str,
    expected_version_a: int,
    expected_version_b: int,
) -> None:
    job = get_job(conn, job_id)
    if job["version_a"] != expected_version_a or job["version_b"] != expected_version_b:
        raise StaleVersionError("表已换新，旧页面的裁决提交已退回，请刷新后再裁决")
    if label not in LABELS:
        raise ValidationError("裁决标签只能是「有人声」或「无人声」")

    slices = build_view(conn, job)
    target = next(
        (
            sl for sl in slices
            if sl["start_ms"] == start_ms and sl["end_ms"] == end_ms
            and sl["state"] == CONFLICT
        ),
        None,
    )
    if target is None:
        raise ValidationError(
            f"[{start_ms}, {end_ms}) 不是当前版本上的待裁决分歧区间，请刷新页面"
        )

    active = conn.execute(
        "SELECT * FROM adjudication WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchall()
    # 通用拆分：旧裁决与目标区间重叠的中间段被新裁决替换，两侧保留
    rebuilt: list[tuple[int, int, str, Optional[str], Optional[str]]] = []
    for old in active:
        if old["end_ms"] <= start_ms or old["start_ms"] >= end_ms:
            rebuilt.append((old["start_ms"], old["end_ms"], old["label"],
                            old["basis_a"], old["basis_b"]))
            continue
        if old["start_ms"] < start_ms:
            rebuilt.append((old["start_ms"], start_ms, old["label"],
                            old["basis_a"], old["basis_b"]))
        if old["end_ms"] > end_ms:
            rebuilt.append((end_ms, old["end_ms"], old["label"],
                            old["basis_a"], old["basis_b"]))

    conn.execute("DELETE FROM adjudication WHERE job_id = ? AND active = 1", (job_id,))
    conn.executemany(
        "INSERT INTO adjudication (job_id, start_ms, end_ms, label, basis_a, basis_b, active)"
        " VALUES (?, ?, ?, ?, ?, ?, 1)",
        [(job_id, s, e, lab, ba, bb) for s, e, lab, ba, bb in rebuilt],
    )
    conn.execute(
        "INSERT INTO adjudication (job_id, start_ms, end_ms, label, basis_a, basis_b, active)"
        " VALUES (?, ?, ?, ?, ?, ?, 1)",
        (job_id, start_ms, end_ms, label, target["label_a"], target["label_b"]),
    )




# --------------------------------------------------------------------------- #
# 新旧两版预测的上传与取用（同一批次 = 同一已提交状态）
# --------------------------------------------------------------------------- #
PRED_OLD = "old"
PRED_NEW = "new"
PRED_VERSION_CN = {PRED_OLD: "旧版", PRED_NEW: "新版"}


def validate_prediction_rows(
    rows: list[tuple[int, int, str]], duration_ms: int, side_name: str
) -> list[tuple[int, int, str]]:
    """预测表校验：区间合法、互不重叠，且必须完整覆盖整段录音。

    与标注表不同，同一版本内相邻区间的标签可以不同（预测是逐段输出），
    所以逐段检查覆盖，而不要求整表连续同标签。
    """
    ordered = validate_rows(rows, duration_ms)
    if not ordered:
        raise ValidationError(f"{side_name}预测为空，未覆盖整段录音")
    cursor = 0
    for start_ms, end_ms, _label in ordered:
        if start_ms > cursor:
            raise ValidationError(
                f"{side_name}预测未覆盖整段录音：{cursor}–{start_ms}ms 没有预测"
            )
        cursor = end_ms
    if cursor < duration_ms:
        raise ValidationError(
            f"{side_name}预测未覆盖整段录音：{cursor}–{duration_ms}ms 没有预测"
        )
    return ordered


def replace_predictions(
    conn: sqlite3.Connection,
    job_id: int,
    rows_old: list[tuple[int, int, str]],
    rows_new: list[tuple[int, int, str]],
) -> int:
    """整批替换该任务的预测：两份都校验通过时才落库。

    任一份无效即抛 ValidationError 且不写任何数据，上一次成功上传的两份
    预测原样保留。两份表的校验与写入都在同一 SAVEPOINT 内。
    """
    job = get_job(conn, job_id)
    duration_ms = job["duration_ms"]
    rows_old = validate_prediction_rows(rows_old, duration_ms, PRED_VERSION_CN[PRED_OLD])
    rows_new = validate_prediction_rows(rows_new, duration_ms, PRED_VERSION_CN[PRED_NEW])

    with transaction(conn):
        conn.execute(
            "DELETE FROM prediction WHERE set_id IN"
            " (SELECT id FROM prediction_set WHERE job_id = ?)",
            (job_id,),
        )
        conn.execute("DELETE FROM prediction_set WHERE job_id = ?", (job_id,))
        set_id = conn.execute(
            "INSERT INTO prediction_set (job_id) VALUES (?)", (job_id,)
        ).lastrowid
        conn.executemany(
            "INSERT INTO prediction (set_id, version, start_ms, end_ms, label)"
            " VALUES (?, ?, ?, ?, ?)",
            [(set_id, PRED_OLD, s, e, lab) for s, e, lab in rows_old]
            + [(set_id, PRED_NEW, s, e, lab) for s, e, lab in rows_new],
        )
    return set_id


def latest_predictions(
    conn: sqlite3.Connection, job_id: int
) -> Optional[tuple[int, list[Interval], list[Interval]]]:
    """取该任务最近一次成功上传的两版预测；从未上传返回 None。"""
    row = conn.execute(
        "SELECT id FROM prediction_set WHERE job_id = ? ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if row is None:
        return None
    set_id = row["id"]
    rows = conn.execute(
        "SELECT version, start_ms, end_ms, label FROM prediction"
        " WHERE set_id = ? ORDER BY version, start_ms",
        (set_id,),
    ).fetchall()
    intervals: dict[str, list[Interval]] = {PRED_OLD: [], PRED_NEW: []}
    for r in rows:
        intervals[r["version"]].append(Interval(r["start_ms"], r["end_ms"], r["label"]))
    return set_id, intervals[PRED_OLD], intervals[PRED_NEW]


def attach_predictions(
    conn: sqlite3.Connection, job: sqlite3.Row, slices: Optional[list[dict]] = None
) -> Optional[dict]:
    """在当前标注/裁决视图上挂两版预测。

    传入 slices 时直接复用调用方在同一事务里读到的视图，避免标注、裁决与
    预测来自不同提交状态。每个切片带 pred_old / pred_new。
    """
    found = latest_predictions(conn, job["id"])
    if found is None:
        return None
    set_id, pred_old, pred_new = found
    if slices is None:
        slices = build_view(conn, job)
    old_starts = [iv.start_ms for iv in pred_old]
    new_starts = [iv.start_ms for iv in pred_new]
    views = []
    for sl in slices:
        item = dict(sl)
        item["pred_old"] = _label_at_prepared(pred_old, old_starts, sl["start_ms"])
        item["pred_new"] = _label_at_prepared(pred_new, new_starts, sl["start_ms"])
        views.append(item)
    return {"set_id": set_id, "slices": views, "pred_old": pred_old, "pred_new": pred_new}



# --------------------------------------------------------------------------- #
# 版本对比：可评时段、按毫秒的 F1、待裁分歧上的最坏裁决次数
# --------------------------------------------------------------------------- #
SIDE_NEW = "new"
SIDE_OLD = "old"
SIDE_TIE = "tie"
SIDE_CN = {SIDE_NEW: "新版", SIDE_OLD: "旧版", SIDE_TIE: "平局"}
OUTCOME_CN = {SIDE_NEW: "新版更准", SIDE_OLD: "旧版更准", SIDE_TIE: "两版平局"}
OUTCOME_CODE = {SIDE_TIE: 0, SIDE_NEW: 1, SIDE_OLD: 2}
CODE_OUTCOME = {v: k for k, v in OUTCOME_CODE.items()}

MAX_PENDING = 10  # 待裁分歧超过这个数就不做推荐


def _f1(tp: int, fp: int, fn: int) -> Fraction:
    denominator = 2 * tp + fp + fn
    if denominator == 0:
        return Fraction(0)  # 分母为零记 0
    return Fraction(2 * tp, denominator)


def _f1_pct(value: Fraction) -> str:
    return f"{float(value) * 100:.2f}%"


def comparison_units(
    slices: list[dict],
    pred_old: list[Interval],
    pred_new: list[Interval],
) -> list[dict]:
    """把对比视图切成最小计分单元。

    标注切片本身已按 A/B 端点切开，但预测的端点可能落在切片内部；同一单元
    内两版预测必须各自恒定，否则无法按毫秒计分。这里再按两侧预测端点细分，
    保留原切片的 state / result / 裁决状态。
    """
    old_starts = [iv.start_ms for iv in pred_old]
    new_starts = [iv.start_ms for iv in pred_new]

    def label_in(intervals, starts, point):
        idx = bisect.bisect_right(starts, point) - 1
        if idx >= 0 and intervals[idx].end_ms > point:
            return intervals[idx].label
        return None

    def boundaries_in(intervals, starts, lo, hi):
        # 预测区间有序且不重叠：只检查可能与 [lo, hi) 相交的那几段。
        idx = max(0, bisect.bisect_right(starts, lo) - 1)
        while idx < len(intervals) and intervals[idx].start_ms < hi:
            iv = intervals[idx]
            if lo < iv.start_ms < hi:
                yield iv.start_ms
            if lo < iv.end_ms < hi:
                yield iv.end_ms
            idx += 1

    units: list[dict] = []
    for sl in slices:
        points = {sl["start_ms"], sl["end_ms"]}
        points.update(boundaries_in(pred_old, old_starts, sl["start_ms"], sl["end_ms"]))
        points.update(boundaries_in(pred_new, new_starts, sl["start_ms"], sl["end_ms"]))
        ordered = sorted(points)
        for start_ms, end_ms in zip(ordered, ordered[1:]):
            units.append(
                {
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "state": sl["state"],
                    "result": sl["result"],
                    "label_a": sl["label_a"],
                    "label_b": sl["label_b"],
                    "slice_key": (sl["start_ms"], sl["end_ms"]),
                    "pred_old": label_in(pred_old, old_starts, start_ms),
                    "pred_new": label_in(pred_new, new_starts, start_ms),
                }
            )
    return units


class _Base:
    """可评时段的固定部分：双方一致单元 + 已裁分歧单元。"""

    __slots__ = ("tp", "fp", "fn", "eligible_ms", "comparable_ms")

    def __init__(self) -> None:
        self.tp = {SIDE_NEW: 0, SIDE_OLD: 0}
        self.fp = {SIDE_NEW: 0, SIDE_OLD: 0}
        self.fn = {SIDE_NEW: 0, SIDE_OLD: 0}
        self.eligible_ms = 0     # 当前已确定标签的毫秒
        self.comparable_ms = 0   # 双方都有标签的毫秒（含待裁分歧）


def _add_confusion(base: _Base, truth: str, pred_new: Optional[str],
                   pred_old: Optional[str], weight: int) -> None:
    for side, pred in ((SIDE_NEW, pred_new), (SIDE_OLD, pred_old)):
        if pred == VOICE and truth == VOICE:
            base.tp[side] += weight
        elif pred == VOICE:
            base.fp[side] += weight
        elif truth == VOICE:
            base.fn[side] += weight


def _split_units(units: list[dict]) -> tuple[_Base, list[dict]]:
    """拆出固定计分部分，并按时间顺序返回待裁分歧（每个切片一条）。"""
    base = _Base()
    pending_by_slice: dict[tuple, dict] = {}
    for unit in units:
        if unit["state"] == MISSING:
            continue  # 任一侧缺标：不计分，也不当作无人声
        weight = unit["end_ms"] - unit["start_ms"]
        base.comparable_ms += weight
        if unit["state"] == AGREED or unit["result"] in LABELS:
            base.eligible_ms += weight
            _add_confusion(base, unit["result"], unit["pred_new"], unit["pred_old"], weight)
            continue
        # 未裁分歧：整片只取一个标签。同一原切片可能被预测端点切成多个单元。
        key = unit["slice_key"]
        agg = pending_by_slice.get(key)
        if agg is None:
            agg = pending_by_slice[key] = {
                "start_ms": unit["start_ms"],
                "end_ms": unit["end_ms"],
                "label_a": unit["label_a"],
                "label_b": unit["label_b"],
                "new_voice_ms": 0,
                "old_voice_ms": 0,
                "total_ms": 0,
            }
        weight_ms = unit["end_ms"] - unit["start_ms"]
        agg["total_ms"] += weight_ms
        if unit["pred_new"] == VOICE:
            agg["new_voice_ms"] += weight_ms
        if unit["pred_old"] == VOICE:
            agg["old_voice_ms"] += weight_ms
        agg["end_ms"] = unit["end_ms"]
    pending = sorted(pending_by_slice.values(), key=lambda p: p["start_ms"])
    return base, pending


def _pending_effect(item: dict) -> dict:
    """待裁分歧裁成两标签时，对每版 tp/fp/fn 的增量。

    区间内预测并不恒定，因此先算「两版在该区间各自判为有人声的毫秒数」
    new_voice_ms / old_voice_ms：
    - 裁成有人声：该版判人声的毫秒记 TP，其余记 FN；
    - 裁成无人声：该版判人声的毫秒记 FP，其余不影响。
    """
    total = item["total_ms"]
    return {
        SIDE_NEW: {
            VOICE: {"tp": item["new_voice_ms"], "fp": 0,
                    "fn": total - item["new_voice_ms"]},
            SILENCE: {"tp": 0, "fp": item["new_voice_ms"], "fn": 0},
        },
        SIDE_OLD: {
            VOICE: {"tp": item["old_voice_ms"], "fp": 0,
                    "fn": total - item["old_voice_ms"]},
            SILENCE: {"tp": 0, "fp": item["old_voice_ms"], "fn": 0},
        },
    }


def _totals(base: _Base, effects: list[dict], bits: int) -> dict:
    """bits 第 i 位为 1 表示第 i 处待裁分歧裁成「有人声」。"""
    totals = {
        side: {"tp": base.tp[side], "fp": base.fp[side], "fn": base.fn[side]}
        for side in (SIDE_NEW, SIDE_OLD)
    }
    for i, effect in enumerate(effects):
        label = VOICE if (bits >> i) & 1 else SILENCE
        for side in (SIDE_NEW, SIDE_OLD):
            for key in ("tp", "fp", "fn"):
                totals[side][key] += effect[side][label][key]
    return totals


def _base_totals(base: _Base) -> dict:
    """只看已有确定标签的累计量；待裁分歧尚未裁决，暂不计入。"""
    return {
        side: {"tp": base.tp[side], "fp": base.fp[side], "fn": base.fn[side]}
        for side in (SIDE_NEW, SIDE_OLD)
    }


def _outcome_code(totals: dict) -> int:
    new, old = totals[SIDE_NEW], totals[SIDE_OLD]
    f1_new = _f1(new["tp"], new["fp"], new["fn"])
    f1_old = _f1(old["tp"], old["fp"], old["fn"])
    if f1_new > f1_old:
        return OUTCOME_CODE[SIDE_NEW]
    if f1_old > f1_new:
        return OUTCOME_CODE[SIDE_OLD]
    return OUTCOME_CODE[SIDE_TIE]


def _metrics(base: _Base, totals: dict) -> dict:
    out = {"eligible_ms": base.eligible_ms, "comparable_ms": base.comparable_ms}
    for side in (SIDE_NEW, SIDE_OLD):
        t = totals[side]
        f1 = _f1(t["tp"], t["fp"], t["fn"])
        out[side] = {**t, "f1": f1, "f1_pct": _f1_pct(f1)}
    return out


@dataclass(frozen=True)
class ComparisonResult:
    """一次对比评估的结论与最优裁决计划。"""

    set_id: int
    metrics: dict                 # 当前已确定标签下的 F1（待裁分歧不计）
    pending_count: int
    conclusion: Optional[str]     # 无需再裁即可确定的结论
    recommendation: Optional[dict]
    max_further: Optional[int]    # 最坏还要裁几处（含推荐这一次）
    branches: list                # 推荐处的两个分支各自结果
    blocked_reason: Optional[str]


def evaluate_comparison(payload: dict) -> ComparisonResult:
    """评估两版预测。

    - 可评时段 = 双方都有标签的毫秒；未裁分歧无法给单一金标，暂不计分。
    - 若余下待裁分歧「怎么裁都同一结论」，直接给结论（最坏再裁 0 处）。
    - 否则在待裁分歧上搜索：每裁一处后都可按结果改选下一处，取最坏情况下
      总次数最少的方案；并列时按时间取靠前的一处。
    """
    set_id = payload["set_id"]
    units = comparison_units(payload["slices"], payload["pred_old"], payload["pred_new"])
    base, pending = _split_units(units)
    effects = [_pending_effect(p) for p in pending]
    n = len(pending)
    current = _metrics(base, _base_totals(base))

    if base.comparable_ms <= 0:
        return ComparisonResult(
            set_id=set_id, metrics=current, pending_count=n,
            conclusion=None, recommendation=None, max_further=None, branches=[],
            blocked_reason="两名标注员没有共同标注的时段（全段至少一侧缺标），没有可评时段。",
        )
    if n > MAX_PENDING:
        return ComparisonResult(
            set_id=set_id, metrics=current, pending_count=n,
            conclusion=None, recommendation=None, max_further=None, branches=[],
            blocked_reason=(
                f"待裁分歧有 {n} 处，超过上限 {MAX_PENDING} 处，未做裁决顺序搜索。"
                "可在时间轴逐处裁决；待裁分歧减少后会自动给出结论或推荐。"
            ),
        )

    full = [_outcome_code(_totals(base, effects, bits)) for bits in range(1 << n)]

    if n == 0:
        return ComparisonResult(
            set_id=set_id, metrics=current, pending_count=0,
            conclusion=CODE_OUTCOME[full[0]], recommendation=None,
            max_further=0, branches=[], blocked_reason=None,
        )

    solver = _Solver(n, full)
    conclusion = solver.root_outcome()
    if conclusion is not None:
        # 余下各处怎么裁都同一结论
        return ComparisonResult(
            set_id=set_id, metrics=current, pending_count=n,
            conclusion=conclusion, recommendation=None,
            max_further=0, branches=[], blocked_reason=None,
        )
    cost = solver.solve(0, 0)

    best = solver.best_first_move()
    idx = best["pick"]
    item = pending[idx]
    recommendation = {
        "index": idx,
        "start_ms": item["start_ms"],
        "end_ms": item["end_ms"],
        "label_a": item["label_a"],
        "label_b": item["label_b"],
        "new_voice_ms": item["new_voice_ms"],
        "old_voice_ms": item["old_voice_ms"],
        "total_ms": item["total_ms"],
    }
    return ComparisonResult(
        set_id=set_id, metrics=current, pending_count=n,
        conclusion=None, recommendation=recommendation,
        max_further=cost, branches=best["branches"],
        blocked_reason=None,
    )

class _Solver:
    """待裁分歧上的最优决策树搜索。

    结论只取决于每处最终裁成什么，所以用两个掩码表示状态：
    done = 已裁分歧位，voice = 已裁为「有人声」的位；其余位仍待裁。
    solve 返回「该状态起最坏还需再裁几处」（0 表示已能下结论）。

    每裁一处后都能按结果改选下一处，因此：对每个候选先裁项，分别递归
    两种结果，取「1 + 两种结果的最坏余量」的最小值。若在某个状态上存在
    一个先裁项使两种结果都立刻确定结论，则最坏再裁 1 处。
    """

    def __init__(self, n: int, full: list[int]):
        self.n = n
        self.full = full
        self._cache: dict[tuple[int, int], int] = {}
        self._determined_cache: dict[tuple[int, int], Optional[str]] = {}

    def root_outcome(self) -> Optional[str]:
        """全部待裁分歧都未裁时，余下怎么裁是否同一结论。"""
        return self._outcome(0, 0)

    def _outcome(self, done: int, voice: int) -> Optional[str]:
        """该部分赋值下，余下怎么裁是否都同一结论；是则返回结论。"""
        key = (done, voice)
        cached = self._determined_cache.get(key)
        if cached is not None or key in self._determined_cache:
            return cached
        unknown = [i for i in range(self.n) if not (done >> i) & 1]
        first = None
        for sub in range(1 << len(unknown)):
            bits = voice
            for j, idx in enumerate(unknown):
                if (sub >> j) & 1:
                    bits |= 1 << idx
            code = self.full[bits]
            if first is None:
                first = code
            elif code != first:
                self._determined_cache[key] = None
                return None
        result = CODE_OUTCOME[first] if first is not None else None
        self._determined_cache[key] = result
        return result

    def solve(self, done: int, voice: int) -> int:
        """该状态起最坏还需再裁几处（不含已裁）。0 表示已能下结论。"""
        key = (done, voice)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if self._outcome(done, voice) is not None:
            self._cache[key] = 0
            return 0

        unknown = [i for i in range(self.n) if not (done >> i) & 1]
        best = None
        for idx in unknown:
            next_done = done | (1 << idx)
            worst = 0
            for bit in (0, 1):
                next_voice = voice | (1 << idx) if bit else voice
                worst = max(worst, self.solve(next_done, next_voice))
            candidate = 1 + worst
            if best is None or candidate < best:
                best = candidate
                if best == 1:
                    break  # 已是最小可能
        result = best if best is not None else 0
        self._cache[key] = result
        return result

    def best_first_move(self) -> dict:
        best_pick = None
        best_worst = None
        for idx in range(self.n):
            worst = 0
            for bit in (0, 1):
                next_done = 1 << idx
                next_voice = 1 << idx if bit else 0
                worst = max(worst, self.solve(next_done, next_voice))
            total = 1 + worst
            if best_worst is None or total < best_worst:
                best_worst, best_pick = total, idx
        branches = []
        for bit in (0, 1):
            next_done = 1 << best_pick
            next_voice = 1 << best_pick if bit else 0
            outcome = self._outcome(next_done, next_voice)
            branches.append(
                {
                    "label": VOICE if bit else SILENCE,
                    "label_cn": LABEL_CN[VOICE if bit else SILENCE],
                    "conclusion": outcome,
                    "conclusion_cn": OUTCOME_CN[outcome] if outcome else None,
                    "further": self.solve(next_done, next_voice),
                }
            )
        return {"pick": best_pick, "worst": best_worst, "branches": branches}
