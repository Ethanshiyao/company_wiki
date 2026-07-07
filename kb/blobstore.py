"""原始依据(raw)文件的内容存储 —— 知识文档背后的"证据"。

二进制/大文件(PDF、图片、视频…)不进 git 文本历史(会撑爆仓库、拖慢一切);
按 namespace(= 文档目录相对路径)隔离存放,一个项目的 raw 证据自成一档、不与别的
项目混。本地适配器(现在)与未来的 S3 适配器共用同一接口,S3 到位后一行切换:
    - LocalBlobStore:  <root>/.kb/raw/<ns>/<file>      (.kb 已 gitignore,不进库)
    - S3BlobStore(TODO): s3://<bucket>/<prefix>/<ns>/<file>

设计取舍(见 DESIGN §溯源):大媒体是"对象存储"问题,不是数据库问题——字节走 blob store,
元数据/溯源走文档目录里的小 JSON(git 追踪)。故无需引入关系型数据库。
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

_UNSAFE = re.compile(r"[^\w.\-]+", re.UNICODE)


def safe_name(name: str) -> str:
    """净化文件名:去路径(防目录穿越)、非法字符转 _。保留中文/数字/字母/点/横杠。"""
    base = (name or "").strip().replace("\\", "/").split("/")[-1]
    base = _UNSAFE.sub("_", base).strip("._") or "file"
    return base[:120]


def guess_type(name: str) -> str:
    """粗分类型,供 UI 选图标 / 决定提取方式(文本抽取 / 视觉 / 转写)。"""
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    return {
        ".pdf": "pdf", ".doc": "doc", ".docx": "doc", ".txt": "text", ".md": "text",
        ".html": "html", ".htm": "html", ".csv": "table", ".xlsx": "table", ".xls": "table",
        ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image",
        ".mp4": "video", ".mov": "video", ".webm": "video", ".mp3": "audio", ".wav": "audio", ".m4a": "audio",
    }.get(ext, "other")


class LocalBlobStore:
    """本地内容存储:raw 存 <root>/.kb/raw/<ns>/<file>。.kb 已 gitignore,平台也只提交显式路径,
    故 raw 字节天然不进 git。namespace 用文档目录相对路径,保证项目间隔离。"""

    def __init__(self, root: Path):
        self.base = Path(root) / ".kb" / "raw"

    def _dir(self, ns: str) -> Path:
        d = self.base / ns
        d.mkdir(parents=True, exist_ok=True)
        return d

    def put(self, ns: str, filename: str, data: bytes) -> dict:
        """存入一份 raw,返回 {name, sha256, size}。同名但内容不同 → 追加短 hash,不覆盖。"""
        name = safe_name(filename)
        p = self._dir(ns) / name
        if p.exists() and p.read_bytes() != data:
            h = hashlib.sha256(data).hexdigest()[:8]
            stem, dot, ext = name.partition(".")
            name = f"{stem}-{h}{dot}{ext}"
            p = self._dir(ns) / name
        p.write_bytes(data)
        return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    def get(self, ns: str, name: str) -> bytes:
        p = self.base / ns / safe_name(name)
        if not p.exists():
            raise FileNotFoundError(name)
        return p.read_bytes()

    def path(self, ns: str, name: str) -> Path:
        return self.base / ns / safe_name(name)

    def delete(self, ns: str, name: str) -> None:
        p = self.base / ns / safe_name(name)
        if p.exists():
            p.unlink()


class S3BlobStore:
    """S3 适配器占位(Phase 4 实现)。接口与 LocalBlobStore 完全一致,配置好后 get_blobstore()
    自动改用它、其余代码不用动。届时:put→上传 s3://<bucket>/<prefix>/<ns>/<file>;
    get→下载(或返回 presigned URL 让浏览器直连,省服务端带宽)。"""

    def __init__(self, bucket: str, prefix: str = ""):
        self.bucket, self.prefix = bucket, prefix

    def _todo(self, *a, **k):
        raise NotImplementedError(
            "S3 存储尚未启用:开通 bucket + 凭证后在 blobstore.S3BlobStore 实现(Phase 4)。"
            "在此之前不要设置 KB_S3_BUCKET,平台会用本地存储。"
        )

    put = get = path = delete = _todo


def get_blobstore(root: Path):
    """选择 raw 存储后端:设了 KB_S3_BUCKET → S3(待实现),否则本地。为 S3 预留位置。"""
    bucket = os.environ.get("KB_S3_BUCKET")
    if bucket:
        return S3BlobStore(bucket, os.environ.get("KB_S3_PREFIX", ""))
    return LocalBlobStore(root)
