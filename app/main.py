"""Main application module for the Speaking Meeting Bot API."""

import argparse
import asyncio
import logging
import os
import sys

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from app.customer_webhooks import webhooks as customer_webhooks
from app.routes import router as app_router
from app.websockets import websocket_router
from utils import sidecar
from meetingbaas_pipecat.utils.logger import configure_logger
from utils.runtime import build_public_base_url, get_state_dir, parse_cors_origins
from utils.provider_usage_report import replay_loop
from utils.usage_meter import usage_dir
from utils.ngrok import load_ngrok_urls
from core.admin_server import start_admin_server_from_env
from core.drain import is_draining
from utils.pod_routing import pod_name

# Configure logging with the prettier logger
logger = configure_logger()
logger.name = "meetingbaas-api"  # Set logger name after configuring
APP_VERSION = os.getenv("APP_VERSION", "0.1.0")

# Set logging level for pipecat WebSocket client to WARNING to reduce noise
pipecat_ws_logger = logging.getLogger("pipecat.transports.websocket.client")
pipecat_ws_logger.setLevel(logging.WARNING)


async def api_key_middleware(request: Request, call_next):
    """Middleware to check for MeetingBaas API key in headers."""
    # Skip API key check for docs and openapi endpoints.
    # /webhook is exempt too: MeetingBaas status callbacks (in_call_recording,
    # call_ended, …) don't carry our API key, and the handler only matches the
    # payload's bot_id against bots we launched ourselves. Blocking it meant
    # the ready signal never arrived and every bot sat mute through the full
    # 60s ready-wait timeout before speaking its entry message.
    if request.url.path in ["/docs", "/openapi.json", "/redoc", "/health", "/ready", "/", "/webhook"]:
        return await call_next(request)
    # A sidecar collects its bot's configuration with the token on its audio URL instead.
    if request.url.path.startswith(sidecar.CONFIG_PATH + "/"):
        return await call_next(request)

    api_key = request.headers.get("x-meeting-baas-api-key")
    if not api_key:
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"message": "Missing MeetingBaas API key in x-meeting-baas-api-key header"},
        )

    # Add the API key to the request state for use in routes
    request.state.api_key = api_key
    return await call_next(request)


def create_app() -> FastAPI:
    """
    Create and configure the FastAPI application.

    Returns:
        A configured FastAPI application
    """
    app = FastAPI(
        title="Speaking Meeting Bot API",
        description="API for deploying AI-powered speaking agents in video meetings. Combines MeetingBaas for meeting connectivity with Pipecat for voice AI processing.",
        version=APP_VERSION,
        contact={
            "name": "Speaking Bot API by MeetingBaas",
            "url": "https://meetingbaas.com",
        },
        openapi_url="/openapi.json",  # Explicitly set the OpenAPI schema URL
        docs_url="/docs",  # Swagger UI path
        # redoc_url="/redoc",  # Explicitly set the ReDoc URL
    )

    # Add API key middleware
    app.middleware("http")(api_key_middleware)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_without_input(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FastAPI's default 422 echoes the offending input back. Request bodies
        # can carry secrets (credentials.*, mcp.servers[].headers), so return
        # the location, message and type only.
        errors = [
            {k: v for k, v in error.items() if k not in ("input", "ctx")}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": errors},
        )

    @app.on_event("startup")
    async def _warm_pipecat_imports() -> None:
        # One throwaway --warmup child so real bot spawns don't pay the
        # multi-minute cold import of pipecat/torch/LLM SDKs (see core/process).
        from core.process import start_pipecat_warmup

        start_pipecat_warmup()

    @app.on_event("startup")
    async def _collect_sidecar_call() -> None:
        # Sidecar container: wait for the recording bot to hand over its call.
        if sidecar.sidecar_dir():
            from app.sidecar_worker import collect_call

            asyncio.get_running_loop().create_task(collect_call(sidecar.sidecar_dir()))

    @app.on_event("startup")
    async def _serve_rollout_admin() -> None:
        start_admin_server_from_env()

    @app.on_event("startup")
    async def _replay_unreported_usage() -> None:
        # Usage ledgers the API could not take at call end are sent again
        # from here, long after their bots are forgotten.
        from meetingbaas_pipecat.utils.logger import logger

        asyncio.get_running_loop().create_task(
            replay_loop(usage_dir(get_state_dir()), log=logger.info)
        )

    # Set the server URL for the OpenAPI schema
    app.openapi_schema = None  # Clear any existing schema

    # Override the openapi method to add server information
    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema

        openapi_schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
            webhooks=app.webhooks.routes,
        )

        # Ensure we extend, not replace, existing components
        components = openapi_schema.setdefault("components", {})
        security_schemes = components.setdefault("securitySchemes", {})
        security_schemes["ApiKeyAuth"] = {
            "type": "apiKey",
            "in": "header",
            "name": "x-meeting-baas-api-key",
            "description": "MeetingBaas API key for authentication",
        }
        
        schemas = components.setdefault("schemas", {})
        schemas.update(
            {
                "PersonaImageRequest": {
                    "type": "object",
                    "required": ["name", "description"],
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name of the persona to generate an image for"
                        },
                        "description": {
                            "type": "string",
                            "description": "Detailed description of the persona's appearance and characteristics"
                        },
                        "gender": {
                            "type": "string",
                            "description": "Gender of the persona (optional)",
                            "enum": ["male", "female", "non-binary"]
                        },
                        "characteristics": {
                            "type": "array",
                            "items": {
                                "type": "string"
                            },
                            "description": "List of specific characteristics or features of the persona"
                        }
                    }
                },
                "PersonaImageResponse": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Name of the persona"
                        },
                        "image_url": {
                            "type": "string",
                            "description": "URL of the generated image"
                        },
                        "generated_at": {
                            "type": "string",
                            "format": "date-time",
                            "description": "Timestamp when the image was generated"
                        }
                    }
                }
            }
        )

        # Apply security globally
        openapi_schema["security"] = [{"ApiKeyAuth": []}]

        # Update the paths to include the required description parameter
        if "paths" in openapi_schema:
            if "/personas/generate-image" in openapi_schema["paths"]:
                openapi_schema["paths"]["/personas/generate-image"]["post"]["requestBody"] = {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/PersonaImageRequest"
                            }
                        }
                    }
                }

        openapi_schema["servers"] = [
            {
                "url": "https://speaking.meetingbaas.com",
                "description": "Production server",
            },
            {"url": "/", "description": "Local development server"},
        ]
        app.openapi_schema = openapi_schema
        return app.openapi_schema

    app.openapi = custom_openapi

    cors_origins = parse_cors_origins(os.getenv("CORS_ALLOW_ORIGINS"))
    allow_credentials = "*" not in cors_origins

    # Add CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Include the routers
    app.include_router(app_router)
    app.include_router(websocket_router)
    # Declared only: the callback_url events, so they appear in the OpenAPI document
    app.webhooks.include_router(customer_webhooks)

    # Add a health endpoint
    # Operational endpoints stay out of the public OpenAPI document (and the
    # generated docs); they are still served.
    @app.get("/health", tags=["system"], include_in_schema=False)
    async def health():
        """Health check endpoint"""
        public_base_url = os.getenv("BASE_URL")
        return {
            "status": "ok",
            "service": "speaking-meeting-bot",
            "version": APP_VERSION,
            "pod": pod_name(),
            "public_base_url": public_base_url,
            "endpoints": [
                {
                    "path": "/bots",
                    "method": "POST",
                    "description": "Create a bot that joins a meeting",
                },
                {
                    "path": "/bots/{bot_id}",
                    "method": "DELETE",
                    "description": "Remove a bot using its bot ID",
                },
                {
                    "path": "/personas/generate-image",
                    "method": "POST",
                    "description": "Generate a persona image",
                },
                {"path": "/", "method": "GET", "description": "API root endpoint"},
                {
                    "path": "/health",
                    "method": "GET",
                    "description": "Health check endpoint",
                },
                {
                    "path": "/ws/{client_id}",
                    "method": "WebSocket",
                    "description": "WebSocket endpoint for client connections",
                },
                {
                    "path": "/pipecat/{client_id}",
                    "method": "WebSocket",
                    "description": "WebSocket endpoint for Pipecat connections",
                },
            ],
        }

    @app.get("/ready", tags=["system"], include_in_schema=False)
    async def ready(request: Request):
        """Readiness endpoint with externally visible base URL resolution."""
        # Draining: the Service must stop sending new bots here while the
        # live ones finish, so readiness fails on purpose.
        if is_draining():
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "draining",
                    "service": "speaking-meeting-bot",
                    "version": APP_VERSION,
                    "pod": pod_name(),
                },
            )
        return {
            "status": "ready",
            "service": "speaking-meeting-bot",
            "version": APP_VERSION,
            "pod": pod_name(),
            "public_base_url": build_public_base_url(
                request, configured_base_url=os.getenv("BASE_URL")
            ),
            "cors": {
                "allow_origins": cors_origins,
                "allow_credentials": allow_credentials,
            },
        }

    return app


def start_server(host: str = "0.0.0.0", port: int = 7014, local_dev: bool = False):
    """Start the Uvicorn server for the FastAPI application."""
    # If the PORT environment variable is set, use it; otherwise, use the default.
    try:
        server_port = int(os.getenv("PORT", str(port)))
    except ValueError:
        logger.error(
            f"Invalid value for PORT environment variable: {os.getenv('PORT')}. "
            f"Falling back to default port {port}."
        )
        server_port = port
    logger.info(f"Starting server on {host}:{server_port}")

    if local_dev:
        print("\n⚠️ Starting in local development mode")
        # Cache the ngrok URLs at server start
        ngrok_urls = load_ngrok_urls()

        if ngrok_urls:
            print(f"✅ {len(ngrok_urls)} Bot(s) available from Ngrok")
            for i, url in enumerate(ngrok_urls):
                print(f"  Bot {i + 1}: {url}")
        else:
            print(
                "⚠️ No ngrok URLs configured. Using auto-detection for WebSocket URLs."
            )
        print("\n")

    logger.info(f"Starting WebSocket server on {host}:{server_port}")

    # Pass the local_dev flag as a command-line argument to the uvicorn process
    args = [
        sys.executable,
        "-m",
        "uvicorn",
        "app:app",  # Use the app from app/__init__.py
        "--host",
        host,
        "--port",
        str(server_port),
        # Keep websocket peers alive through load spikes: with the 20s default
        # ping timeout, a starved event loop (e.g. while a Pipecat child cold-
        # imports torch) let the audio sockets die with "keepalive ping
        # timeout" mid-warmup. Pings still flow every 20s; peers just get 60s
        # to answer before the connection is declared dead.
        "--ws-ping-interval",
        "20",
        "--ws-ping-timeout",
        "60",
    ]

    if local_dev:
        args.extend(["--reload"])

        # Create a file that uvicorn will read on startup to set LOCAL_DEV_MODE
        with open(".local_dev_mode", "w") as f:
            f.write("true")
    else:
        # Make sure we don't have the flag set if not in local dev mode
        if os.path.exists(".local_dev_mode"):
            os.remove(".local_dev_mode")

    # Use os.execv to replace the current process with uvicorn
    # This way all arguments are directly passed to uvicorn
    os.execv(sys.executable, args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Start the MeetingBaas Bot API server")
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind to")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("PORT", "7014")), # Read from env var, fallback to 7014
        help="Port to listen on",
    )
    parser.add_argument(
        "--local-dev",
        action="store_true",
        help="Run in local development mode with ngrok",
    )

    args = parser.parse_args()
    start_server(args.host, args.port, args.local_dev)
