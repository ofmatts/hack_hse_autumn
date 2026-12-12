import io
import json
import sys


def read_pages(document_id: str, pages: list[int]) -> dict:
    if sys.platform == "linux":
        import resource

        memory = 256 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))

    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    from .sources import make_source

    try:
        reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()), strict=True)
        if reader.is_encrypted:
            return {"code": "PDF_ENCRYPTED"}
        if max(pages) > len(reader.pages):
            return {"code": "PDF_PAGE_RANGE"}
        sources = []
        for page in pages:
            source = make_source(
                "pdf.read",
                f"pdf:{document_id}:p{page}",
                None,
                f"Документ, стр. {page}",
                reader.pages[page - 1].extract_text(),
            )
            if source is None:
                return {"code": "OCR_REQUIRED"}
            sources.append(source)
    except MemoryError:
        return {"code": "PDF_RESOURCE_LIMIT"}
    except (PyPdfError, ValueError, TypeError, RecursionError):
        return {"code": "PDF_INVALID"}
    return {"sources": sources}


if __name__ == "__main__":
    document_id, *page_numbers = sys.argv[1:]
    print(json.dumps(read_pages(document_id, [int(page) for page in page_numbers])))
