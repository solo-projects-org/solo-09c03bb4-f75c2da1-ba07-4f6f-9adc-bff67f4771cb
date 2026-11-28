"""领域逻辑：标注解析与校验、时间轴切片、裁决、换表保留、金标导出。

时间轴约定：区间均为 [start_ms, end_ms)，含起点、不含终点。
同一标注员的区间互不重叠，未被区间覆盖的位置即该标注员「缺标」。

切片（slice）：把两侧所有区间端点（含 0 与录音时长）排序后，相邻端点构成
的最小单元。每个切片内 A/B 两侧标签恒定，状态只有三种：
- agreed   两侧都标了且标签一致 -> 直接采用
- conflict 两侧都标了但标签不同 -> 需审核员裁决
- missing  至少一侧缺标        -> 仍算缺标，不能当成无人声
"""
from __future__ import annotations

import bisect
import csv
import io
import sqlite3
from dataclasses import dataclass
from typing import Optional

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
        f"DELETE FROM annotation WHERE job_id = ? AND annotator = ? AND version = ?",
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
