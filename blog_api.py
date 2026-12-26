"""Isolated public read-only (+ secret-protected write) Blog API on port 8081 for review.bizxthai.com."""
import hmac
import os
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

import db

app = FastAPI(title="BizXThai Local Blog API", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://review.bizxthai.com", "https://bizxthai.com", "http://localhost:3000"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class BlogCreateRequest(BaseModel):
    slug: str = ""
    category: str = "อื่นๆ"
    title: str
    content: str
    excerpt: str = ""
    image_url: str = ""
    affiliate_link: str = ""
    type: str = "single"


@app.on_event("startup")
def on_startup():
    db.init_db()


@app.get("/")
@app.get("/health")
def health():
    return {
        "ok": True,
        "service": "bizxthai-blog-api",
        "port": int(os.getenv("BLOG_API_PORT") or 8081),
        "posts_count": db.get_blog_count(),
    }


@app.get("/api/blog")
def get_blog_list(limit: int = 50, lite: int = 0):
    safe_limit = max(1, min(int(limit), 200))
    posts = db.list_blog_posts(limit=safe_limit, include_content=not bool(lite))
    return JSONResponse(
        content=posts,
        headers={"Cache-Control": "public, max-age=60, stale-while-revalidate=300"},
    )


@app.get("/api/blog/{slug}")
def get_blog_detail(slug: str):
    post = db.get_blog_post(slug)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    return JSONResponse(
        content=post,
        headers={"Cache-Control": "public, max-age=60, stale-while-revalidate=300"},
    )


@app.post("/api/blog", status_code=201)
def create_blog_post(request: Request, payload: BlogCreateRequest):
    client_host = request.client.host if request.client else ""
    secret = (os.getenv("BLOG_API_SECRET") or "").strip()
    is_local = client_host in ("127.0.0.1", "::1", "localhost")
    if not is_local:
        provided = (request.headers.get("X-Blog-Api-Key") or "").strip()
        if not secret or not hmac.compare_digest(provided, secret):
            raise HTTPException(status_code=401, detail="Unauthorized")

    saved = db.save_blog_post(
        slug=payload.slug,
        title=payload.title,
        content=payload.content,
        category=payload.category,
        excerpt=payload.excerpt,
        image_url=payload.image_url,
        affiliate_link=payload.affiliate_link,
        post_type=payload.type,
    )
    slug = saved["slug"]
    return {
        "ok": True,
        "slug": slug,
        "url": f"https://review.bizxthai.com/review/{slug}",
        "post": saved,
    }
