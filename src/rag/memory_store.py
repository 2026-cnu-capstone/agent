"""인메모리 벡터 스토어 — 실제 임베딩 기반, DB 불필요

BGE-M3 임베딩 + 코사인 유사도로 검색.
평가/테스트 환경에서 PostgreSQL 없이 RAG를 검증할 때 사용.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

import structlog

from rag.base import BaseVectorStore
from rag.embedding import Embedder
from rag.types import RAGQuery, RAGResult

logger = structlog.get_logger()


@dataclass
class _Document:
    """저장된 문서"""

    doc_id: str
    content: str
    embedding: list[float]
    metadata: dict[str, str]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """두 정규화된 벡터의 코사인 유사도 계산"""
    return sum(x * y for x, y in zip(a, b))


class InMemoryVectorStore(BaseVectorStore):
    """인메모리 벡터 스토어

    Attributes:
        embedder: 텍스트 임베딩 생성기
    """

    def __init__(self, embedder: Embedder) -> None:
        """인메모리 스토어 초기화

        Args:
            embedder: BGE-M3 등 임베딩 모델
        """
        self.embedder = embedder
        self._documents: list[_Document] = []

    async def search(self, query: RAGQuery) -> list[RAGResult]:
        """코사인 유사도 기반 문서 검색

        Args:
            query: 검색 요청

        Returns:
            유사도 순 정렬된 결과 목록
        """
        query_vec = await self.embedder.embed(query.query)

        scored: list[tuple[float, _Document]] = []
        for doc in self._documents:
            if query.filters:
                skip = False
                for k, v in query.filters.items():
                    if doc.metadata.get(k) != v:
                        skip = True
                        break
                if skip:
                    continue

            score = _cosine_similarity(query_vec, doc.embedding)
            scored.append((score, doc))

        scored.sort(key=lambda x: x[0], reverse=True)

        results = []
        for score, doc in scored[: query.top_k]:
            results.append(
                RAGResult(
                    content=doc.content,
                    score=score,
                    metadata=doc.metadata,
                )
            )

        logger.info(
            "memory_store_search",
            total_docs=len(self._documents),
            filtered=len(scored),
            returned=len(results),
        )
        return results

    async def add_document(
        self,
        content: str,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """문서 추가 (임베딩 생성 후 저장)

        Args:
            content: 문서 텍스트
            metadata: 메타데이터

        Returns:
            문서 ID
        """
        embedding = await self.embedder.embed(content)
        doc_id = str(uuid.uuid4())[:8]
        self._documents.append(
            _Document(
                doc_id=doc_id,
                content=content,
                embedding=embedding,
                metadata=metadata or {},
            )
        )
        return doc_id

    async def delete_document(self, document_id: str) -> bool:
        """문서 삭제

        Args:
            document_id: 삭제할 문서 ID

        Returns:
            삭제 성공 여부
        """
        before = len(self._documents)
        self._documents = [d for d in self._documents if d.doc_id != document_id]
        return len(self._documents) < before

    @property
    def document_count(self) -> int:
        """저장된 문서 수"""
        return len(self._documents)
