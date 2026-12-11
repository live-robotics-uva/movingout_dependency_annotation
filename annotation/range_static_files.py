"""Single byte-range support for replay videos served by the web UI."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path


VIDEO_SUFFIXES = {".mp4", ".webm"}


def parse_single_byte_range(header: str, size: int) -> tuple[int, int]:
    """Return an inclusive range, or raise ValueError for an unsatisfiable one."""
    if size <= 0 or not header.startswith("bytes="):
        raise ValueError("invalid byte range")
    requested = header[6:].strip()
    if requested.count("-") != 1 or "," in requested:
        raise ValueError("only one byte range is supported")
    first, last = requested.split("-", 1)
    if not first and not last:
        raise ValueError("empty byte range")
    if first and not first.isdecimal() or last and not last.isdecimal():
        raise ValueError("invalid byte range")
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    else:
        suffix_length = int(last)
        if suffix_length <= 0:
            raise ValueError("empty suffix range")
        start = max(0, size - suffix_length)
        end = size - 1
    if start >= size or end < start:
        raise ValueError("unsatisfiable byte range")
    return start, end


class ByteRangeStaticFileMixin:
    """Serve seekable video files; leave other static files to the base handler."""

    def send_head(self):
        self._video_range_remaining = None
        path = Path(self.translate_path(self.path))
        if path.suffix.lower() not in VIDEO_SUFFIXES or not path.is_file():
            return super().send_head()

        source = path.open("rb")
        stat = path.stat()
        size = stat.st_size
        requested = self.headers.get("Range")
        if requested:
            try:
                start, end = parse_single_byte_range(requested, size)
            except ValueError:
                source.close()
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            source.seek(start)
            self._video_range_remaining = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            content_length = self._video_range_remaining
        else:
            self.send_response(HTTPStatus.OK)
            content_length = size
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Length", str(content_length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
        self.end_headers()
        return source

    def copyfile(self, source, outputfile):
        remaining = self._video_range_remaining
        if remaining is None:
            return super().copyfile(source, outputfile)
        while remaining > 0:
            chunk = source.read(min(64 * 1024, remaining))
            if not chunk:
                break
            outputfile.write(chunk)
            remaining -= len(chunk)
        self._video_range_remaining = None
