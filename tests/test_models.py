"""领域逻辑自测：不依赖 HTTP，直接用临时 SQLite 跑 models 层。

运行：python -m unittest -v tests.test_models
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from app import models
from app.db import SCHEMA


def make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(tempfile.mktemp(suffix=".sqlite3"))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def rows(conn, job_id, annotator, version):
    return conn.execute(
        "SELECT start_ms, end_ms, label FROM annotation"
        " WHERE job_id=? AND annotator=? AND version=? ORDER BY start_ms",
        (job_id, annotator, version),
    ).fetchall()


def active_adj(conn, job_id):
    return [
        (r["start_ms"], r["end_ms"], r["label"], r["basis_a"], r["basis_b"])
        for r in conn.execute(
            "SELECT * FROM adjudication WHERE job_id=? AND active=1 ORDER BY start_ms",
            (job_id,),
        )
    ]


def void_count(conn, job_id):
    return conn.execute(
        "SELECT COUNT(*) c FROM adjudication WHERE job_id=? AND active=0", (job_id,)
    ).fetchone()["c"]


class CsvAndValidationTests(unittest.TestCase):
    def test_parse_with_and_without_header(self):
        with_header = "start_ms,end_ms,label\n0,10,有人声\n10,20,无人声\n"
        without = "0,10,voice\n10,20,silence\n"
        self.assertEqual(
            models.parse_csv_text(with_header),
            [(0, 10, models.VOICE), (10, 20, models.SILENCE)],
        )
        self.assertEqual(
            models.parse_csv_text(without),
            [(0, 10, models.VOICE), (10, 20, models.SILENCE)],
        )

    def test_empty_file_is_all_missing(self):
        self.assertEqual(models.parse_csv_text(""), [])
        self.assertEqual(models.parse_csv_text("\n  \n"), [])

    def test_invalid_label(self):
        with self.assertRaises(models.ValidationError):
            models.parse_csv_text("0,10,噪声\n")

    def test_wrong_column_count(self):
        with self.assertRaises(models.ValidationError):
            models.parse_csv_text("0,10,有人声,多余\n")

    def test_non_integer_bound(self):
        with self.assertRaises(models.ValidationError):
            models.parse_csv_text("0,x,有人声\n")

    def test_overlap_rejected(self):
        with self.assertRaises(models.ValidationError):
            models.validate_rows([(0, 10, models.VOICE), (5, 20, models.SILENCE)], 100)

    def test_touching_intervals_allowed(self):
        out = models.validate_rows([(0, 10, models.VOICE), (10, 20, models.SILENCE)], 100)
        self.assertEqual(len(out), 2)

    def test_out_of_range_rejected(self):
        for bad in [(-1, 10, models.VOICE), (90, 101, models.VOICE), (10, 10, models.SILENCE)]:
            with self.assertRaises(models.ValidationError):
                models.validate_rows([bad], 100)

    def test_bad_duration(self):
        with self.assertRaises(models.ValidationError):
            models.validate_rows([], 0)


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()

    def tearDown(self):
        self.conn.close()

    def _job(self):
        a = [(0, 2000, models.VOICE), (2000, 4000, models.SILENCE),
             (4000, 6000, models.VOICE), (6000, 9000, models.SILENCE)]
        b = [(0, 2000, models.VOICE), (2000, 4000, models.VOICE),
             (6000, 8000, models.SILENCE), (8000, 10000, models.VOICE)]
        job_id = models.create_job(self.conn, "t", 10000, a, b)
        self.conn.commit()
        return job_id

    def test_slice_states_and_missing_is_not_silence(self):
        job_id = self._job()
        job = models.get_job(self.conn, job_id)
        slices = models.build_view(self.conn, job)
        # 0-2000 agreed voice；2000-4000 conflict；4000-6000 A 有 B 缺 -> missing；
        # 6000-8000 agreed silence；8000-9000 conflict；9000-10000 B 有 A 缺 -> missing
        self.assertEqual(
            [(s["start_ms"], s["end_ms"], s["state"]) for s in slices],
            [(0, 2000, models.AGREED), (2000, 4000, models.CONFLICT),
             (4000, 6000, models.MISSING), (6000, 8000, models.AGREED),
             (8000, 9000, models.CONFLICT), (9000, 10000, models.MISSING)],
        )
        missing = [s for s in slices if s["state"] == models.MISSING]
        self.assertTrue(all(s["result"] is None for s in missing))

    def test_gold_blocked_until_all_determined(self):
        job_id = self._job()
        job = models.get_job(self.conn, job_id)
        slices = models.build_view(self.conn, job)
        self.assertFalse(models.gold_ready(slices))
        with self.assertRaises(models.ValidationError):
            models.gold_csv(slices)

    def test_gold_after_adjucation_but_missing_still_blocks(self):
        job_id = self._job()
        job = models.get_job(self.conn, job_id)
        # 裁决两处分歧
        models.adjudicate(self.conn, job_id, 2000, 4000, models.SILENCE, 1, 1)
        models.adjudicate(self.conn, job_id, 8000, 9000, models.VOICE, 1, 1)
        self.conn.commit()
        job = models.get_job(self.conn, job_id)
        slices = models.build_view(self.conn, job)
        # 缺标仍在 -> 仍不能出金标
        self.assertFalse(models.gold_ready(slices))

    def test_full_coverage_then_gold_merges_adjacent_same_labels(self):
        # 两人全段标注：0-30 一致有人声；30-50 分歧；50-100 一致无人声
        a = [(0, 50, models.VOICE), (50, 100, models.SILENCE)]
        b = [(0, 30, models.VOICE), (30, 50, models.SILENCE), (50, 100, models.SILENCE)]
        job_id = models.create_job(self.conn, "full", 100, a, b)
        self.conn.commit()
        models.adjudicate(self.conn, job_id, 30, 50, models.SILENCE, 1, 1)
        self.conn.commit()
        job = models.get_job(self.conn, job_id)
        slices = models.build_view(self.conn, job)
        self.assertTrue(models.gold_ready(slices))
        csv_text = models.gold_csv(slices)
        self.assertIn("start_ms,end_ms,label", csv_text)
        # 30-50 与 50-100 都是无人声，应合并为 30-100
        self.assertIn("30,100,无人声", csv_text)
        self.assertIn("0,30,有人声", csv_text)


class AdjudicationAndReplacementTests(unittest.TestCase):
    def setUp(self):
        self.conn = make_conn()
        a = [(0, 2000, models.VOICE), (2000, 4000, models.SILENCE),
             (4000, 6000, models.VOICE), (6000, 9000, models.SILENCE)]
        b = [(0, 2000, models.VOICE), (2000, 4000, models.VOICE),
             (6000, 8000, models.SILENCE), (8000, 10000, models.VOICE)]
        self.job_id = models.create_job(self.conn, "t", 10000, a, b)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_adjudication_stored_with_basis(self):
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        self.conn.commit()
        self.assertEqual(
            active_adj(self.conn, self.job_id),
            [(2000, 4000, models.SILENCE, models.SILENCE, models.VOICE)],
        )

    def test_adjudicate_non_conflict_rejected(self):
        with self.assertRaises(models.ValidationError):
            models.adjudicate(self.conn, self.job_id, 0, 2000, models.VOICE, 1, 1)

    def test_stale_adjudication_rejected(self):
        # 页面停留在版本 1/1，但表已换到版本 2/1
        models.replace_table(
            self.conn, self.job_id, "A",
            [(0, 2000, models.VOICE)],
            1, 1,
        )
        self.conn.commit()
        with self.assertRaises(models.StaleVersionError):
            models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)

    def test_replace_keeps_ruling_when_basis_unchanged_even_if_split(self):
        # 先裁决 2000-4000（A 无人声 vs B 有人声）-> 无人声
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        self.conn.commit()
        # 换 A 表：把 2000-4000 无人声切成 2000-3000 无人声 + 3000-4000 有人声。
        # 2000-3000 双方原判（A 无人声/B 有人声）没变 -> 裁决保留；
        # 3000-4000 依据变成 voice/voice 且自动一致 -> 旧裁决该部分作废。
        new_a = [
            (0, 2000, models.VOICE),
            (2000, 3000, models.SILENCE),
            (3000, 4000, models.VOICE),
            (4000, 6000, models.VOICE),
            (6000, 9000, models.SILENCE),
        ]
        models.replace_table(self.conn, self.job_id, "A", new_a, 1, 1)
        self.conn.commit()
        self.assertEqual(
            active_adj(self.conn, self.job_id),
            [(2000, 3000, models.SILENCE, models.SILENCE, models.VOICE)],
        )
        self.assertEqual(void_count(self.conn, self.job_id), 1)
        job = models.get_job(self.conn, self.job_id)
        self.assertEqual(job["version_a"], 2)
        # 新时间轴上 3000-4000 自动一致
        slices = models.build_view(self.conn, job)
        sl = next(s for s in slices if s["start_ms"] == 3000)
        self.assertEqual(sl["state"], models.AGREED)
        self.assertEqual(sl["result"], models.VOICE)

    def test_replace_voids_ruling_when_basis_changes(self):
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        self.conn.commit()
        # A 把该段改成有人声 -> 与 B 一致，分歧消失，裁决作废且不保留
        new_a = [
            (0, 4000, models.VOICE),
            (4000, 6000, models.VOICE),
            (6000, 9000, models.SILENCE),
        ]
        models.replace_table(self.conn, self.job_id, "A", new_a, 1, 1)
        self.conn.commit()
        self.assertEqual(active_adj(self.conn, self.job_id), [])
        self.assertEqual(void_count(self.conn, self.job_id), 1)

    def test_voided_ruling_not_restored_when_original_table_comes_back(self):
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        self.conn.commit()
        # 第一次换表使依据变化 -> 作废
        changed = [
            (0, 4000, models.VOICE),
            (4000, 6000, models.VOICE),
            (6000, 9000, models.SILENCE),
        ]
        models.replace_table(self.conn, self.job_id, "A", changed, 1, 1)
        self.conn.commit()
        self.assertEqual(active_adj(self.conn, self.job_id), [])
        # 换回最初的 A 表（与 a_v3_restore 相同）：分歧重新出现，但作废裁决不恢复
        original = [
            (0, 2000, models.VOICE), (2000, 4000, models.SILENCE),
            (4000, 6000, models.VOICE), (6000, 9000, models.SILENCE),
        ]
        job = models.get_job(self.conn, self.job_id)
        models.replace_table(
            self.conn, self.job_id, "A", original, job["version_a"], job["version_b"]
        )
        self.conn.commit()
        self.assertEqual(active_adj(self.conn, self.job_id), [])
        # 第二次换表时已无有效裁决，作废记录不新增，累计仍是 1 条且永不恢复
        self.assertEqual(void_count(self.conn, self.job_id), 1)
        job = models.get_job(self.conn, self.job_id)
        slices = models.build_view(self.conn, job)
        conflict = next(s for s in slices if s["start_ms"] == 2000)
        self.assertEqual(conflict["state"], models.CONFLICT)
        self.assertIsNone(conflict["result"])

    def test_invalid_new_table_changes_nothing(self):
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        self.conn.commit()
        before_ann = rows(self.conn, self.job_id, "A", 1)
        before_adj = active_adj(self.conn, self.job_id)
        bad = [(0, 5000, models.VOICE), (4000, 6000, models.VOICE)]  # 重叠
        with self.assertRaises(models.ValidationError):
            models.replace_table(self.conn, self.job_id, "A", bad, 1, 1)
        self.conn.rollback()
        job = models.get_job(self.conn, self.job_id)
        self.assertEqual(job["version_a"], 1)
        self.assertEqual(
            [tuple(r) for r in rows(self.conn, self.job_id, "A", 1)],
            [tuple(r) for r in before_ann],
        )
        self.assertEqual(active_adj(self.conn, self.job_id), before_adj)

    def test_out_of_range_new_table_changes_nothing(self):
        bad = [(0, 20000, models.VOICE)]  # 超出 10000ms 录音
        with self.assertRaises(models.ValidationError):
            models.replace_table(self.conn, self.job_id, "A", bad, 1, 1)
        self.conn.rollback()
        job = models.get_job(self.conn, self.job_id)
        self.assertEqual(job["version_a"], 1)

    def test_stale_replace_rejected(self):
        models.replace_table(
            self.conn, self.job_id, "A",
            [(0, 2000, models.VOICE)], 1, 1,
        )
        self.conn.commit()
        # 旧页面（版本 1/1）再次提交
        with self.assertRaises(models.StaleVersionError):
            models.replace_table(
                self.conn, self.job_id, "B",
                [(0, 2000, models.VOICE)], 1, 1,
            )

    def test_missing_side_treated_as_missing_not_silence(self):
        # 换成 B 全段标注后，再看 A 缺标位置仍是 missing 而不是 silence
        full_b = [
            (0, 2000, models.VOICE), (2000, 4000, models.VOICE),
            (6000, 8000, models.SILENCE),
            (8000, 9000, models.VOICE), (9000, 10000, models.SILENCE),
        ]
        models.replace_table(self.conn, self.job_id, "B", full_b, 1, 1)
        self.conn.commit()
        job = models.get_job(self.conn, self.job_id)
        slices = models.build_view(self.conn, job)
        states = {(s["start_ms"], s["end_ms"]): s["state"] for s in slices}
        self.assertEqual(states[(4000, 6000)], models.MISSING)
        self.assertEqual(states[(9000, 10000)], models.MISSING)

    def test_rereplace_keeps_only_still_matching_part(self):
        # 裁决 2000-4000 -> silence
        models.adjudicate(self.conn, self.job_id, 2000, 4000, models.SILENCE, 1, 1)
        # 换 B：2000-3000 改成 silence（与 A 一致，分歧消失），3000-4000 仍 voice
        new_b = [
            (0, 2000, models.VOICE), (2000, 3000, models.SILENCE),
            (3000, 4000, models.VOICE),
            (6000, 8000, models.SILENCE), (8000, 10000, models.VOICE),
        ]
        models.replace_table(self.conn, self.job_id, "B", new_b, 1, 1)
        self.conn.commit()
        # 仅 3000-4000 原判依据不变（A silence / B voice），裁决保留在这部分
        self.assertEqual(
            active_adj(self.conn, self.job_id),
            [(3000, 4000, models.SILENCE, models.SILENCE, models.VOICE)],
        )


if __name__ == "__main__":
    unittest.main()
