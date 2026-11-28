"""Flask 路由：任务列表、校对页、建任务、换表、裁决、金标下载、预测对比。"""
from __future__ import annotations

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import models
from .db import get_db, transaction

bp = Blueprint("main", __name__)


def _int_arg(name: str) -> int:
    raw = request.form.get(name, "").strip()
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise models.ValidationError(f"{name} 必须是整数毫秒") from exc


@bp.route("/")
def index():
    conn = get_db()
    jobs = conn.execute(
        "SELECT j.*,"
        " (SELECT COUNT(*) FROM adjudication a WHERE a.job_id = j.id AND a.active = 1) AS active_adj,"
        " (SELECT COUNT(*) FROM adjudication a WHERE a.job_id = j.id AND a.active = 0) AS void_adj"
        " FROM job j ORDER BY j.id DESC"
    ).fetchall()
    info = []
    for job in jobs:
        slices = models.build_view(conn, job)
        info.append(
            {
                "row": job,
                "total": len(slices),
                "agreed": sum(s["state"] == models.AGREED for s in slices),
                "conflict": sum(s["state"] == models.CONFLICT for s in slices),
                "missing": sum(s["state"] == models.MISSING for s in slices),
                "pending_conflict": sum(
                    s["state"] == models.CONFLICT and s["result"] is None for s in slices
                ),
                "ready": models.gold_ready(slices),
            }
        )
    return render_template("index.html", jobs=info)


@bp.route("/jobs/new", methods=["POST"])
def new_job():
    conn = get_db()
    duration_ms = _int_arg("duration_ms")
    name = request.form.get("name", "").strip()
    file_a = request.files.get("csv_a")
    file_b = request.files.get("csv_b")
    if not file_a or not file_b or not file_a.filename or not file_b.filename:
        flash("请同时上传两名标注员（A/B）的 CSV", "error")
        return redirect(url_for("main.index"))
    try:
        rows_a = models.parse_csv_text(models.decode_upload(file_a))
        rows_b = models.parse_csv_text(models.decode_upload(file_b))
        job_id = models.create_job(conn, name, duration_ms, rows_a, rows_b)
        conn.commit()
    except models.ValidationError as exc:
        conn.rollback()
        flash(f"建任务失败，未写入任何数据：{exc}", "error")
        return redirect(url_for("main.index"))
    flash(f"已创建任务 #{job_id}", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>/predictions", methods=["POST"])
def upload_predictions(job_id: int):
    """新旧两版预测一起上传；两份都有效才替换，否则保留上次成功上传的两份。"""
    conn = get_db()
    file_old = request.files.get("csv_old")
    file_new = request.files.get("csv_new")
    if not file_old or not file_new or not file_old.filename or not file_new.filename:
        flash("请同时上传旧版与新版预测 CSV", "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    try:
        # 两份都在同一事务内读取、解析、校验和写入：任一份无效时整批不落库，
        # 任务上仍保留上一次成功上传的两份。
        with transaction(conn):
            rows_old = models.parse_csv_text(models.decode_upload(file_old))
            rows_new = models.parse_csv_text(models.decode_upload(file_new))
            models.replace_predictions(conn, job_id, rows_old, rows_new)
    except models.ValidationError as exc:
        conn.rollback()
        flash(f"预测上传无效，未替换任何内容，仍沿用上次的两份：{exc}", "error")
    else:
        conn.commit()
        flash("两版预测已一起更新", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>")
def job_detail(job_id: int):
    conn = get_db()
    # 预测、标注与裁决在同一读事务里一次性取出，避免读到半更新的状态。
    with transaction(conn):
        try:
            job = models.get_job(conn, job_id)
        except models.ValidationError:
            abort(404)
        slices = models.build_view(conn, job)
        voided = conn.execute(
            "SELECT * FROM adjudication WHERE job_id = ? AND active = 0 ORDER BY id",
            (job_id,),
        ).fetchall()
        payload = models.attach_predictions(conn, job, slices=slices)
        comparison = (
            models.evaluate_comparison(payload) if payload is not None else None
        )
    stats = {
        "total": len(slices),
        "agreed": sum(s["state"] == models.AGREED for s in slices),
        "conflict": sum(s["state"] == models.CONFLICT for s in slices),
        "missing": sum(s["state"] == models.MISSING for s in slices),
        "pending": sum(
            s["state"] == models.CONFLICT and s["result"] is None for s in slices
        ),
        "ready": models.gold_ready(slices),
    }
    return render_template(
        "job.html",
        job=job,
        slices=slices,
        stats=stats,
        voided=voided,
        comparison=comparison,
        models=models,
    )


@bp.route("/jobs/<int:job_id>/replace", methods=["POST"])
def replace_table(job_id: int):
    conn = get_db()
    annotator = request.form.get("annotator", "")
    upload = request.files.get("csv_new")
    if not upload or not upload.filename:
        flash("请选择要替换的新 CSV", "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    try:
        expected_a = _int_arg("version_a")
        expected_b = _int_arg("version_b")
        new_rows = models.parse_csv_text(models.decode_upload(upload))
        models.replace_table(conn, job_id, annotator, new_rows, expected_a, expected_b)
        conn.commit()
    except models.StaleVersionError as exc:
        conn.rollback()
        flash(str(exc), "error")
    except models.ValidationError as exc:
        conn.rollback()
        flash(f"新表无效，原标注和裁决均未改动：{exc}", "error")
    else:
        flash(f"标注员 {annotator} 的表已更新；原判未变部分的裁决已保留，其余裁决已作废", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>/adjudicate", methods=["POST"])
def adjudicate(job_id: int):
    conn = get_db()
    try:
        start_ms = _int_arg("start_ms")
        end_ms = _int_arg("end_ms")
        label = models.parse_label(request.form.get("label", ""))
        expected_a = _int_arg("version_a")
        expected_b = _int_arg("version_b")
        models.adjudicate(conn, job_id, start_ms, end_ms, label, expected_a, expected_b)
        conn.commit()
    except models.StaleVersionError as exc:
        conn.rollback()
        flash(str(exc), "error")
    except models.ValidationError as exc:
        conn.rollback()
        flash(f"裁决未提交：{exc}", "error")
    else:
        flash(f"已对 [{start_ms}, {end_ms}) 作出裁决：{models.LABEL_CN[label]}", "ok")
    return redirect(url_for("main.job_detail", job_id=job_id))


@bp.route("/jobs/<int:job_id>/gold.csv")
def gold_download(job_id: int):
    conn = get_db()
    try:
        job = models.get_job(conn, job_id)
        slices = models.build_view(conn, job)
        body = models.gold_csv(slices)
    except models.ValidationError as exc:
        flash(str(exc), "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    filename = f"gold_job{job_id}_v{job['version_a']}-{job['version_b']}.csv"
    return Response(
        "﻿" + body,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@bp.route("/jobs/demo", methods=["POST"])
def create_demo():
    """用内置示例数据一键建任务，方便打开网页直接试换表与裁决。"""
    from pathlib import Path

    conn = get_db()
    base = Path(__file__).resolve().parent.parent / "samples"
    try:
        text_a = (base / "a_v1.csv").read_text(encoding="utf-8")
        text_b = (base / "b_v1.csv").read_text(encoding="utf-8")
        rows_a = models.parse_csv_text(text_a)
        rows_b = models.parse_csv_text(text_b)
        job_id = models.create_job(conn, "示例录音（可试换表/裁决）", 10000, rows_a, rows_b)
        conn.commit()
    except (OSError, models.ValidationError) as exc:
        conn.rollback()
        flash(f"示例创建失败：{exc}", "error")
        return redirect(url_for("main.index"))
    return redirect(url_for("main.job_detail", job_id=job_id))
