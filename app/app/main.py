"""FastAPI 入口：TAR 属主换算 + group_add 最小新增组推荐。

原有接口
--------
``POST /convert``  (multipart/form-data)
  file         源宿主导出的未压缩 tar
  src_uid_map / src_gid_map / dst_uid_map / dst_gid_map
               JSON 数组，元素为 {"container_id":C,"host_id":H,"size":N}
               或 "C:H:N" 字符串
  成功：200 application/x-tar，换算后的整包；失败：4xx JSON 逐路径错误。

组推荐接口
----------
``POST /group-plan``（别名 ``/recommend-groups``、``/group-add``、
``/api/group-plan``），``multipart/form-data``：

  file        转换后的未压缩 TAR（条目数字属主为目标宿主侧编号）
  uid_map     目标 uid_map（JSON 数组，段同 /proc/<pid>/uid_map 同构）
  gid_map     目标 gid_map
  spec        （推荐）JSON 对象：
              {"uid": 1001, "gid": 3000,
               "existing_groups": [3100],
               "candidate_groups": [3202, 3203, ...],   # <= 12
               "must_read": ["conf/app.yaml"],
               "must_write": ["data/state.db"],
               "forbidden_write": ["conf/readonly.yaml"]}
              也可用 request/plan/payload 字段名，或把各键拍平成表单字段
              （existing_groups/candidate_groups 接受 JSON 数组或逗号分隔）。

  成功完成分析一律 200：``solvable=true`` 时 ``group_add`` 即最少新增组；
  ``solvable=false`` 时带 ``no_solution.original_config_unmet`` 等报告。
  输入非法（映射/规格/ tar）→ 400；路径缺失、编号无映射、不支持的条目类型
  → 422，JSON 逐位置列出错误。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.groupplan import (
    PlanAnalysisError,
    PlanSpecError,
    analyze_path,
    parse_map_text,
    spec_from_form,
)
from app.mapping import MapError, Remapper, parse_map
from app.tarremap import ConversionError, TarFormatError, convert_tar

app = FastAPI(
    title="rootless-tar-remapper",
    version="2.0.0",
    description="跨宿主卷迁移：TAR 属主换算（/convert）与 group_add 最小组推荐（/group-plan）",
)

UPLOAD_CHUNK = 1 << 20

TAR_FILE_FIELD_NAMES = ("file", "tar", "archive", "upload", "volume_tar")
UID_MAP_FIELD_NAMES = ("uid_map", "target_uid_map", "uid-map")
GID_MAP_FIELD_NAMES = ("gid_map", "target_gid_map", "gid-map")


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- /convert

def _parse_maps(src_uid_map: str, src_gid_map: str,
                dst_uid_map: str, dst_gid_map: str) -> Remapper:
    try:
        raw = [json.loads(s) for s in
               (src_uid_map, src_gid_map, dst_uid_map, dst_gid_map)]
    except json.JSONDecodeError as e:
        raise MapError(f"map is not valid JSON: {e}") from None
    return Remapper(
        parse_map(raw[0]), parse_map(raw[1]), parse_map(raw[2]), parse_map(raw[3])
    )


@app.post("/convert")
async def convert(
    file: UploadFile = File(...),
    src_uid_map: str = Form(...),
    src_gid_map: str = Form(...),
    dst_uid_map: str = Form(...),
    dst_gid_map: str = Form(...),
):
    try:
        remapper = _parse_maps(src_uid_map, src_gid_map, dst_uid_map, dst_gid_map)
    except MapError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})

    # 上传内容落盘（分块），后续两遍扫描都在磁盘文件上进行，
    # 内存占用与文件大小无关。
    workdir = tempfile.mkdtemp(prefix="tarremap-")
    src_path = os.path.join(workdir, "src.tar")
    dst_path = os.path.join(workdir, "dst.tar")
    try:
        with open(src_path, "wb") as out:
            while True:
                chunk = await file.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    finally:
        await file.close()

    try:
        stats = await run_in_threadpool(convert_tar, src_path, dst_path, remapper)
    except ConversionError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        return JSONResponse(
            status_code=422,
            content={
                "detail": "conversion failed; the archive was not produced",
                "error_count": e.total,
                "errors": e.errors,
            },
        )
    except TarFormatError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        return JSONResponse(status_code=400, content={"detail": f"invalid tar: {e}"})

    cleanup = BackgroundTask(shutil.rmtree, workdir, True)
    headers = {
        "X-Entries-Converted": str(stats["entries"]),
        "X-Hardlinks-Relocated": str(stats["hardlinks_relocated"]),
    }
    return FileResponse(
        dst_path,
        media_type="application/x-tar",
        filename="converted.tar",
        headers=headers,
        background=cleanup,
    )


# ------------------------------------------------------- /group-plan 组推荐

async def _form_text(form, names: tuple[str, ...]) -> str | None:
    """取表单字段文本；字段若以文件形式上传（如 -F uid_map=@m.json）则读其内容。"""
    for name in names:
        value = form.get(name)
        if value is None:
            continue
        if isinstance(value, StarletteUploadFile):
            data = await value.read()
            return data.decode("utf-8")
        return str(value)
    return None


async def _group_plan_handler(request: Request):
    """组推荐主处理器；路由别名在模块底部注册到同一份实现。"""
    try:
        form = await request.form()
    except Exception as e:  # multipart 解析失败（缺 boundary 等）
        return JSONResponse(status_code=400, content={"detail": f"invalid multipart form: {e}"})

    upload = None
    for name in TAR_FILE_FIELD_NAMES:
        candidate = form.get(name)
        # request.form() 给出的是 starlette UploadFile（FastAPI 的是其子类）
        if isinstance(candidate, StarletteUploadFile):
            upload = candidate
            break
    if upload is None:
        return JSONResponse(
            status_code=400,
            content={"detail": "missing tar upload field 'file' (uncompressed tar)"},
        )

    uid_map_text = await _form_text(form, UID_MAP_FIELD_NAMES)
    gid_map_text = await _form_text(form, GID_MAP_FIELD_NAMES)
    if not uid_map_text:
        return JSONResponse(status_code=400, content={"detail": "missing form field 'uid_map'"})
    if not gid_map_text:
        return JSONResponse(status_code=400, content={"detail": "missing form field 'gid_map'"})

    spec_text = await _form_text(form, ("spec", "request", "plan", "group_plan", "payload"))
    if spec_text is not None and not spec_text.strip():
        spec_text = None

    try:
        uid_map = parse_map_text(uid_map_text, "uid_map")
        gid_map = parse_map_text(gid_map_text, "gid_map")
        spec = spec_from_form(spec_text, {k: str(v) for k, v in form.items()
                                          if not isinstance(v, StarletteUploadFile)})
    except MapError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    except PlanSpecError as e:
        return JSONResponse(status_code=400, content={"detail": f"invalid plan spec: {e}"})

    workdir = tempfile.mkdtemp(prefix="groupplan-")
    tar_path = os.path.join(workdir, "volume.tar")
    try:
        with open(tar_path, "wb") as out:
            while True:
                chunk = await upload.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                out.write(chunk)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    finally:
        await upload.close()

    try:
        result = await run_in_threadpool(analyze_path, tar_path, uid_map, gid_map, spec)
    except PlanAnalysisError as e:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "group plan analysis failed; fix the reported paths, ids or entry types",
                "error_count": e.total,
                "errors": e.errors,
            },
        )
    except TarFormatError as e:
        return JSONResponse(status_code=400, content={"detail": f"invalid tar: {e}"})
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    # 分析本身成功完成：有解/无解都是 200，由 body.solvable 区分。
    return JSONResponse(status_code=200, content=result)


# 同一处理器注册多个直观路径，调用方按习惯任选。
for _path in ("/group-plan", "/recommend-groups", "/group-add", "/api/group-plan"):
    app.add_api_route(_path, _group_plan_handler, methods=["POST"],
                      name=f"group_plan_{_path.strip('/').replace('/', '_')}",
                      summary="推荐可填入 group_add 的最少新增组")
