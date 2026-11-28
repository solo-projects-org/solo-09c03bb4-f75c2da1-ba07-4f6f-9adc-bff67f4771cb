"""HTTP 层自测：用 Flask test client 走完整页面流程。

运行：python -m unittest -v tests.test_routes
"""
from __future__ import annotations

import io
import tempfile
import unittest

from app import create_app


def csv_upload(content: str):
    return (io.BytesIO(content.encode("utf-8")), "x.csv")


A_V1 = "start_ms,end_ms,label\n0,2000,有人声\n2000,4000,无人声\n4000,6000,有人声\n6000,9000,无人声\n"
B_V1 = "start_ms,end_ms,label\n0,2000,有人声\n2000,4000,有人声\n6000,8000,无人声\n8000,10000,有人声\n"


class RouteFlowTests(unittest.TestCase):
    def setUp(self):
        self.db_path = tempfile.mktemp(suffix=".sqlite3")
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def _create(self, a=A_V1, b=B_V1, duration=10000):
        return self.client.post(
            "/jobs/new",
            data={
                "name": "http-test",
                "duration_ms": str(duration),
                "csv_a": csv_upload(a),
                "csv_b": csv_upload(b),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_pages_render(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        resp = self._create()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("统一时间轴", resp.get_data(as_text=True))
        self.assertIn("双方一致", resp.get_data(as_text=True))
        self.assertIn("缺标", resp.get_data(as_text=True))

    def test_invalid_create_flashes_and_writes_nothing(self):
        resp = self.client.post(
            "/jobs/new",
            data={
                "name": "bad",
                "duration_ms": "100",
                "csv_a": csv_upload("0,50,有人声\n40,100,无人声\n"),  # 重叠
                "csv_b": csv_upload("0,100,有人声\n"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("建任务失败", resp.get_data(as_text=True))
        with self.app.app_context():
            from app.db import get_db
            count = get_db().execute("SELECT COUNT(*) c FROM job").fetchone()["c"]
            self.assertEqual(count, 0)

    def test_full_flow_adjudicate_replace_stale_and_gold(self):
        self._create()
        # 1) 裁决 2000-4000 的分歧
        resp = self.client.post(
            "/jobs/1/adjudicate",
            data={"start_ms": "2000", "end_ms": "4000", "label": "无人声",
                  "version_a": "1", "version_b": "1"},
            follow_redirects=True,
        )
        self.assertIn("已对 [2000, 4000) 作出裁决", resp.get_data(as_text=True))

        # 2) 缺标存在时金标下载被拒（重定向回详情页）
        resp = self.client.get("/jobs/1/gold.csv")
        self.assertEqual(resp.status_code, 302)

        # 3) 旧页面（版本 1/1）在换表之后再提交裁决 -> 退回
        a_v2 = ("start_ms,end_ms,label\n0,2000,有人声\n2000,3000,无人声\n"
                "3000,4000,有人声\n4000,6000,有人声\n6000,9000,无人声\n")
        resp = self.client.post(
            "/jobs/1/replace",
            data={"annotator": "A", "version_a": "1", "version_b": "1",
                  "csv_new": csv_upload(a_v2)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("已更新", resp.get_data(as_text=True))
        # 裁决只保留在 2000-3000（原判未变的部分）
        with self.app.app_context():
            from app.db import get_db
            active = get_db().execute(
                "SELECT start_ms, end_ms FROM adjudication WHERE job_id=1 AND active=1"
            ).fetchall()
            self.assertEqual([(r["start_ms"], r["end_ms"]) for r in active], [(2000, 3000)])

        resp = self.client.post(
            "/jobs/1/adjudicate",
            data={"start_ms": "8000", "end_ms": "9000", "label": "有人声",
                  "version_a": "1", "version_b": "1"},  # 旧版本号
            follow_redirects=True,
        )
        self.assertIn("表已换新", resp.get_data(as_text=True))

        # 4) 无效新表不改数据
        resp = self.client.post(
            "/jobs/1/replace",
            data={"annotator": "A", "version_a": "2", "version_b": "1",
                  "csv_new": csv_upload("0,99999,有人声\n")},  # 超出时长
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("新表无效", resp.get_data(as_text=True))
        with self.app.app_context():
            from app.db import get_db
            ver = get_db().execute("SELECT version_a FROM job WHERE id=1").fetchone()["version_a"]
            self.assertEqual(ver, 2)

    def test_gold_download_when_fully_determined(self):
        # 两侧全段覆盖：0-30 一致有人声；30-50 分歧；50-100 一致无人声
        a = "start_ms,end_ms,label\n0,50,有人声\n50,100,无人声\n"
        b = "start_ms,end_ms,label\n0,30,有人声\n30,50,无人声\n50,100,无人声\n"
        self._create(a=a, b=b, duration=100)
        # 就绪前拒绝
        self.assertEqual(self.client.get("/jobs/1/gold.csv").status_code, 302)
        resp = self.client.post(
            "/jobs/1/adjudicate",
            data={"start_ms": "30", "end_ms": "50", "label": "无人声",
                  "version_a": "1", "version_b": "1"},
            follow_redirects=True,
        )
        self.assertIn("下载金标 CSV", resp.get_data(as_text=True))
        gold = self.client.get("/jobs/1/gold.csv")
        self.assertEqual(gold.status_code, 200)
        self.assertEqual(gold.mimetype, "text/csv")
        text = gold.get_data(as_text=True)
        # BOM + 表头 + 合并后的两行金标
        self.assertTrue(text.startswith("﻿"))
        self.assertIn("0,30,有人声", text)
        self.assertIn("30,100,无人声", text)

    def test_demo_button(self):
        resp = self.client.post("/jobs/demo", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("示例录音", resp.get_data(as_text=True))

    def test_404_for_unknown_job(self):
        self.assertEqual(self.client.get("/jobs/999").status_code, 404)


if __name__ == "__main__":
    unittest.main()


A_FULL = "start_ms,end_ms,label\n0,200,有人声\n200,400,无人声\n400,700,有人声\n700,1000,无人声\n"
B_FULL = "start_ms,end_ms,label\n0,200,有人声\n200,400,有人声\n400,700,无人声\n700,1000,无人声\n"


class PredictionRouteTests(unittest.TestCase):
    def setUp(self):
        self.db_path = tempfile.mktemp(suffix=".sqlite3")
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()
        self.client.post(
            "/jobs/new",
            data={
                "name": "pred-test",
                "duration_ms": "1000",
                "csv_a": csv_upload(A_FULL),
                "csv_b": csv_upload(B_FULL),
            },
            content_type="multipart/form-data",
        )

    def _upload(self, old: str, new: str, follow=True):
        return self.client.post(
            "/jobs/1/predictions",
            data={"csv_old": csv_upload(old), "csv_new": csv_upload(new)},
            content_type="multipart/form-data",
            follow_redirects=follow,
        )

    def _stored(self):
        with self.app.app_context():
            from app.db import get_db
            return get_db().execute(
                "SELECT p.version, p.start_ms, p.end_ms, p.label FROM prediction p"
                " JOIN prediction_set s ON s.id = p.set_id"
                " WHERE s.job_id = 1 ORDER BY p.version, p.start_ms"
            ).fetchall()

    def test_upload_shows_evaluation_and_recommendation(self):
        old = "0,200,有人声\n200,400,无人声\n400,700,有人声\n700,1000,无人声\n"
        new = "0,200,有人声\n200,400,有人声\n400,700,有人声\n700,1000,无人声\n"
        resp = self._upload(old, new)
        html = resp.get_data(as_text=True)
        self.assertIn("新旧两版人声检测对比", html)
        self.assertIn("建议下一处裁决：[200, 400)", html)
        self.assertIn("最坏还要裁 1 处", html)
        self.assertIn("100.00%", html)

    def test_reload_reevaluates_without_reupload_after_adjudication(self):
        old = "0,200,有人声\n200,400,无人声\n400,700,有人声\n700,1000,无人声\n"
        new = "0,200,有人声\n200,400,有人声\n400,700,有人声\n700,1000,无人声\n"
        self._upload(old, new)
        resp = self.client.post(
            "/jobs/1/adjudicate",
            data={"start_ms": "200", "end_ms": "400", "label": "voice",
                  "version_a": "1", "version_b": "1"},
            follow_redirects=True,
        )
        self.assertIn("结论：新版更准", resp.get_data(as_text=True))
        # 刷新详情页仍是同一结论，且预测仍在
        resp = self.client.get("/jobs/1")
        self.assertIn("结论：新版更准", resp.get_data(as_text=True))
        self.assertEqual(len(self._stored()), 8)  # 4 + 4 条预测区间

    def test_invalid_pair_keeps_previous_pair_and_no_partial_write(self):
        old = "0,200,有人声\n200,400,无人声\n400,700,有人声\n700,1000,无人声\n"
        new = "0,200,有人声\n200,400,有人声\n400,700,有人声\n700,1000,无人声\n"
        self._upload(old, new)
        before = [tuple(r) for r in self._stored()]
        # 旧版换成合法新内容、新版只覆盖一半 -> 整批拒绝
        resp = self._upload(
            "0,1000,无人声\n",
            "0,500,有人声\n",  # 未覆盖 500-1000
        )
        html = resp.get_data(as_text=True)
        self.assertIn("预测上传无效", html)
        self.assertIn("仍沿用上次的两份", html)
        self.assertEqual([tuple(r) for r in self._stored()], before)

    def test_missing_one_file_keeps_previous_pair(self):
        old = "0,1000,有人声\n"
        self._upload(old, old)
        before = [tuple(r) for r in self._stored()]
        resp = self.client.post(
            "/jobs/1/predictions",
            data={"csv_old": csv_upload(old)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("请同时上传旧版与新版", resp.get_data(as_text=True))
        self.assertEqual([tuple(r) for r in self._stored()], before)

    def test_without_predictions_page_still_renders(self):
        resp = self.client.get("/jobs/1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("尚未上传两版预测", resp.get_data(as_text=True))

    def test_prediction_boundaries_split_slices_for_scoring(self):
        # 标注一致块 0-400 有人声；预测在 200 处切换，必须在单元内分开计分。
        a = "0,400,有人声\n400,1000,无人声\n"
        b = "0,400,有人声\n400,1000,无人声\n"
        self.client.post(
            "/jobs/new",
            data={"name": "split", "duration_ms": "1000",
                  "csv_a": csv_upload(a), "csv_b": csv_upload(b)},
            content_type="multipart/form-data",
        )
        old = "0,200,有人声\n200,400,无人声\n400,1000,无人声\n"
        new = "0,400,有人声\n400,1000,无人声\n"
        resp = self.client.post(
            "/jobs/2/predictions",
            data={"csv_old": csv_upload(old), "csv_new": csv_upload(new)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        # 旧版 TP=200, FN=200 -> F1=2·200/(2·200+0+200)=66.67%；新版 TP=400 -> 100%
        self.assertIn("结论：新版更准", html)
        self.assertIn("66.67%", html)
        self.assertIn("100.00%", html)


class PredictionConstraintTests(unittest.TestCase):
    def setUp(self):
        self.db_path = tempfile.mktemp(suffix=".sqlite3")
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()

    def test_no_comparable_period_message(self):
        # A 与 B 完全没有交集：A 只标 0-400，B 只标 400-1000
        a = "0,400,有人声\n"
        b = "400,1000,无人声\n"
        self.client.post(
            "/jobs/new",
            data={"name": "no-overlap", "duration_ms": "1000",
                  "csv_a": csv_upload(a), "csv_b": csv_upload(b)},
            content_type="multipart/form-data",
        )
        pred = "0,1000,有人声\n"
        resp = self.client.post(
            "/jobs/1/predictions",
            data={"csv_old": csv_upload(pred), "csv_new": csv_upload(pred)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("暂不能比较", resp.get_data(as_text=True))
        self.assertIn("没有可评时段", resp.get_data(as_text=True))

    def test_more_than_ten_pending_message(self):
        # 11 处待裁分歧；双方都覆盖整段，便于预测上传
        a_parts, b_parts = [], []
        for i in range(11):
            a_parts.append(f"{i * 100},{i * 100 + 100},有人声")
            b_parts.append(f"{i * 100},{i * 100 + 100},无人声")
        a = "start_ms,end_ms,label\n" + "\n".join(a_parts) + "\n"
        b = "start_ms,end_ms,label\n" + "\n".join(b_parts) + "\n"
        self.client.post(
            "/jobs/new",
            data={"name": "many", "duration_ms": "1100",
                  "csv_a": csv_upload(a), "csv_b": csv_upload(b)},
            content_type="multipart/form-data",
        )
        pred = "start_ms,end_ms,label\n0,1100,有人声\n"
        resp = self.client.post(
            "/jobs/1/predictions",
            data={"csv_old": csv_upload(pred), "csv_new": csv_upload(pred)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        html = resp.get_data(as_text=True)
        self.assertIn("暂不能比较", html)
        self.assertIn("超过上限 10 处", html)
        self.assertNotIn("建议下一处裁决", html)
