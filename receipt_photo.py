"""Read-only receipt recognition client. Keep image data and credentials separate."""

import http.client
import json
import os
import re
import threading

from database import AppError
from pospal_receipts import enabled as permitted

_slots = threading.BoundedSemaphore(2)


def enabled(user):
    return permitted(user) and bool(os.getenv("RECEIPT_READER_HOST"))


def detect(user, handler):
    if not enabled(user):
        raise AppError("本店暂未开启拍照识别。", 403)
    if handler.headers.get_content_type() != "image/jpeg":
        raise AppError("请重新选择小票照片。", 415)
    if not _slots.acquire(blocking=False):
        raise AppError("识别繁忙，请稍后再试。", 429)
    conn = http.client.HTTPConnection(
        os.environ["RECEIPT_READER_HOST"], 8188, timeout=15
    )
    try:
        data = handler.read_request_body(270 * 1024)
        if not data.startswith(b"\xff\xd8"):
            raise AppError("照片格式无效，请重拍。")
        conn.request("POST", "/read", body=data, headers={"Content-Type": "image/jpeg"})
        reply = conn.getresponse()
        if reply.status != 200:
            raise ValueError()
        result = json.loads(reply.read(1024))
        if not isinstance(result, dict):
            raise ValueError()
        number = result.get("sn")
        if not isinstance(number, str) or not re.fullmatch("[0-9]{21}", number):
            raise AppError("无法唯一识别。请靠近拍摄单据号一行，或改用手输。", 422)
        return {"sn": number}
    except (OSError, ValueError, http.client.HTTPException):
        raise AppError("照片识别暂时不可用，请重拍或改用手输。", 503) from None
    finally:
        conn.close()
        _slots.release()
