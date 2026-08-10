import os
import re
from pathlib import Path

import chromadb
from dotenv import load_dotenv

from .mesh_client import MeshAIClient
from .models import Product

load_dotenv()


def product_document(product: Product) -> str:
    return "\n".join([
        f"Title: {product.title}",
        f"Category: {product.category}",
        f"Difficulty: {product.difficulty}",
        f"Tags: {product.tags}",
        f"Description: {product.description}",
    ])


def _collection_name(mesh: MeshAIClient) -> str:
    model_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", mesh.embedding_model).strip("_").lower()
    return f"products_{model_slug[:40]}" if model_slug else "products"


def get_collection(mesh: MeshAIClient | None = None):
    mesh = mesh or MeshAIClient()
    path = Path(os.getenv("CHROMA_PATH", "./chroma_data"))
    path.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(path))
    return client.get_or_create_collection(
        name=_collection_name(mesh),
        metadata={"hnsw:space": "cosine"},
    )


def sync_product(product: Product, mesh: MeshAIClient | None = None) -> None:
    mesh = mesh or MeshAIClient()
    embedding = mesh.embed_texts([product_document(product)])[0]
    get_collection(mesh).upsert(
        ids=[str(product.id)],
        embeddings=[embedding],
        documents=[product_document(product)],
        metadatas=[{
            "product_id": product.id,
            "category": product.category,
            "difficulty": product.difficulty,
            "is_active": product.is_active,
        }],
    )


def remove_product(product_id: int) -> None:
    get_collection().delete(ids=[str(product_id)])


def search_products(query: str, limit: int = 5, mesh: MeshAIClient | None = None) -> list[dict]:
    mesh = mesh or MeshAIClient()
    embedding = mesh.embed_texts([query])[0]
    result = get_collection(mesh).query(query_embeddings=[embedding], n_results=limit)
    ids = result.get("ids", [[]])[0]
    documents = result.get("documents", [[]])[0]
    distances = result.get("distances", [[]])[0]
    return [
        {"product_id": int(product_id), "document": document, "distance": distance}
        for product_id, document, distance in zip(ids, documents, distances)
    ]
