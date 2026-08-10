import json
import os
from threading import Lock
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from .database import Base, engine, get_db
from .digests import deliver_scheduled_digests, digest_enabled, digest_hour
from .mesh_client import MeshAIClient, MeshConfigurationError
from .models import BehaviorEvent, Product, Recommendation, RecommendationDigest, RecommendationFeedback, RecommendationItem, User
from .recommendations import (
    generate_recommendation as generate_user_recommendation,
    latest_recommendation,
    recommendation_refresh_due,
    run_recommendation_job,
)
from .security import hash_password, verify_password
from .vector_store import remove_product, sync_product

load_dotenv()
BASE_DIR = Path(__file__).resolve().parent
Base.metadata.create_all(bind=engine)

app = FastAPI(title=os.getenv("APP_NAME", "SmartReco"))
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "local-development-secret-change-me"),
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
_scheduled_recommendations: set[int] = set()
_recommendation_lock = Lock()
_digest_scheduler: BackgroundScheduler | None = None


def current_user(request: Request, db: Session) -> User | None:
    user_id = request.session.get("user_id")
    return db.get(User, user_id) if user_id else None


def render(request: Request, template: str, db: Session, **context):
    context["current_user"] = current_user(request, db)
    return templates.TemplateResponse(request=request, name=template, context=context)


def require_user(request: Request, db: Session) -> User:
    user = current_user(request, db)
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def require_admin(request: Request, db: Session) -> User:
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def require_api_user(request: Request, db: Session) -> User:
    user = current_user(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def enqueue_recommendation(user_id: int, background_tasks: BackgroundTasks) -> bool:
    with _recommendation_lock:
        if user_id in _scheduled_recommendations:
            return False
        _scheduled_recommendations.add(user_id)

    def job() -> None:
        try:
            run_recommendation_job(user_id)
        finally:
            with _recommendation_lock:
                _scheduled_recommendations.discard(user_id)

    background_tasks.add_task(job)
    return True


class EventPayload(BaseModel):
    event_type: str
    product_id: int | None = None
    search_query: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0, le=86_400)
    metadata: dict[str, str | int | float | bool] = Field(default_factory=dict)


class EventBatch(BaseModel):
    events: list[EventPayload]


@app.on_event("startup")
def seed_development_data() -> None:
    global _digest_scheduler
    db = next(get_db())
    try:
        admin_email = os.getenv("ADMIN_EMAIL", "admin@smartreco.local").lower()
        admin_password = os.getenv("ADMIN_PASSWORD", "ChangeMe123!")
        if db.scalar(select(User).where(User.email == admin_email)) is None:
            db.add(User(email=admin_email, password_hash=hash_password(admin_password), role="admin"))
        demo_products = [
            Product(title="Building AI Agents with Python", description="Learn the foundations of tool-using agents, structured workflows, and reliable evaluation.", category="Artificial Intelligence", difficulty="Intermediate", price=49.0, tags="agents, python, llm"),
            Product(title="Practical FastAPI Development", description="Build maintainable APIs with FastAPI, SQLAlchemy, validation, and background tasks.", category="Backend Development", difficulty="Beginner", price=39.0, tags="fastapi, python, api"),
            Product(title="Practical RAG Applications", description="Build grounded retrieval-augmented generation systems with embeddings, vector search, and evaluation.", category="Artificial Intelligence", difficulty="Intermediate", price=59.0, tags="rag, embeddings, retrieval, chroma"),
            Product(title="Machine Learning Foundations", description="Understand the core concepts behind supervised learning, feature engineering, and model evaluation.", category="Data Science", difficulty="Beginner", price=45.0, tags="machine learning, python, data"),
            Product(title="SQL for Analytics", description="Query, transform, and analyze business data with practical SQL patterns and reporting workflows.", category="Data Engineering", difficulty="Beginner", price=29.0, tags="sql, analytics, data"),
            Product(title="Prompt Engineering for Product Teams", description="Design reliable prompts, evaluation rubrics, and workflows for useful AI-assisted product experiences.", category="AI Product", difficulty="Intermediate", price=35.0, tags="prompts, llm, evaluation"),
            Product(title="Deploying Python AI Applications", description="Ship Python and AI services with Docker, environment configuration, monitoring, and production deployment practices.", category="Cloud and DevOps", difficulty="Advanced", price=69.0, tags="docker, deployment, fastapi, production"),
        ]
        existing_titles = set(db.scalars(select(Product.title)).all())
        db.add_all([product for product in demo_products if product.title not in existing_titles])
        db.commit()
    finally:
        db.close()
    if digest_enabled() and os.getenv("RUN_MAIN", "true") != "false":
        if _digest_scheduler is None or not _digest_scheduler.running:
            _digest_scheduler = BackgroundScheduler(timezone=os.getenv("DIGEST_TIMEZONE", "UTC"))
            _digest_scheduler.add_job(
                deliver_scheduled_digests,
                "cron",
                hour=digest_hour(),
                minute=int(os.getenv("DIGEST_MINUTE", "0")),
                id="smartreco_daily_digest",
                replace_existing=True,
                max_instances=1,
            )
            _digest_scheduler.start()


@app.on_event("shutdown")
def stop_digest_scheduler() -> None:
    global _digest_scheduler
    if _digest_scheduler is not None and _digest_scheduler.running:
        _digest_scheduler.shutdown(wait=False)
    _digest_scheduler = None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def home(request: Request, q: str = "", recommendation_error: str = "", db: Session = Depends(get_db)):
    statement = select(Product).where(Product.is_active.is_(True))
    search_query = q.strip()
    if search_query:
        pattern = f"%{search_query}%"
        statement = statement.where(or_(
            Product.title.ilike(pattern),
            Product.description.ilike(pattern),
            Product.category.ilike(pattern),
            Product.tags.ilike(pattern),
        ))
    products = db.scalars(statement.order_by(Product.created_at.desc())).all()
    user = current_user(request, db)
    recommendation = latest_recommendation(db, user.id) if user else None
    feedback_by_product = {}
    if recommendation:
        feedback_rows = db.scalars(select(RecommendationFeedback).where(
            RecommendationFeedback.user_id == user.id,
            RecommendationFeedback.recommendation_id == recommendation.id,
        )).all()
        feedback_by_product = {row.product_id: row.action for row in feedback_rows}
    recommendation_items = [
        item for item in recommendation.items
        if feedback_by_product.get(item.product_id) != "dismiss"
    ] if recommendation else []
    return render(request, "index.html", db, products=products, search_query=search_query, recommendation=recommendation, recommendation_items=recommendation_items, recommendation_error=recommendation_error, feedback_by_product=feedback_by_product)


@app.get("/products/{product_id}", response_class=HTMLResponse)
def product_detail(product_id: int, request: Request, db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(status_code=404, detail="Product not found")
    return render(request, "product_detail.html", db, product=product, tracking_product_id=product.id)


@app.post("/api/events")
def record_events(payload: EventBatch, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    user = require_api_user(request, db)
    allowed_types = {"page_view", "product_view", "product_click", "save_click", "search", "time_spent", "recommendation_click", "recommendation_save", "recommendation_dismiss"}
    if not payload.events or len(payload.events) > 25:
        raise HTTPException(status_code=422, detail="Send between 1 and 25 events.")

    product_ids = {event.product_id for event in payload.events if event.product_id is not None}
    existing_product_ids = set(db.scalars(select(Product.id).where(Product.id.in_(product_ids))).all()) if product_ids else set()
    rows = []
    for event in payload.events:
        if event.event_type not in allowed_types:
            raise HTTPException(status_code=422, detail=f"Unsupported event type: {event.event_type}")
        if event.product_id is not None and event.product_id not in existing_product_ids:
            raise HTTPException(status_code=422, detail="One or more products do not exist.")
        if event.search_query and len(event.search_query) > 500:
            raise HTTPException(status_code=422, detail="Search query is too long.")
        rows.append(BehaviorEvent(
            user_id=user.id,
            product_id=event.product_id,
            event_type=event.event_type,
            search_query=event.search_query,
            duration_seconds=event.duration_seconds,
            metadata_json=json.dumps(event.metadata)[:4000],
        ))
    db.add_all(rows)
    db.commit()
    queued = enqueue_recommendation(user.id, background_tasks) if recommendation_refresh_due(db, user.id) else False
    return {"accepted": len(rows), "recommendation_queued": queued}


@app.post("/recommendations/generate")
def generate_recommendation_route(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    try:
        generate_user_recommendation(user.id)
    except Exception as exc:
        return RedirectResponse(
            f"/?recommendation_error={str(exc)[:180]}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "register.html", db, error=None)


@app.post("/register")
def register(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    normalized_email = email.strip().lower()
    if len(password) < 8:
        return render(request, "register.html", db, error="Password must be at least 8 characters.")
    if db.scalar(select(User).where(User.email == normalized_email)):
        return render(request, "register.html", db, error="An account with that email already exists.")
    user = User(email=normalized_email, password_hash=hash_password(password), role="user")
    db.add(user)
    db.commit()
    request.session["user_id"] = user.id
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    return render(request, "login.html", db, error=None)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or not verify_password(password, user.password_hash):
        return render(request, "login.html", db, error="Invalid email or password.")
    request.session["user_id"] = user.id
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    metrics = {
        "users": db.scalar(select(func.count(User.id))) or 0,
        "active_products": db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0,
        "events": db.scalar(select(func.count(BehaviorEvent.id))) or 0,
        "recommendations": db.scalar(select(func.count(Recommendation.id))) or 0,
        "digests": db.scalar(select(func.count(RecommendationDigest.id))) or 0,
    }
    sync_status_rows = db.execute(
        select(Product.vector_sync_status, func.count(Product.id))
        .where(Product.is_active.is_(True))
        .group_by(Product.vector_sync_status)
        .order_by(Product.vector_sync_status)
    ).all()
    event_type_rows = db.execute(
        select(BehaviorEvent.event_type, func.count(BehaviorEvent.id))
        .group_by(BehaviorEvent.event_type)
        .order_by(desc(func.count(BehaviorEvent.id)))
        .limit(6)
    ).all()
    feedback_rows = db.execute(
        select(RecommendationFeedback.action, func.count(RecommendationFeedback.id))
        .group_by(RecommendationFeedback.action)
        .order_by(RecommendationFeedback.action)
    ).all()
    digest_rows = db.execute(
        select(RecommendationDigest.status, func.count(RecommendationDigest.id))
        .group_by(RecommendationDigest.status)
        .order_by(RecommendationDigest.status)
    ).all()
    recent_recommendations = db.scalars(
        select(Recommendation)
        .options(selectinload(Recommendation.user), selectinload(Recommendation.items))
        .order_by(Recommendation.created_at.desc())
        .limit(5)
    ).all()
    return render(
        request,
        "admin_dashboard.html",
        db,
        metrics=metrics,
        sync_status_rows=sync_status_rows,
        event_type_rows=event_type_rows,
        feedback_rows=feedback_rows,
        digest_rows=digest_rows,
        recent_recommendations=recent_recommendations,
        mesh_configured=MeshAIClient().configured,
    )


@app.post("/admin/digests/run")
def run_digest_now(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    deliver_scheduled_digests()
    return RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/products", response_class=HTMLResponse)
def admin_products(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    products = db.scalars(select(Product).order_by(Product.created_at.desc())).all()
    return render(request, "admin_products.html", db, products=products, mesh_configured=MeshAIClient().configured)


@app.get("/admin/products/{product_id}/edit", response_class=HTMLResponse)
def edit_product_page(product_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return render(request, "edit_product.html", db, product=product, mesh_configured=MeshAIClient().configured)


@app.post("/admin/products/{product_id}/edit")
def edit_product(
    product_id: int,
    request: Request,
    title: str = Form(...),
    description: str = Form(...),
    category: str = Form(...),
    difficulty: str = Form("Beginner"),
    price: float = Form(0.0),
    tags: str = Form(""),
    db: Session = Depends(get_db),
):
    require_admin(request, db)
    product = db.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    product.title = title.strip()
    product.description = description.strip()
    product.category = category.strip()
    product.difficulty = difficulty.strip()
    product.price = max(price, 0.0)
    product.tags = tags.strip()
    product.vector_sync_status = "pending"
    db.commit()
    try:
        sync_product(product)
        product.vector_sync_status = "synced"
    except MeshConfigurationError:
        product.vector_sync_status = "pending"
    except Exception:
        product.vector_sync_status = "error"
    db.commit()
    return RedirectResponse("/admin/products", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/admin/events", response_class=HTMLResponse)
def admin_events(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    events = db.scalars(select(BehaviorEvent).order_by(BehaviorEvent.created_at.desc()).limit(100)).all()
    return render(request, "admin_events.html", db, events=events)


@app.get("/admin/recommendations", response_class=HTMLResponse)
def admin_recommendations(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    recommendations = db.scalars(
        select(Recommendation)
        .options(
            selectinload(Recommendation.items).selectinload(RecommendationItem.product),
            selectinload(Recommendation.trace),
        )
        .order_by(Recommendation.created_at.desc())
        .limit(50)
    ).all()
    trace_rows = []
    for recommendation in recommendations:
        trace = recommendation.trace
        trace_rows.append({
            "recommendation": recommendation,
            "event_count": len(json.loads(trace.event_ids_json)) if trace else 0,
            "retrieved_count": len(json.loads(trace.retrieved_products_json)) if trace else 0,
        })
    return render(request, "admin_recommendations.html", db, trace_rows=trace_rows)


@app.post("/admin/products")
def create_product(request: Request, title: str = Form(...), description: str = Form(...), category: str = Form(...), difficulty: str = Form("Beginner"), price: float = Form(0.0), tags: str = Form(""), db: Session = Depends(get_db)):
    require_admin(request, db)
    product = Product(title=title.strip(), description=description.strip(), category=category.strip(), difficulty=difficulty.strip(), price=max(price, 0.0), tags=tags.strip())
    db.add(product)
    db.commit()
    try:
        sync_product(product)
        product.vector_sync_status = "synced"
    except MeshConfigurationError:
        product.vector_sync_status = "pending"
    except Exception:
        product.vector_sync_status = "error"
    db.commit()
    return RedirectResponse("/admin/products", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/products/sync")
def sync_pending_products(request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    products = db.scalars(select(Product).where(Product.is_active.is_(True))).all()
    for product in products:
        try:
            sync_product(product)
            product.vector_sync_status = "synced"
        except MeshConfigurationError:
            product.vector_sync_status = "pending"
            break
        except Exception:
            product.vector_sync_status = "error"
    db.commit()
    return RedirectResponse("/admin/products", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/admin/products/{product_id}/delete")
def delete_product(product_id: int, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    product = db.get(Product, product_id)
    if product is not None:
        product.is_active = False
        product.vector_sync_status = "deleted"
        db.commit()
        try:
            remove_product(product_id)
        except Exception:
            product.vector_sync_status = "error"
            db.commit()
    return RedirectResponse("/admin/products", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/recommendations/{recommendation_id}/items/{product_id}/feedback")
def recommendation_feedback(
    recommendation_id: int,
    product_id: int,
    request: Request,
    action: str = Form(...),
    db: Session = Depends(get_db),
):
    user = require_user(request, db)
    if action not in {"save", "dismiss"}:
        raise HTTPException(status_code=422, detail="Unsupported feedback action")
    recommendation_record = db.get(Recommendation, recommendation_id)
    if recommendation_record is None or recommendation_record.user_id != user.id:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    item = next((item for item in recommendation_record.items if item.product_id == product_id), None)
    if item is None:
        raise HTTPException(status_code=404, detail="Recommendation item not found")

    existing = db.scalar(select(RecommendationFeedback).where(
        RecommendationFeedback.user_id == user.id,
        RecommendationFeedback.recommendation_id == recommendation_id,
        RecommendationFeedback.product_id == product_id,
        RecommendationFeedback.action == action,
    ))
    if existing is None:
        db.add(RecommendationFeedback(
            user_id=user.id,
            recommendation_id=recommendation_id,
            product_id=product_id,
            action=action,
        ))
    db.add(BehaviorEvent(
        user_id=user.id,
        product_id=product_id,
        event_type=f"recommendation_{action}",
        metadata_json=json.dumps({"recommendation_id": recommendation_id}),
    ))
    db.commit()
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
