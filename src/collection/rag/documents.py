"""Knowledge base loading; a CSV becomes one document per row, header kept in each."""

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TEXT_SUFFIXES = {".txt", ".md", ".markdown"}
SUPPORTED = TEXT_SUFFIXES | {".csv", ".pdf", ".docx"}


@dataclass
class Document:
    document_id: str
    text: str
    source: str
    metadata: dict[str, Any] = field(default_factory=dict)
    parent_id: str | None = None

    @property
    def root_id(self) -> str:
        return self.parent_id or self.document_id


# Never shown to customers. The in-memory index has no audience filter, so serving
# paths that build one must use `load_customer_facing`.
INTERNAL_DOCUMENTS = frozenset({"limites-de-alcada.md", "script-de-negociacao.md"})


def load_customer_facing(directory: Path | str) -> list[Document]:
    return [d for d in load_directory(directory) if d.root_id not in INTERNAL_DOCUMENTS]


def load_directory(directory: Path | str) -> list[Document]:
    directory = Path(directory)
    if not directory.exists():
        raise FileNotFoundError(f"Knowledge base directory not found: {directory}")
    documents: list[Document] = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix.lower() in SUPPORTED:
            documents.extend(load_file(path, directory))
    return documents


def load_file(path: Path, root: Path | None = None) -> list[Document]:
    suffix = path.suffix.lower()
    identifier = str(path.relative_to(root)) if root else path.name
    metadata = {"source": str(path), "format": suffix.lstrip(".")}

    if suffix in TEXT_SUFFIXES:
        return [
            Document(
                document_id=identifier,
                text=path.read_text(encoding="utf-8"),
                source=str(path),
                metadata=metadata,
            )
        ]
    if suffix == ".csv":
        return _load_csv(path, identifier, metadata)
    if suffix == ".pdf":
        return [_load_pdf(path, identifier, metadata)]
    if suffix == ".docx":
        return [_load_docx(path, identifier, metadata)]
    raise ValueError(f"Unsupported file type: {path.suffix}")


def _load_csv(path: Path, identifier: str, metadata: dict) -> list[Document]:
    documents = []
    with path.open(encoding="utf-8", newline="") as handle:
        for index, row in enumerate(csv.DictReader(handle), start=1):
            text = "; ".join(f"{key}: {value}" for key, value in row.items() if value)
            documents.append(
                Document(
                    document_id=f"{identifier}:{index}",
                    text=text,
                    source=str(path),
                    metadata={**metadata, "row": index, "parent_id": identifier},
                    parent_id=identifier,
                )
            )
    return documents


def _load_pdf(path: Path, identifier: str, metadata: dict) -> Document:
    try:
        from pypdf import PdfReader
    except ImportError as error:
        raise ImportError(
            f"Reading {path.name} needs pypdf. Install the rag extra: uv sync --all-extras"
        ) from error
    reader = PdfReader(str(path))
    text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
    return Document(
        document_id=identifier,
        text=text,
        source=str(path),
        metadata={**metadata, "pages": len(reader.pages)},
    )


def _load_docx(path: Path, identifier: str, metadata: dict) -> Document:
    try:
        import docx
    except ImportError as error:
        raise ImportError(
            f"Reading {path.name} needs python-docx. Install the rag extra: uv sync --all-extras"
        ) from error
    document = docx.Document(str(path))
    text = "\n\n".join(p.text for p in document.paragraphs if p.text.strip())
    return Document(document_id=identifier, text=text, source=str(path), metadata=metadata)
