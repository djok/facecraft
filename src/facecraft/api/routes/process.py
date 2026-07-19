"""Image processing endpoints."""

import time
import shutil
import base64
from pathlib import Path

from fastapi import APIRouter, File, UploadFile, HTTPException, Form, Depends
from fastapi.responses import FileResponse

from facecraft.api.schemas.responses import (
    ProcessResponse,
    ProcessResult,
    FacePosition,
    BatchResponse,
    BatchResultItem,
)
from facecraft.api.dependencies import get_processor, get_upload_dir, get_output_dir
from facecraft.api.auth import get_tenant_id
from facecraft.core.tenancy import (
    is_contained,
    job_dir_for_write,
    new_job_id,
    resolve_job_dir,
    safe_component,
    safe_stem,
)
from facecraft.processing.processor import PhotoProcessor

router = APIRouter(prefix="/api/v1", tags=["processing"])

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def _first_file(directory: Path, pattern: str) -> Path | None:
    """
    Return the first matching file in `directory`, deterministically.

    `glob` yields in arbitrary (filesystem) order; sorting makes repeated
    downloads of the same job return the same bytes.
    """
    if not directory.is_dir():
        return None
    matches = sorted(p for p in directory.glob(pattern) if p.is_file())
    return matches[0] if matches else None


@router.post("/process", response_model=ProcessResponse)
async def process_single_photo(
    file: UploadFile = File(...),
    width: int = Form(default=648),
    height: int = Form(default=648),
    background_r: int = Form(default=240),
    background_g: int = Form(default=240),
    background_b: int = Form(default=240),
    face_margin: float = Form(default=0.3),
    use_oval_mask: bool = Form(default=True),
    enhance_face: bool = Form(default=True),
    enhance_fidelity: float = Form(default=0.7),
    return_base64: bool = Form(default=False),
    processor: PhotoProcessor = Depends(get_processor),
    upload_dir: Path = Depends(get_upload_dir),
    output_dir: Path = Depends(get_output_dir),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Process a single photo.

    Upload an image and receive a processed portrait with:
    - Background removed
    - Face detected and centered
    - Quality enhanced
    - Optional oval mask applied

    **Parameters:**
    - **file**: Image to process (JPG, PNG, etc.)
    - **width/height**: Output dimensions (default: 648x648)
    - **background_r/g/b**: Background color RGB values
    - **face_margin**: Margin around face (0.0-1.0)
    - **use_oval_mask**: Apply oval mask with transparency
    - **enhance_face**: Use AI face enhancement
    - **enhance_fidelity**: Face enhancement fidelity (0.0-1.0)
    - **return_base64**: Return images as base64 in response

    **Returns:**
    - Job ID for downloading results
    - Processing statistics
    - Download URLs for PNG and JPG versions

    Output is stored under the caller's tenant namespace; the returned job_id
    is only resolvable by the same tenant.
    """
    start_time = time.time()
    job_id = new_job_id()

    # Validate file
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    file_ext = Path(file.filename.replace("\\", "/")).suffix.lower()
    if file_ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid format. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    # The uploaded filename is attacker-controlled and is used to build both the
    # upload path and the output filename. Reduce it to a safe stem first: a
    # name like "../../../app/models/x.png" passes the extension check but must
    # never reach the filesystem verbatim.
    stem = safe_stem(file.filename)

    # Save uploaded file
    upload_path = upload_dir / f"{job_id}_{stem}{file_ext}"
    try:
        with open(upload_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save file: {e}")

    # Prepare output paths: <output_dir>/tenants/<tenant_id>/<job_id>/
    try:
        job_output_dir = job_dir_for_write(output_dir, tenant_id, job_id)
    except (ValueError, OSError) as e:
        upload_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Failed to allocate job: {e}")

    output_path = job_output_dir / f"{stem}.png"

    # Create processing options
    from facecraft.processing.processor import ProcessingOptions

    options = ProcessingOptions(
        width=width,
        height=height,
        background_color=(background_r, background_g, background_b),
        face_margin=face_margin,
        use_oval_mask=use_oval_mask,
        enhance_face=enhance_face,
        enhance_fidelity=enhance_fidelity,
        enhance_photo=True,
        max_jpeg_size_kb=99,
    )

    # Process image
    try:
        result = processor.process_image(str(upload_path), str(output_path), options)
    except Exception as e:
        upload_path.unlink(missing_ok=True)
        shutil.rmtree(job_output_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Processing failed: {e}")

    # Cleanup upload
    upload_path.unlink(missing_ok=True)

    # Calculate processing time
    processing_time = int((time.time() - start_time) * 1000)

    if not result.success:
        # Nothing usable was produced; do not leave an empty job directory
        # behind for the retention sweep to find.
        shutil.rmtree(job_output_dir, ignore_errors=True)

        error_messages = {"no_face_detected": "No face could be detected in the image"}
        return ProcessResponse(
            success=False,
            job_id=job_id,
            processing_time_ms=processing_time,
            error=result.error,
            error_message=error_messages.get(result.error, result.error),
        )

    # Build response. URL shape is unchanged: the client fetches
    # GET {base}{png_url} verbatim with the same API key, and the tenant is
    # re-derived from that key on the download request.
    response = ProcessResponse(
        success=True,
        job_id=job_id,
        processing_time_ms=processing_time,
        result=ProcessResult(
            face_detected=result.face_detected,
            face_count=result.face_count,
            face_position=FacePosition(**result.face_position)
            if result.face_position
            else None,
            output_size={"width": width, "height": height},
            file_size_bytes=result.file_size_bytes,
        ),
        png_url=f"/api/v1/download/{job_id}/png" if result.png_path else None,
        jpg_url=f"/api/v1/download/{job_id}/jpg" if result.jpg_path else None,
    )

    # Add base64 if requested
    if return_base64:
        if result.png_path and Path(result.png_path).exists():
            with open(result.png_path, "rb") as f:
                response.png_base64 = base64.b64encode(f.read()).decode()
        if result.jpg_path and Path(result.jpg_path).exists():
            with open(result.jpg_path, "rb") as f:
                response.jpg_base64 = base64.b64encode(f.read()).decode()

    return response


@router.post("/process/quick")
async def process_quick(
    file: UploadFile = File(...),
    size: int = Form(default=648),
    processor: PhotoProcessor = Depends(get_processor),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Quick processing with sensible defaults.

    Returns the processed image directly (PNG format).
    Ideal for simple integrations.

    Nothing is persisted, so there is no job to own -- but the endpoint still
    requires a resolvable tenant so that auth applies uniformly.
    """
    # Validate file
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    # Read file content
    content = await file.read()

    # Create processing options
    from facecraft.processing.processor import ProcessingOptions

    options = ProcessingOptions(
        width=size,
        height=size,
        use_oval_mask=True,
        enhance_face=True,
        enhance_photo=True,
    )

    # Process
    png_bytes, _, result = processor.process_image_bytes(content, options)

    if not result.success:
        raise HTTPException(status_code=400, detail=result.error or "Processing failed")

    if not png_bytes:
        raise HTTPException(status_code=500, detail="No output generated")

    # Return PNG directly
    from fastapi.responses import Response

    return Response(content=png_bytes, media_type="image/png")


@router.get("/download/{job_id}/{format}")
async def download_processed_photo(
    job_id: str,
    format: str,
    output_dir: Path = Depends(get_output_dir),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Download processed photo.

    **Parameters:**
    - **job_id**: Job ID from processing response
    - **format**: "png" or "jpg"

    A job that exists but belongs to another tenant returns 404, not 403:
    telling the caller "this exists, you may not have it" is an existence
    oracle over other tenants' job ids, which is exactly what namespacing is
    meant to remove.
    """
    if format not in ("png", "jpg"):
        raise HTTPException(status_code=400, detail="Invalid format. Use 'png' or 'jpg'")

    job_output_dir = resolve_job_dir(output_dir, tenant_id, job_id)
    if job_output_dir is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if format == "png":
        png_file = _first_file(job_output_dir, "*.png")
        if png_file is None:
            raise HTTPException(status_code=404, detail="PNG file not found")
        return FileResponse(png_file, media_type="image/png")

    jpg_file = _first_file(job_output_dir / "jpg", "*.jpg")
    if jpg_file is None:
        raise HTTPException(status_code=404, detail="JPG file not found")
    return FileResponse(jpg_file, media_type="image/jpeg")


@router.get("/download/{job_id}/{name}/{format}")
async def download_batch_item(
    job_id: str,
    name: str,
    format: str,
    output_dir: Path = Depends(get_output_dir),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Download one item from a batch job.

    **Parameters:**
    - **job_id**: Batch job ID
    - **name**: Per-file directory name from the batch response download_url
    - **format**: "png" or "jpg"

    This route previously did not exist: /process/batch handed out
    `/api/v1/download/{job_id}/{stem}/png`, which matched no route and always
    404'd. Same ownership rule as the single-file download.
    """
    if format not in ("png", "jpg"):
        raise HTTPException(status_code=400, detail="Invalid format. Use 'png' or 'jpg'")

    job_output_dir = resolve_job_dir(output_dir, tenant_id, job_id)
    if job_output_dir is None:
        raise HTTPException(status_code=404, detail="Job not found")

    # `name` comes from the URL and is a path component; re-sanitise it rather
    # than trusting that it round-tripped from our own response unmodified. The
    # containment check is on top of the regex, for the same reason every other
    # path in this module has one: a regex cannot see a symlink.
    item_dir = job_output_dir / safe_component(name)
    if not item_dir.is_dir() or not is_contained(item_dir, output_dir):
        raise HTTPException(status_code=404, detail="Job item not found")

    if format == "png":
        png_file = _first_file(item_dir, "*.png")
        if png_file is None:
            raise HTTPException(status_code=404, detail="PNG file not found")
        return FileResponse(png_file, media_type="image/png")

    jpg_file = _first_file(item_dir / "jpg", "*.jpg")
    if jpg_file is None:
        raise HTTPException(status_code=404, detail="JPG file not found")
    return FileResponse(jpg_file, media_type="image/jpeg")


@router.delete("/jobs/{job_id}")
async def cleanup_job(
    job_id: str,
    output_dir: Path = Depends(get_output_dir),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Delete job files to free up space.

    **Parameters:**
    - **job_id**: Job ID to delete

    Deleting another tenant's job is indistinguishable from deleting a job that
    never existed -- same 200 and same message the endpoint has always
    returned for an unknown id, so the existing client is unaffected and no
    information leaks.
    """
    job_output_dir = resolve_job_dir(output_dir, tenant_id, job_id)

    if job_output_dir is not None:
        shutil.rmtree(job_output_dir, ignore_errors=True)
        return {"message": f"Job {job_id} deleted"}

    return {"message": f"Job {job_id} not found"}


@router.post("/process/batch", response_model=BatchResponse)
async def process_batch(
    files: list[UploadFile] = File(...),
    width: int = Form(default=648),
    height: int = Form(default=648),
    return_base64: bool = Form(default=True),
    processor: PhotoProcessor = Depends(get_processor),
    upload_dir: Path = Depends(get_upload_dir),
    output_dir: Path = Depends(get_output_dir),
    tenant_id: str = Depends(get_tenant_id),
):
    """
    Process multiple photos at once.

    **Parameters:**
    - **files**: Multiple image files
    - **width/height**: Output dimensions
    - **return_base64**: Include base64 encoded images in response

    **Returns:**
    - Results for each processed image
    - Overall success/failure counts
    """
    start_time = time.time()
    job_id = new_job_id()
    results: list[BatchResultItem] = []

    try:
        job_output_dir = job_dir_for_write(output_dir, tenant_id, job_id)
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=500, detail=f"Failed to allocate job: {e}")

    from facecraft.processing.processor import ProcessingOptions

    options = ProcessingOptions(
        width=width,
        height=height,
        use_oval_mask=True,
        enhance_face=True,
        enhance_photo=True,
        max_jpeg_size_kb=99,
    )

    for idx, file in enumerate(files):
        # Index-prefixed so two uploads with the same (or same-sanitised) name
        # cannot land in the same per-item directory and overwrite each other.
        stem = safe_stem(file.filename)
        file_ext = Path((file.filename or "").replace("\\", "/")).suffix.lower()
        if file_ext not in ALLOWED_EXTENSIONS:
            results.append(
                BatchResultItem(
                    filename=file.filename or "",
                    success=False,
                    error="invalid_format",
                    error_message=(
                        f"Invalid format. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
                    ),
                )
            )
            continue

        item_name = f"{idx}_{stem}"
        upload_path = upload_dir / f"{job_id}_{item_name}{file_ext}"

        try:
            with open(upload_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)

            file_output_dir = job_output_dir / item_name
            file_output_dir.mkdir(parents=True, exist_ok=True)
            output_path = file_output_dir / f"{stem}.png"

            result = processor.process_image(str(upload_path), str(output_path), options)

            item = BatchResultItem(
                filename=file.filename or "",
                success=result.success,
                error=result.error if not result.success else None,
                error_message=result.error if not result.success else None,
            )

            if result.success:
                item.download_url = f"/api/v1/download/{job_id}/{item_name}/png"
            else:
                shutil.rmtree(file_output_dir, ignore_errors=True)

            results.append(item)

        except Exception as e:
            results.append(
                BatchResultItem(
                    filename=file.filename or "",
                    success=False,
                    error="processing_error",
                    error_message=str(e),
                )
            )
        finally:
            upload_path.unlink(missing_ok=True)

    processing_time = int((time.time() - start_time) * 1000)
    successful = sum(1 for r in results if r.success)

    if successful == 0:
        shutil.rmtree(job_output_dir, ignore_errors=True)

    return BatchResponse(
        job_id=job_id,
        total=len(files),
        successful=successful,
        failed=len(files) - successful,
        processing_time_ms=processing_time,
        results=results,
    )
