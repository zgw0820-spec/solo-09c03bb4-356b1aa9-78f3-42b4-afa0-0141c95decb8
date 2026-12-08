"""雨水井点 Shapefile 修复服务（FastAPI）。

上传 Point Shapefile 三件套（.shp/.shx/.dbf），服务端流式逐条修复：
- 可修复的坏点以 Null Shape 占原位，属性行与删除标记原样保留；
- 文件级损坏返回中文原因并拒绝导出；
- 修复结果页列出不可恢复的原记录号与原因，提供三件套 ZIP 下载。

问题清单按原记录号升序以 JSON Lines 落盘，查询与旧接口响应均按行流式输出；
内存占用只与分块大小有关，不随缺损条数增长。
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Iterator

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from .shapefile_repair import RepairError, repair_shapefile

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
JOB_ROOT = Path(os.environ.get("REPAIR_JOB_DIR", "/tmp/well_repair_jobs"))
JOB_TTL_SECONDS = 3600
MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 单文件 200 MiB 上限
ALLOWED_EXT = {"shp", "shx", "dbf"}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_META_NAME = "job.json"
_CHUNK = 64 * 1024
_STREAM_BATCH = 64 * 1024

app = FastAPI(title="雨水井点图层修复", version="1.1.0")


def _purge_old_jobs() -> None:
    if not JOB_ROOT.exists():
        return
    now = time.time()
    for child in JOB_ROOT.iterdir():
        try:
            if child.is_dir() and now - child.stat().st_mtime > JOB_TTL_SECONDS:
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f-]{36}", job_id):
        raise HTTPException(status_code=404, detail="作业不存在")
    path = JOB_ROOT / job_id
    if not path.is_dir():
        raise HTTPException(status_code=404, detail="作业不存在或已过期")
    return path


def _load_meta(job_id: str) -> dict:
    """读取作业元数据；只有自检与 ZIP 打包都成功的作业才会写入该文件。"""
    work = _job_dir(job_id)
    meta_path = work / "out" / _META_NAME
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HTTPException(status_code=409, detail="修复结果尚未就绪或已失败，清单与下载暂不开放")
    except (OSError, ValueError):
        raise HTTPException(status_code=500, detail="修复结果元数据损坏，清单与下载暂不开放")
    if not meta.get("verified"):
        raise HTTPException(status_code=409, detail="成品未通过重读自检，清单与下载不开放")
    return meta


def _issues_path(work: Path, meta: dict) -> Path:
    path = work / "out" / meta["issues_file"]
    if not path.is_file():
        raise HTTPException(status_code=409, detail="问题清单不存在，可能已被清理")
    return path


def _read_issue_page(path: Path, offset: int, limit: int) -> list[dict]:
    """按原记录号升序读取一页问题；顺序与修复时逐条追加的顺序一致。"""
    if offset < 0:
        offset = 0
    page: list[dict] = []
    if limit <= 0:
        return page
    with path.open("r", encoding="utf-8") as f:
        index = 0
        for line in f:
            if not line.strip():
                continue
            if index < offset:
                index += 1
                continue
            if len(page) >= limit:
                break
            index += 1
            page.append(json.loads(line))
    return page


def _iter_full_issues(path: Path) -> Iterator[bytes]:
    """把 JSON Lines 清单按行转成完整 JSON 数组内容，64 KiB 批量为界。"""
    buf: list[str] = []
    buf_len = 0
    first = True
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\r\n")
            if not line:
                continue
            piece = ("" if first else ",") + line
            first = False
            buf.append(piece)
            buf_len += len(piece)
            if buf_len >= _STREAM_BATCH:
                yield "".join(buf).encode("utf-8")
                buf.clear()
                buf_len = 0
    if buf:
        yield "".join(buf).encode("utf-8")


def _stream_full_payload(meta: dict, issues_path: Path) -> Iterator[bytes]:
    """旧接口的完整 JSON 结构：逐字段拼接，issues 数组按行流式输出。"""
    prefix = (
        '{"ok":true,"job_id":'
        + json.dumps(meta["job_id"])
        + ',"base":' + json.dumps(meta["base"], ensure_ascii=False)
        + ',"record_count":' + str(meta["record_count"])
        + ',"repaired_count":' + str(meta["issue_count"])
        + ',"issues":['
    )
    yield prefix.encode("utf-8")
    yield from _iter_full_issues(issues_path)
    suffix = (
        '],"files":'
        + json.dumps(meta["files"])
        + ',"verified":true,"download_url":'
        + json.dumps(meta["download_url"], ensure_ascii=False)
        + "}"
    )
    yield suffix.encode("utf-8")


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.post("/api/repair")
async def repair(
    shp: UploadFile = File(..., description="几何文件 .shp"),
    shx: UploadFile = File(..., description="索引文件 .shx"),
    dbf: UploadFile = File(..., description="属性表 .dbf"),
    issues: str = Query(
        "full",
        pattern="^(full|summary)$",
        description="full=旧客户端完整 issues 数组；summary=仅汇总，清单走分页接口",
    ),
):
    _purge_old_jobs()
    uploads = {"shp": shp, "shx": shx, "dbf": dbf}
    for ext, up in uploads.items():
        if not (up.filename or "").lower().endswith(f".{ext}"):
            raise HTTPException(status_code=400, detail=f"请上传 .{ext} 文件（收到：{up.filename}）")

    raw_base = SAFE_NAME.sub("_", Path(shp.filename or "wells").stem) or "wells"
    base = raw_base[:64]
    job_id = str(uuid.uuid4())
    work = JOB_ROOT / job_id
    (work / "in").mkdir(parents=True, exist_ok=True)
    (work / "out").mkdir(parents=True, exist_ok=True)

    in_paths: dict[str, Path] = {}
    try:
        for ext, up in uploads.items():
            dest = work / "in" / f"{base}.{ext}"
            in_paths[ext] = dest
            # 分块落盘，避免整文件读入内存
            size = 0
            with dest.open("wb") as f:
                while True:
                    chunk = await up.read(_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail=f".{ext} 文件超过 200 MiB 上限")
                    f.write(chunk)
            if size == 0:
                raise HTTPException(status_code=400, detail=f".{ext} 上传内容为空")
    except HTTPException:
        shutil.rmtree(work, ignore_errors=True)
        raise

    out_paths = {ext: work / "out" / f"{base}.{ext}" for ext in ALLOWED_EXT}
    issues_path = work / "out" / f"{base}.issues.jsonl"
    try:
        result = repair_shapefile(
            str(in_paths["shp"]), str(in_paths["shx"]), str(in_paths["dbf"]),
            str(out_paths["shp"]), str(out_paths["shx"]), str(out_paths["dbf"]),
            issues_path=str(issues_path),
        )
    except RepairError as exc:
        shutil.rmtree(work, ignore_errors=True)
        return JSONResponse(status_code=422, content={"ok": False, "rejected": True, "reason": str(exc)})

    # 只有成品通过重读自检（repair_shapefile 内完成）后才打包 ZIP
    zip_path = work / "out" / f"{base}_repaired.zip"
    zip_size = 0
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as zf:
            for ext in ("shp", "shx", "dbf"):
                info = zipfile.ZipInfo.from_file(out_paths[ext], arcname=f"{base}.{ext}")
                info.compress_type = zipfile.ZIP_DEFLATED
                with out_paths[ext].open("rb") as src, zf.open(info, "w") as dst:
                    while True:
                        chunk = src.read(_CHUNK)
                        if not chunk:
                            break
                        dst.write(chunk)
        zip_size = zip_path.stat().st_size
        with zipfile.ZipFile(zip_path) as zf:
            if sorted(zf.namelist()) != sorted(f"{base}.{ext}" for ext in ("shp", "shx", "dbf")):
                raise RepairError("条目清单不完整")
            bad = zf.testzip()
            if bad is not None:
                raise RepairError(f"条目 {bad} 校验不通过")
    except (RepairError, OSError, zipfile.BadZipFile) as exc:
        zip_path.unlink(missing_ok=True)
        return JSONResponse(
            status_code=500,
            content={"ok": False, "rejected": False, "reason": f"ZIP 打包失败：{exc}"},
        )

    job_meta = {
        "job_id": job_id,
        "base": base,
        "record_count": result.record_count,
        "issue_count": result.issue_count,
        "issues_file": issues_path.name,
        "zip_file": zip_path.name,
        "files": {
            "shp_bytes": result.shp_size,
            "shx_bytes": result.shx_size,
            "dbf_bytes": result.dbf_size,
            "zip_bytes": zip_size,
        },
        "verified": True,
        "download_url": f"/api/jobs/{job_id}/download?base={base}",
        "issues_url": f"/api/jobs/{job_id}/issues",
        "created_at": int(time.time()),
    }
    meta_path = work / "out" / _META_NAME
    tmp_meta = meta_path.with_suffix(".tmp")
    tmp_meta.write_text(json.dumps(job_meta, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_meta, meta_path)

    if issues == "summary":
        payload = {
            "ok": True,
            "job_id": job_id,
            "base": base,
            "record_count": result.record_count,
            "repaired_count": result.issue_count,
            # 兼容旧客户端的 issues 字段：summary 模式不内联，走分页接口
            "issues": [],
            "issues_truncated": result.issue_count > 0,
            "issues_url": job_meta["issues_url"],
            "files": job_meta["files"],
            "verified": True,
            "download_url": job_meta["download_url"],
        }
        return JSONResponse(payload)

    return StreamingResponse(
        _stream_full_payload(job_meta, issues_path),
        media_type="application/json",
    )


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str) -> JSONResponse:
    meta = _load_meta(job_id)
    return JSONResponse({"ok": True, "zip": meta["zip_file"]})


@app.get("/api/jobs/{job_id}/issues")
def job_issues(
    job_id: str,
    page: int = Query(1, ge=1, description="从 1 开始的页码"),
    page_size: int = Query(50, ge=1, le=200, description="每页条数，最多 200"),
) -> JSONResponse:
    """按原记录号升序分页查询无法恢复的记录；支持直接跳页。"""
    meta = _load_meta(job_id)
    work = _job_dir(job_id)
    path = _issues_path(work, meta)
    total = int(meta["issue_count"])
    pages = math.ceil(total / page_size) if total else 0
    offset = (page - 1) * page_size
    items = _read_issue_page(path, offset, page_size)
    return JSONResponse({
        "ok": True,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "has_prev": page > 1 and total > 0,
        "has_next": page < pages,
        "issues": items,
    })


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str, base: str) -> StreamingResponse:
    meta = _load_meta(job_id)
    work = _job_dir(job_id)
    zip_path = work / "out" / meta["zip_file"]
    if meta["base"] != SAFE_NAME.sub("_", base)[:64] or not zip_path.is_file():
        raise HTTPException(status_code=404, detail="ZIP 不存在或已被清理")
    if zip_path.stat().st_size != int(meta["files"]["zip_bytes"]):
        raise HTTPException(status_code=409, detail="ZIP 与修复记录不一致，暂不开放下载")

    def iter_chunks() -> Iterator[bytes]:
        with zip_path.open("rb") as f:
            while True:
                chunk = f.read(_CHUNK)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(
        iter_chunks(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{meta["zip_file"]}"'},
    )


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}
