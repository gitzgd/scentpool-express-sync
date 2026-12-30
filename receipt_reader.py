"""Offline OCR service. Only the receipt number leaves the isolated worker."""

import io
import json
import os
import re
import sys
import unicodedata
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import cv2
import numpy as np
from PIL import Image, ImageOps
from rapidocr_onnxruntime import RapidOCR

LIMIT = 270 * 1024
_engine = None
cv2.setNumThreads(1)


def model():
    global _engine
    if _engine is None:
        _engine = RapidOCR(
            intra_op_num_threads=2,
            inter_op_num_threads=1,
            use_angle_cls=False,
            det_limit_type="max",
            det_limit_side_len=1376,
            print_verbose=False,
        )
    return _engine


def valid(number):
    if not re.fullmatch(r"20[0-9]{19}", number):
        return False
    try:
        datetime.strptime(number[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return False
    return True


def read_number(text):
    text = unicodedata.normalize("NFKC", text)
    return re.findall(r"(?<!\d)[0-9]{20,21}(?!\d)", re.sub(r"\s+", "", text))


def strip_reads(img, box):
    # The printer often joins the caption and the digits in a single text region.
    pts = np.array(box, np.float32)
    w, h = (int(np.linalg.norm(pts[i] - pts[0])) for i in (1, 3))
    if h < 8 or w < 110 or w / h < 4:
        return []
    transform = cv2.getPerspectiveTransform(
        pts, np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    )
    strip = cv2.warpPerspective(img, transform, (w, h))
    crops = [
        strip[:, int(w * r) :]
        for r in (
            0,
            0.18,
            0.19,
            0.20,
            0.21,
            0.22,
            0.227,
            0.234,
            0.245,
            0.255,
            0.266,
            0.28,
            0.29,
            0.305,
            0.335,
            0.35,
            0.373,
        )
    ]
    result, _ = model().text_rec(crops)
    return [(s, c) for s, c in result if c >= 0.84]


def take_line(img, rows, box, text, confidence):
    old = "销售单据号" in text
    options = set()

    def add(t):
        for n in read_number(t):
            if valid(n):
                options.add(n)
            elif old and len(n) == 20:
                # Only an observed, isolated next-line digit at the left margin may be appended.
                x, y = box[0]
                height = max(1, box[3][1] - y)
                following = [
                    v.strip()
                    for b, v, p in rows
                    if re.fullmatch("[0-9]", v.strip())
                    and p >= 0.94
                    and 0.45 * height < b[0][1] - y < 1.8 * height
                    and abs(b[0][0] - x) < 0.8 * height
                ]
                if len(following) == 1 and valid(n + following[0]):
                    options.add(n + following[0])

    if confidence >= 0.80:
        add(text)
    if not options:
        for word, _ in strip_reads(img, box):
            add(word)
    return options


def scan(img):
    # Use just the fields on the receipt. Ignore phone, cashier sequence and payment references.
    candidates = set()
    footer = set()
    for pass_no, view in enumerate((img, img[: int(img.shape[0] * 0.53)])):
        if pass_no and candidates:
            break
        rows, _ = model()(
            view,
            use_cls=False,
            box_thresh=0.25,
            unclip_ratio=1.32 if not pass_no else 1.65,
            text_score=0.12,
        )
        if not pass_no and any("销售单据号" in l for _, l, _ in rows or []):
            rows, _ = model()(
                view, use_cls=False, box_thresh=0.32, unclip_ratio=1.65, text_score=0.12
            )
        for box, text, c in (rows or [])[:140]:
            if re.search(r"(?:据号|销售单号|流水号)", text) or re.fullmatch(
                r"[\d\s]{20,26}", text
            ):
                candidates.update(take_line(view, rows, box, text, c))
            elif re.search(r"#?BARC[O0]DE", text, re.I) and c >= 0.9:
                footer.update(n for n in read_number(text) if valid(n))
    numbers = candidates | footer
    if len(numbers) > 1:
        return {"error": "发现多个不同的单据号，请只拍一张小票的单据号一行。"}
    if not numbers:
        return {
            "error": "未读到完整单据号，请将单据号一行横向放大、对焦后重拍，或输入 21 位数字。"
        }
    return {"sn": numbers.pop()}


def recognize(raw):
    if not raw.startswith(b"\xff\xd8") or len(raw) > LIMIT:
        raise ValueError()
    with Image.open(io.BytesIO(raw), formats=["JPEG"]) as pic:
        w, h = pic.size
        if min(w, h) < 40 or max(w, h) > 2304 or w * h > 4500000:
            raise ValueError()
        img = np.asarray(ImageOps.exif_transpose(pic).convert("RGB"))[:, :, ::-1].copy()
    return scan(img)


class Reader(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/read" or self.headers.get("Content-Type") != "image/jpeg":
            self.send_error(404)
            return
        self.connection.settimeout(5)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= LIMIT:
                raise ValueError()
            result = recognize(self.rfile.read(length))
        except (ValueError, OSError, Image.DecompressionBombError, cv2.error):
            result = {"error": "无法读取照片，请重新拍摄。"}
        except Exception:  # No input, OCR output or exception details in logs.
            result = {"error": "识别暂时不可用，请输入单据号查单。"}
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__" and sys.argv[1:] == ["--serve"]:
    model()
    HTTPServer(
        (os.environ.get("RECEIPT_BIND", "127.0.0.1"), 8188), Reader
    ).serve_forever()
