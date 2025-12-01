from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Request, HTTPException, Response, Depends, APIRouter
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from services import redis
import sentry
import os
from contextlib import asynccontextmanager
from agentpress.thread_manager import ThreadManager
from services.supabase import DBConnection
from datetime import datetime, timezone
from utils.config import config, EnvMode
import asyncio
from utils.logger import logger, structlog
import time
from collections import OrderedDict
from typing import Dict, Any

from pydantic import BaseModel
import uuid
# Import the agent API module
from agent import api as agent_api
from agent import workflows as workflows_api
from sandbox import api as sandbox_api
from services import billing as billing_api
from flags import api as feature_flags_api
from services import transcription as transcription_api
import sys
from services import email_api
from triggers import api as triggers_api
from pipedream import api as pipedream_api


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Initialize managers
db = DBConnection()
instance_id = "single"

# Rate limiter state
ip_tracker = OrderedDict()
MAX_CONCURRENT_IPS = 25

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting up FastAPI application with instance ID: {instance_id} in {config.ENV_MODE.value} mode")
    try:
        await db.initialize()
        
        agent_api.initialize(
            db,
            instance_id
        )
        
        # Initialize workflow API
        workflows_api.initialize(db, instance_id)
        
        sandbox_api.initialize(db)
        
        # Initialize Redis connection
        from services import redis
        try:
            await redis.initialize_async()
            logger.info("Redis connection initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize Redis connection: {e}")
            # Continue without Redis - the application will handle Redis failures gracefully
        
        # Start background tasks
        # asyncio.create_task(agent_api.restore_running_agent_runs())
        
        # Initialize triggers API
        triggers_api.initialize(db)

        # Initialize pipedream API
        pipedream_api.initialize(db)
        
        yield
        
        # Clean up agent resources
        logger.info("Cleaning up agent resources")
        await agent_api.cleanup()
        
        # Clean up Redis connection
        try:
            logger.info("Closing Redis connection")
            await redis.close()
            logger.info("Redis connection closed successfully")
        except Exception as e:
            logger.error(f"Error closing Redis connection: {e}")
        
        # Clean up database connection
        logger.info("Disconnecting from database")
        await db.disconnect()
    except Exception as e:
        logger.error(f"Error during application startup: {e}")
        raise

app = FastAPI(lifespan=lifespan)

@app.middleware("http")
async def log_requests_middleware(request: Request, call_next):
    structlog.contextvars.clear_contextvars()

    request_id = str(uuid.uuid4())
    start_time = time.time()
    client_ip = request.client.host if request.client else "unknown"
    method = request.method
    path = request.url.path
    query_params = str(request.query_params)

    structlog.contextvars.bind_contextvars(
        request_id=request_id,
        client_ip=client_ip,
        method=method,
        path=path,
        query_params=query_params
    )

    # Log the incoming request
    logger.info(f"Request started: {method} {path} from {client_ip} | Query: {query_params}")
    
    try:
        response = await call_next(request)
        process_time = time.time() - start_time
        logger.debug(f"Request completed: {method} {path} | Status: {response.status_code} | Time: {process_time:.2f}s")
        return response
    except Exception as e:
        process_time = time.time() - start_time
        logger.error(f"Request failed: {method} {path} | Error: {str(e)} | Time: {process_time:.2f}s")
        raise

# Define allowed origins based on environment
# Start with production domains and then extend for local/staging as needed
allowed_origins = ["https://www.suna.so", "https://suna.so"]
allow_origin_regex = None

# Allow adding extra allowed origins via environment variable(s).
# Use a comma-separated ALLOWED_ORIGINS or a single FRONTEND_URL env var to add your Vercel/Replit origin.
extra = os.getenv("ALLOWED_ORIGINS")
if extra:
    for o in [x.strip() for x in extra.split(',') if x.strip()]:
        allowed_origins.append(o)

frontend_url_env = os.getenv("FRONTEND_URL") or os.getenv("NEXT_PUBLIC_URL") or os.getenv("NEXT_PUBLIC_FRONTEND_URL")
if frontend_url_env:
    # Ensure frontend url is present in the allow list
    if frontend_url_env not in allowed_origins:
        allowed_origins.append(frontend_url_env)

# Also allow Render backend URL (for internal or cross-region requests)
render_backend_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("BACKEND_URL")
if render_backend_url:
    if render_backend_url not in allowed_origins:
        allowed_origins.append(render_backend_url)

# Add local development origins (include common localhost variants and ports)
if config.ENV_MODE == EnvMode.LOCAL:
    allowed_origins.extend([
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ])
    # Allow any localhost origin on any port to simplify local development
    allow_origin_regex = r"^http://(localhost|127\.0\.0\.1)(:\\d+)?$"

# Add staging-specific origins
if config.ENV_MODE == EnvMode.STAGING:
    allowed_origins.append("https://staging.suna.so")
    allowed_origins.append("http://localhost:3000")
    allow_origin_regex = r"https://suna-.*-prjcts\.vercel\.app"

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=allow_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Project-Id", "X-MCP-URL", "X-MCP-Type", "X-MCP-Headers"],
)

# Development fallback: ensure CORS headers are always present for local dev.
# This helps when an error/exception path might otherwise omit the usual CORS headers
# (some reverse proxies or error handlers can drop them). Keep this limited to LOCAL.
if config.ENV_MODE == EnvMode.LOCAL:
    @app.middleware("http")
    async def add_cors_headers(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception as e:
            # If an exception occurs, create a simple JSON response so we can still set headers
            logger.error(f"Unhandled exception in request: {e}")
            from fastapi.responses import JSONResponse
            response = JSONResponse(status_code=500, content={"detail": str(e)})
        # Ensure permissive CORS headers in local development to avoid browser blocks
        # Prefer echoing back the Origin header (required when allow_credentials is true)
        origin = request.headers.get("origin") or "*"
        response.headers.setdefault("Access-Control-Allow-Origin", origin)
        response.headers.setdefault("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        response.headers.setdefault("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Project-Id, X-MCP-URL, X-MCP-Type, X-MCP-Headers")
        response.headers.setdefault("Access-Control-Allow-Credentials", "true")
        # Tell caches that the response varies by Origin
        existing_vary = response.headers.get("Vary")
        if existing_vary:
            if "Origin" not in [v.strip() for v in existing_vary.split(',')]:
                response.headers["Vary"] = f"{existing_vary}, Origin"
        else:
            response.headers.setdefault("Vary", "Origin")

        # Shortcut OPTIONS requests to a lightweight 200 response to avoid downstream errors
        if request.method == "OPTIONS":
            from fastapi.responses import PlainTextResponse
            return PlainTextResponse("OK", status_code=200, headers=dict(response.headers))
        return response

# Create a main API router
api_router = APIRouter()

# Include all API routers without individual prefixes
api_router.include_router(workflows_api.router)
api_router.include_router(agent_api.router)
api_router.include_router(sandbox_api.router)
api_router.include_router(billing_api.router)
api_router.include_router(feature_flags_api.router)

from mcp_service import api as mcp_api
from mcp_service import secure_api as secure_mcp_api
from mcp_service import template_api as template_api

api_router.include_router(mcp_api.router)
api_router.include_router(secure_mcp_api.router, prefix="/secure-mcp")
api_router.include_router(template_api.router, prefix="/templates")

api_router.include_router(transcription_api.router)
api_router.include_router(email_api.router)

from knowledge_base import api as knowledge_base_api
api_router.include_router(knowledge_base_api.router)

api_router.include_router(triggers_api.router)
api_router.include_router(pipedream_api.router)

# Workaround signup endpoint using Supabase Admin API
import os
import httpx

class SignupRequest(BaseModel):
    email: str
    password: str

@api_router.post("/auth/signup")
async def signup_workaround(request: SignupRequest):
    """
    Workaround signup endpoint that uses Supabase Admin API (service_role key)
    to bypass email validation issues in the standard signup flow.
    This is a temporary fix for local development.
    """
    try:
        service_role_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        supabase_url = os.getenv("SUPABASE_URL")
        
        if not service_role_key or not supabase_url:
            raise HTTPException(status_code=500, detail="Supabase credentials not configured")
        
        # Use admin API to create user (bypasses broken email validation)
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{supabase_url}/auth/v1/admin/users",
                headers={
                    "apikey": service_role_key,
                    "Authorization": f"Bearer {service_role_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "email": request.email,
                    "password": request.password,
                    "email_confirm": True  # Auto-confirm email to skip verification
                },
                timeout=10
            )
        
        if response.status_code >= 400:
            error_data = response.json() if response.text else {}
            logger.error(f"Supabase admin signup failed: {response.status_code} - {error_data}")
            raise HTTPException(status_code=response.status_code, detail=error_data.get("msg", "Signup failed"))
        
        user_data = response.json()
        logger.info(f"User created via admin API: {request.email}")
        
        return {
            "success": True,
            "user": {
                "id": user_data.get("id"),
                "email": user_data.get("email"),
                "email_confirmed_at": user_data.get("email_confirmed_at")
            },
            "message": "Account created successfully!"
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Signup error: {e}")
        raise HTTPException(status_code=500, detail=f"Signup failed: {str(e)}")


class OpenAIProxyRequest(BaseModel):
    model: str
    messages: list
    max_tokens: int | None = None
    temperature: float | None = 0.7


@api_router.post("/proxy/openai/chat-completions")
async def proxy_openai_chat(request: OpenAIProxyRequest):
    """Proxy endpoint to call OpenAI Chat Completions from the server.

    This centralizes the API key on the server, allows retry/backoff, and prevents
    putting secret keys in the frontend.
    """
    try:
        openai_key = os.getenv("OPENAI_API_KEY") or config.OPENAI_API_KEY
        if not openai_key:
            raise HTTPException(status_code=500, detail="OpenAI API key not configured on server")

        url = "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": request.model,
            "messages": request.messages,
        }
        if request.max_tokens is not None:
            payload["max_tokens"] = request.max_tokens
        if request.temperature is not None:
            payload["temperature"] = request.temperature

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {openai_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )

        if resp.status_code >= 400:
            logger.error(f"OpenAI proxy error: {resp.status_code} {resp.text}")
            raise HTTPException(status_code=resp.status_code, detail=resp.text)

        return JSONResponse(status_code=200, content=resp.json())

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"OpenAI proxy exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@api_router.get("/health")
async def health_check():
    logger.info("Health check endpoint called")
    return {
        "status": "ok", 
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "instance_id": instance_id
    }

@api_router.get("/health-docker")
async def health_check():
    logger.info("Health docker check endpoint called")
    try:
        client = await redis.get_client()
        await client.ping()
        db = DBConnection()
        await db.initialize()
        db_client = await db.client
        await db_client.table("threads").select("thread_id").limit(1).execute()
        logger.info("Health docker check complete")
        return {
            "status": "ok", 
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "instance_id": instance_id
        }
    except Exception as e:
        logger.error(f"Failed health docker check: {e}")
        raise HTTPException(status_code=500, detail="Health check failed")


app.include_router(api_router, prefix="/api")


if __name__ == "__main__":
    import uvicorn
    
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    
    workers = 4
    
    logger.info(f"Starting server on 0.0.0.0:8000 with {workers} workers")
    uvicorn.run(
        "api:app", 
        host="0.0.0.0", 
        port=8000,
        workers=workers,
        loop="asyncio"
    )