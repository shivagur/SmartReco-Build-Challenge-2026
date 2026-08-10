import os
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()


class MeshConfigurationError(RuntimeError):
    """Raised when a Mesh operation is requested without an API key."""


class MeshAIClient:
    def __init__(self) -> None:
        self.api_key = os.getenv("MESH_API_KEY", "").strip()
        self.model = os.getenv("MESH_MODEL", "openai/gpt-4o-mini")
        self.embedding_model = os.getenv("MESH_EMBEDDING_MODEL", "openai/text-embedding-3-small")
        self.base_url = os.getenv("MESH_BASE_URL", "https://api.meshapi.ai/v1")
        self._client: OpenAI | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def client(self) -> OpenAI:
        if not self.configured:
            raise MeshConfigurationError("MESH_API_KEY is not configured.")
        if self._client is None:
            self._client = OpenAI(base_url=self.base_url, api_key=self.api_key)
        return self._client

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        response = self.client.embeddings.create(model=self.embedding_model, input=texts)
        ordered = sorted(response.data, key=lambda item: item.index)
        return [item.embedding for item in ordered]

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            **kwargs,
        )
        return response.choices[0].message.content or ""
