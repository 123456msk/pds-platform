"""影像专用 multipart 解析：支持完整 PET/CT 文件夹，并在解析阶段限制大小。"""

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartException, MultiPartParser

from . import storage


class UploadTooLarge(MultiPartException):
    pass


class ImagingMultipartParser(MultiPartParser):
    # 大文件夹的每张切片很容易都小于默认的 1 MB 内存阈值。
    # 降低单文件阈值，让实际 CT/PET 切片暂存到磁盘。
    spool_max_size = 64 * 1024

    def __init__(self, headers, stream):
        super().__init__(headers, stream, max_files=storage.MAX_ARCHIVE_MEMBERS, max_fields=0)
        self.upload_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.upload_bytes += end - start
            if self.upload_bytes > storage.MAX_UPLOAD_BYTES:
                raise UploadTooLarge(f"上传文件总大小超过上限（{storage.MAX_UPLOAD_BYTES / 1024**3:g} GiB）")
        super().on_part_data(data, start, end)


class ImagingUploadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def upload_handler(request: Request):
            if request.method != "POST" or not request.url.path.endswith("/imaging/upload"):
                return await handler(request)
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "multipart/form-data":
                return await handler(request)
            parser = ImagingMultipartParser(request.headers, request.stream())
            try:
                form = await parser.parse()
            except UploadTooLarge as error:
                raise HTTPException(413, error.message) from error
            except MultiPartException as error:
                raise HTTPException(400, error.message) from error
            # FastAPI 随后调用 request.form() 时复用本次解析，避免再次触发默认 1000 文件限制。
            request._form = form
            try:
                return await handler(request)
            finally:
                await form.close()

        return upload_handler
