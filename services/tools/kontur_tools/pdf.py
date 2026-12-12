import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys

import anyio

from .sources import Source, ToolError

MAX_PDF_BYTES = 8 * 1024 * 1024
WORKER = [sys.executable, "-I", "-m", "kontur_tools.pdf_worker"]


def isolated_pdf_worker() -> list[str] | None:
    # На стенде live PDF доступен только при рабочем Linux network namespace.
    unshare = shutil.which("unshare") if sys.platform == "linux" else None
    if unshare is None:
        return None
    prefix = [unshare, "--user", "--map-root-user", "--net", "--"]
    try:
        probe = subprocess.run(
            [*prefix, sys.executable, "-I", "-c", "pass"],
            env={},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [*prefix, *WORKER] if probe.returncode == 0 else None


class PdfRead:
    def __init__(self, command: list[str]) -> None:
        self.command = command
        self.slot = asyncio.Semaphore(1)

    async def __call__(self, arguments: dict, deadline: float) -> list[Source]:
        try:
            document = base64.b64decode(arguments["bytes_base64"], validate=True)
        except ValueError:
            raise ToolError("PDF_INVALID") from None
        if not document.startswith(b"%PDF-") or len(document) > MAX_PDF_BYTES:
            raise ToolError("PDF_INVALID")
        if hashlib.sha256(document).hexdigest() != arguments["sha256"]:
            raise ToolError("PDF_INVALID")

        async with asyncio.timeout_at(deadline), self.slot:
            return await self.parse(
                document, arguments["document_id"], arguments["pages"]
            )

    async def parse(
        self, document: bytes, document_id: str, pages: list[int]
    ) -> list[Source]:
        process = await asyncio.create_subprocess_exec(
            *self.command,
            document_id,
            *(str(page) for page in pages),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {},
        )
        try:
            async with asyncio.timeout(10):
                output, _ = await process.communicate(document)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                with anyio.CancelScope(shield=True):
                    await process.wait()
        if process.returncode:
            raise ToolError("TOOL_UNAVAILABLE")
        result = json.loads(output)
        if "code" in result:
            raise ToolError(result["code"])
        return result["sources"]
