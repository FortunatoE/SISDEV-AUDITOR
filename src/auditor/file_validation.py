"""Defensive validation for uploaded Office containers.

The HTTP layer validates before storage and the worker repeats the same check
before parsing. This prevents legacy jobs or direct storage manipulation from
bypassing the archive limits.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any


OOXML_REQUIRED_MEMBERS = {"[content_types].xml", "xl/workbook.xml"}
MAX_ARCHIVE_MEMBERS = 5_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = 250
COMPRESSION_RATIO_MINIMUM_BYTES = 1024 * 1024


def validate_ooxml_archive(source: Any) -> str | None:
    """Return a user-safe error when an OOXML container is unsafe or invalid."""

    original_position = None
    if hasattr(source, "tell"):
        try:
            original_position = source.tell()
        except (OSError, ValueError):
            original_position = None
    try:
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            normalized_names = {
                item.filename.replace("\\", "/").lower() for item in members
            }
            if not OOXML_REQUIRED_MEMBERS.issubset(normalized_names):
                return "O conteúdo enviado não é uma planilha Excel válida."
            if len(members) > MAX_ARCHIVE_MEMBERS:
                return "A planilha possui arquivos internos acima do limite permitido."
            if any(item.flag_bits & 0x1 for item in members):
                return "Planilhas protegidas ou criptografadas não são permitidas."
            if any(
                item.filename.replace("\\", "/").lower().endswith("vbaproject.bin")
                for item in members
            ):
                return "Planilhas com macros não são permitidas."

            total_uncompressed = 0
            for item in members:
                if item.is_dir():
                    continue
                total_uncompressed += int(item.file_size or 0)
                if item.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                    return "A planilha possui um componente interno acima do limite permitido."
                if item.file_size >= COMPRESSION_RATIO_MINIMUM_BYTES:
                    ratio = item.file_size / max(1, item.compress_size)
                    if ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
                        return "A taxa de compactação da planilha excede o limite de segurança."
            if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                return "O tamanho descompactado da planilha excede o limite permitido."
    except (zipfile.BadZipFile, OSError, ValueError):
        return "A planilha Excel está corrompida."
    finally:
        if original_position is not None and hasattr(source, "seek"):
            try:
                source.seek(original_position)
            except (OSError, ValueError):
                pass
    return None


def validate_ooxml_path(path: str | Path) -> str | None:
    return validate_ooxml_archive(Path(path))
