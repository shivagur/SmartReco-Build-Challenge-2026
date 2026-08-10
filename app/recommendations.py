
import json
import logging
import time
from collections import Counter

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .database import SessionLocal
from .mesh_client import MeshAIClient
from .models import BehaviorEvent, Product, Recommendation, RecommendationItem, RecommendationTrace
from .vector_store import search_products

logger = logging.getLogger(__name__)
MEANINGFUL_EVENTS = {"product_view", "product_click", "search", "time_spent", "save_click", "recommendation_click", "recommendation_save", "recommendation_dismiss"}
MIN_EVENTS_FOR_RECOMMENDATION = 3


def meaningful_event_count(db: Session, user_id: int) -> int:
    return int(db.scalar(
        select(func.count(BehaviorEvent.id)).where(
            BehaviorEvent.user_id == user_id,
            BehaviorEvent.event_type.in_(MEANINGFUL_EVENTS),
        )
    ) or 0)


def latest_recommendation(db: Session, user_id: int) -> Recommendation | None:
    return db.scalar(
        select(Recommendation)
        .where(Recommendation.user_id == user_id)
        .order_by(Recommendation.created_at.desc())
        .limit(1)
        .options(selectinload(Recommendation.items).selectinload(RecommendationItem.product))
    )


def recommendation_refresh_due(db: Session, user_id: int) -> bool:
    count = meaningful_event_count(db, user_id)
    if count < MIN_EVENTS_FOR_RECOMMENDATION:
        return False
    latest = latest_recommendation(db, user_id)
    return latest is None or count - latest.trigger_event_count >= MIN_EVENTS_FOR_RECOMMENDATION


def _unique(values: list[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        normalized = value.strip()
        if normalized and normalized.lower() not in seen:
            seen.add(normalized.lower())
            result.append(normalized)
    return result


def build_interest_query(events: list[BehaviorEvent]) -> str:
    searches = _unique([event.search_query or "" for event in events])
    product_titles = _unique([event.product.title for event in events if event.product])
    categories = _unique([event.product.category for event in events if event.product])
    event_counts = Counter(event.event_type for event in events)
    parts = [
        "Learner behavior signals:",
        f"Searches: {', '.join(searches) or 'none recorded'}",
        f"Products explored: {', '.join(product_titles) or 'none recorded'}",
        f"Categories: {', '.join(categories) or 'none recorded'}",
        f"Event mix: {dict(event_counts)}",
    ]
    return "\n".join(parts)


def _parse_json(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(cleaned)


def _generate_copy(mesh: MeshAIClient, interest_query: str, candidates: list[Product]) -> dict:
    candidate_text = json.dumps([
        {
            "product_id": product.id,
            "title": product.title,
            "category": product.category,
            "difficulty": product.difficulty,
            "description": product.description,
            "price": product.price,
        }
        for product in candidates
    ])
    messages = [
        {
            "role": "system",
            "content": (
                "You are a careful learning marketplace recommendation agent. "
                "Use only the supplied catalog candidates. Never invent products or IDs. "
                "Return valid JSON with keys narrative and items. "
                "items must contain product_id and reason, with at most three items."
            ),
        },
        {
            "role": "user",
            "content": (
                f"{interest_query}\n\nCatalog candidates:\n{candidate_text}\n\n"
                "Write a concise, persuasive explanation of what the learner should explore next. "
                "Make the narrative specific to the signals and give each selected product a concrete reason. "
                "Return only JSON: {\"narrative\": \"...\", \"items\": [{\"product_id\": 1, \"reason\": \"...\"}]}"
            ),
        },
    ]
    try:
        response = mesh.chat(messages, temperature=0.35, response_format={"type": "json_object"})
        return _parse_json(response)
    except Exception:
        response = mesh.chat(messages, temperature=0.35)
        return _parse_json(response)


def _fallback_catalog_candidates(db: Session, events: list[BehaviorEvent], limit: int = 8) -> tuple[list[dict], list[Product]]:
    searches = [event.search_query for event in events if event.search_query]
    categories = [event.product.category for event in events if event.product]
    tags = [event.product.tags for event in events if event.product and event.product.tags]
    terms = []
    for value in searches + categories + tags:
        terms.extend(part.strip() for part in value.replace(",", " ").split())
    terms = [term for term in _unique(terms) if len(term) >= 3][:8]

    statement = select(Product).where(Product.is_active.is_(True))
    if terms:
        filters = []
        for term in terms:
            pattern = f"%{term}%"
            filters.extend([
                Product.title.ilike(pattern),
                Product.description.ilike(pattern),
                Product.category.ilike(pattern),
                Product.tags.ilike(pattern),
            ])
        statement = statement.where(or_(*filters))
    products = db.scalars(statement.order_by(Product.created_at.desc()).limit(limit)).all()
    if not products:
        products = db.scalars(
            select(Product)
            .where(Product.is_active.is_(True))
            .order_by(Product.created_at.desc())
            .limit(limit)
        ).all()
    retrieved = [
        {"product_id": product.id, "distance": None, "document": f"SQL fallback: {product.title}"}
        for product in products
    ]
    return retrieved, products


def generate_recommendation(user_id: int) -> Recommendation:
    started_at = time.perf_counter()
    db = SessionLocal()
    try:
        events = db.scalars(
            select(BehaviorEvent)
            .where(BehaviorEvent.user_id == user_id, BehaviorEvent.event_type.in_(MEANINGFUL_EVENTS))
            .order_by(BehaviorEvent.created_at.desc())
            .limit(50)
        ).all()
        if not events:
            raise ValueError("Not enough behavior to generate a recommendation.")

        interest_query = build_interest_query(events)
        viewed_product_ids = {event.product_id for event in events if event.product_id is not None}
        try:
            retrieved = search_products(interest_query, limit=8)
        except Exception:
            logger.exception("Vector retrieval failed for user %s; falling back to SQL catalog retrieval", user_id)
            retrieved = []
        candidate_ids = [item["product_id"] for item in retrieved]
        candidates = db.scalars(
            select(Product).where(Product.id.in_(candidate_ids), Product.is_active.is_(True))
        ).all() if candidate_ids else []
        candidates_by_id = {product.id: product for product in candidates}
        ordered_candidates = [candidates_by_id[product_id] for product_id in candidate_ids if product_id in candidates_by_id]
        unseen_candidates = [product for product in ordered_candidates if product.id not in viewed_product_ids]
        if unseen_candidates:
            ordered_candidates = unseen_candidates
        if not ordered_candidates:
            retrieved, ordered_candidates = _fallback_catalog_candidates(db, events, limit=8)
            unseen_candidates = [product for product in ordered_candidates if product.id not in viewed_product_ids]
            if unseen_candidates:
                ordered_candidates = unseen_candidates
        if not ordered_candidates:
            raise ValueError("No active catalog products were retrieved.")

        mesh = MeshAIClient()
        generated = _generate_copy(mesh, interest_query, ordered_candidates)
        allowed_ids = {product.id for product in ordered_candidates}
        selected_items = []
        for item in generated.get("items", []):
            try:
                product_id = int(item["product_id"])
            except (KeyError, TypeError, ValueError):
                continue
            if product_id in allowed_ids and product_id not in {selected.product_id for selected in selected_items}:
                selected_items.append(
                    RecommendationItem(
                        product_id=product_id,
                        rank=len(selected_items) + 1,
                        reason=str(item.get("reason", "Matches your recent learning interests."))[:500],
                    )
                )
        if not selected_items:
            raise ValueError("Mesh returned no valid catalog product IDs.")

        recommendation = Recommendation(
            user_id=user_id,
            narrative=str(generated.get("narrative", "Here are a few next steps based on your recent exploration."))[:2000],
            trigger_event_count=meaningful_event_count(db, user_id),
            items=selected_items,
            trace=RecommendationTrace(
                event_ids_json=json.dumps([event.id for event in events]),
                retrieved_products_json=json.dumps(retrieved),
                selected_products_json=json.dumps([item.product_id for item in selected_items]),
                model=mesh.model,
                embedding_model=mesh.embedding_model,
                latency_ms=round((time.perf_counter() - started_at) * 1000, 2),
            ),
        )
        db.add(recommendation)
        db.commit()
        db.refresh(recommendation)
        return recommendation
    finally:
        db.close()


def run_recommendation_job(user_id: int) -> None:
    try:
        generate_recommendation(user_id)
    except Exception:
        logger.exception("Recommendation generation failed for user %s", user_id)
