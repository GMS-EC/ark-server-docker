import asyncio
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.core.activity_manager import activity_manager
from app.core.file_manager import cleanup_temp_file, file_manager
from app.core.instance_context import get_current_instance_id
from app.core.security import require_auth

router = APIRouter(tags=["files"])


# --- Modelos Pydantic ---
class FileSaveRequest(BaseModel):
    path: str
    content: str


class FolderCreateRequest(BaseModel):
    path: str


class UnzipRequest(BaseModel):
    path: str
    target_dir: str = ""
    background: bool = False


class FileRenameRequest(BaseModel):
    path: str
    new_name: str


class FileDuplicateRequest(BaseModel):
    path: str


class FileCompressRequest(BaseModel):
    path: str
    background: bool = False


class BulkCompressRequest(BaseModel):
    paths: List[str]
    target_dir: Optional[str] = ""
    archive_name: Optional[str] = ""
    background: bool = False


class FileCreateRequest(BaseModel):
    path: str


# --- Endpoints de Archivos ---
@router.get("/api/files/list", dependencies=[Depends(require_auth)])
async def file_list(path: str = Query("")):
    try:
        return await asyncio.to_thread(file_manager.list_directory, path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/files/content", dependencies=[Depends(require_auth)])
async def file_content(path: str = Query(...)):
    return await asyncio.to_thread(file_manager.read_file, path)


@router.post("/api/files/save", dependencies=[Depends(require_auth)])
async def file_save(req: FileSaveRequest):
    res = await asyncio.to_thread(file_manager.write_file, req.path, req.content)
    activity_manager.log("Archivos", f"Archivo guardado: {req.path}")
    return res


@router.post("/api/files/folder", dependencies=[Depends(require_auth)])
async def file_folder(req: FolderCreateRequest):
    res = await asyncio.to_thread(file_manager.create_folder, req.path)
    activity_manager.log("Archivos", f"Carpeta creada: {req.path}")
    return res


@router.delete("/api/files/delete", dependencies=[Depends(require_auth)])
async def file_delete(path: str = Query(...)):
    res = await asyncio.to_thread(file_manager.delete_item, path)
    activity_manager.log("Archivos", f"Elemento eliminado: {path}")
    return res


@router.post("/api/files/upload", dependencies=[Depends(require_auth)])
async def file_upload(path: str = Form(""), file: UploadFile = File(...)):
    res = await file_manager.save_upload(path, file)
    activity_manager.log("Archivos", f"Archivo subido: {res.get('filename', file.filename)}")
    return res


@router.post("/api/files/upload/chunk", dependencies=[Depends(require_auth)])
async def file_upload_chunk(
    path: str = Form(""),
    upload_id: str = Form(...),
    filename: str = Form(...),
    chunk_index: int = Form(...),
    total_chunks: int = Form(...),
    total_size: int = Form(0),
    chunk_offset: Optional[int] = Form(None),
    file: UploadFile = File(...),
):
    res = await file_manager.save_upload_chunk(
        path,
        upload_id,
        filename,
        chunk_index,
        total_chunks,
        total_size,
        file,
        chunk_offset=chunk_offset,
    )
    if res.get("completed"):
        activity_manager.log("Archivos", f"Archivo subido (fragmentado): {res.get('filename', filename)}")
    return res


@router.delete("/api/files/upload/chunk", dependencies=[Depends(require_auth)])
async def file_upload_chunk_cancel(
    path: str = Query(""),
    upload_id: str = Query(...),
):
    return await asyncio.to_thread(file_manager.cancel_upload_chunk, path, upload_id)


@router.get("/api/files/jobs/status", dependencies=[Depends(require_auth)])
async def file_jobs_status():
    return file_manager.get_job_status(get_current_instance_id())


@router.post("/api/files/unzip", dependencies=[Depends(require_auth)])
async def file_unzip(req: UnzipRequest):
    if req.background:
        res = file_manager.start_unzip_job(req.path, req.target_dir)
        activity_manager.log("Archivos", f"Extracción en segundo plano iniciada: {req.path}")
        return res
    res = await asyncio.to_thread(file_manager.extract_zip, req.path, req.target_dir)
    activity_manager.log("Archivos", f"Archivo extraído: {req.path}")
    return res


@router.get("/api/files/download", dependencies=[Depends(require_auth)])
async def file_download(path: str = Query(...)):
    safe_path = file_manager._resolve_safe_path(path)
    if not safe_path.exists():
        raise HTTPException(status_code=404, detail="Archivo o carpeta no encontrado")

    if safe_path.is_dir():
        tmp_zip, download_name = await asyncio.to_thread(file_manager.create_folder_download_zip, path)
        return FileResponse(
            path=tmp_zip,
            filename=download_name,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
            background=BackgroundTask(cleanup_temp_file, tmp_zip),
        )

    if not safe_path.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado")

    return FileResponse(
        path=str(safe_path),
        filename=safe_path.name,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_path.name}"'},
    )


@router.post("/api/files/create", dependencies=[Depends(require_auth)])
async def file_create(req: FileCreateRequest):
    res = await asyncio.to_thread(file_manager.create_file, req.path)
    activity_manager.log("Archivos", f"Archivo creado: {req.path}")
    return res


@router.post("/api/files/duplicate", dependencies=[Depends(require_auth)])
async def file_duplicate(req: FileDuplicateRequest):
    res = await asyncio.to_thread(file_manager.duplicate_item, req.path)
    activity_manager.log("Archivos", f"Elemento duplicado: {req.path}")
    return res


@router.post("/api/files/compress", dependencies=[Depends(require_auth)])
async def file_compress(req: FileCompressRequest):
    if req.background:
        res = file_manager.start_compress_job(req.path)
        activity_manager.log("Archivos", f"Compresión en segundo plano iniciada: {req.path}")
        return res
    res = await asyncio.to_thread(file_manager.compress_item, req.path)
    activity_manager.log("Archivos", f"Elemento comprimido: {req.path}")
    return res


@router.post("/api/files/bulk-compress", dependencies=[Depends(require_auth)])
async def file_bulk_compress(req: BulkCompressRequest):
    if req.background:
        res = file_manager.start_bulk_compress_job(
            req.paths,
            req.target_dir or "",
            req.archive_name or "",
        )
        activity_manager.log("Archivos", f"Compresión múltiple en segundo plano iniciada ({len(req.paths)} elementos)")
        return res
    res = await asyncio.to_thread(
        file_manager.bulk_compress,
        req.paths,
        req.target_dir or "",
        req.archive_name or "",
    )
    activity_manager.log("Archivos", f"Elementos comprimidos ({len(req.paths)}): {res.get('archive_name')}")
    return res


@router.post("/api/files/rename", dependencies=[Depends(require_auth)])
async def file_rename(req: FileRenameRequest):
    res = await asyncio.to_thread(file_manager.rename_item, req.path, req.new_name)
    activity_manager.log("Archivos", f"Elemento renombrado a {req.new_name}")
    return res


# Retrocompatibilidad para llamadas previas
@router.get("/api/files/read", dependencies=[Depends(require_auth)])
async def api_files_read(path: str = Query(...)):
    return await asyncio.to_thread(file_manager.read_file, path)


@router.post("/api/files/write", dependencies=[Depends(require_auth)])
async def api_files_write(req: FileSaveRequest):
    return await asyncio.to_thread(file_manager.write_file, req.path, req.content)
