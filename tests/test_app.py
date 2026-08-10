import json
import uuid

from sqlalchemy import select

from app.database import SessionLocal
from app.digests import deliver_digest_for_user
from app.models import BehaviorEvent, Product, Recommendation, RecommendationDigest, RecommendationItem, RecommendationTrace, User
from app.recommendations import generate_recommendation


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_registration_and_event_ingestion(client):
    email = f"learner-{uuid.uuid4().hex[:8]}@example.com"
    response = client.post("/register", data={"email": email, "password": "Learning123!"}, follow_redirects=False)
    assert response.status_code == 303

    response = client.post("/api/events", json={"events": [
        {"event_type": "product_view", "product_id": 1},
        {"event_type": "search", "search_query": "retrieval augmented generation"},
    ]})
    assert response.status_code == 200
    assert response.json()["accepted"] == 2


def test_admin_page_requires_authentication(client):
    response = client.get("/admin/products", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_admin_dashboard_shows_operational_metrics(client):
    response = client.post(
        "/login",
        data={"email": "admin@smartreco.local", "password": "ChangeMe123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    response = client.get("/admin")
    assert response.status_code == 200
    assert "Recommendation operations" in response.text
    assert "Active courses" in response.text
    assert "Top behavioral signals" in response.text


def test_admin_recommendations_labels_missing_trace(client):
    response = client.post(
        "/login",
        data={"email": "admin@smartreco.local", "password": "ChangeMe123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    db = SessionLocal()
    admin = db.scalar(select(User).where(User.email == "admin@smartreco.local"))
    product = db.scalar(select(Product).order_by(Product.id))
    recommendation = Recommendation(
        user_id=admin.id,
        narrative="Legacy recommendation without trace.",
        trigger_event_count=0,
        items=[RecommendationItem(product_id=product.id, rank=1, reason="Legacy record.")],
    )
    db.add(recommendation)
    db.commit()
    db.close()

    response = client.get("/admin/recommendations")
    assert response.status_code == 200
    assert "Legacy recommendation without trace." in response.text
    assert "Trace unavailable" in response.text


def test_recommendation_stores_trace(monkeypatch, client):
    email = f"trace-{uuid.uuid4().hex[:8]}@example.com"
    client.post("/register", data={"email": email, "password": "Learning123!"})
    db = SessionLocal()
    user = db.scalar(select(User).where(User.email == email))
    products = db.scalars(select(Product).order_by(Product.id)).all()
    db.add_all([
        BehaviorEvent(user_id=user.id, product_id=products[0].id, event_type="product_view"),
        BehaviorEvent(user_id=user.id, product_id=products[1].id, event_type="product_click"),
        BehaviorEvent(user_id=user.id, event_type="search", search_query="AI agents"),
    ])
    db.commit()
    user_id = user.id
    candidate_id = products[2].id
    db.close()


def test_digest_generation_records_skipped_delivery(monkeypatch, client):
    email = f"digest-{uuid.uuid4().hex[:8]}@example.com"
    client.post("/register", data={"email": email, "password": "Learning123!"})
    db = SessionLocal()
    user = db.scalar(select(User).where(User.email == email))
    products = db.scalars(select(Product).order_by(Product.id)).all()
    db.add_all([
        BehaviorEvent(user_id=user.id, product_id=products[0].id, event_type="product_view"),
        BehaviorEvent(user_id=user.id, product_id=products[1].id, event_type="product_click"),
        BehaviorEvent(user_id=user.id, event_type="search", search_query="RAG systems"),
    ])
    db.commit()
    user_id = user.id
    candidate_id = products[2].id
    db.close()

    class FakeMesh:
        model = "test/chat-model"
        embedding_model = "test/embedding-model"

        def chat(self, messages, **kwargs):
            return json.dumps({"narrative": "Your recent RAG exploration points to a practical next step.", "items": [{"product_id": candidate_id, "reason": "It extends the learner's retrieval interest."}]})

    monkeypatch.setattr("app.recommendations.search_products", lambda query, limit=8: [{"product_id": candidate_id, "distance": 0.08, "document": "candidate"}])
    monkeypatch.setattr("app.recommendations.MeshAIClient", FakeMesh)
    monkeypatch.setattr("app.digests.smtp_configured", lambda: False)

    digest = deliver_digest_for_user(user_id)

    db = SessionLocal()
    stored = db.get(RecommendationDigest, digest.id)
    assert stored is not None
    assert stored.status == "skipped"
    assert "Your SmartReco learning picks" == stored.subject
    assert "retrieval interest" in stored.body
    db.close()

    class FakeMesh:
        model = "test/chat-model"
        embedding_model = "test/embedding-model"

        def chat(self, messages, **kwargs):
            return json.dumps({"narrative": "A focused next step.", "items": [{"product_id": candidate_id, "reason": "Matches the learner's AI interest."}]})

    monkeypatch.setattr("app.recommendations.search_products", lambda query, limit=8: [{"product_id": candidate_id, "distance": 0.12, "document": "candidate"}])
    monkeypatch.setattr("app.recommendations.MeshAIClient", FakeMesh)
    recommendation = generate_recommendation(user_id)

    db = SessionLocal()
    stored = db.get(Recommendation, recommendation.id)
    trace = db.scalar(select(RecommendationTrace).where(RecommendationTrace.recommendation_id == recommendation.id))
    assert stored is not None
    assert trace is not None
    assert json.loads(trace.event_ids_json)
    assert json.loads(trace.retrieved_products_json)[0]["product_id"] == candidate_id
    assert json.loads(trace.selected_products_json) == [candidate_id]
    db.close()
