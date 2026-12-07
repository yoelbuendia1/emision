"""
client_context.py - Middleware para validación y contexto de cliente.

Este middleware resuelve el cliente desde ROOT_PATH/CLIENTE (y soporta rutas
legadas con {cliente} en el path), carga configuración y mapping desde
cache/MongoDB, y los inyecta en request.state para uso posterior.
"""

import re
import os
import logging
import threading
from dotenv import load_dotenv
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp
from typing import Callable, Awaitable
from pymongo import MongoClient

from utils.config_cache import get_client_config_cached, init_config_cache

load_dotenv()

# Cliente por defecto (modo single-tenant)
# Si se define, el middleware siempre usará este cliente para rutas que lo requieren.
DEFAULT_CLIENTE = os.getenv("DEFAULT_CLIENTE", "llano_dla_torre").strip() or "llano_dla_torre"

# Patrones de compatibilidad para rutas legadas con {cliente} explícito
LEGACY_CLIENT_ROUTE_PATTERNS = [
    re.compile(r"^/emision/([^/]+)$"),
    re.compile(r"^/emision/([^/]+)/batch$"),
    re.compile(r"^/emision/([^/]+)/batch/retry$"),
    re.compile(r"^/cancelacion/([^/]+)$"),
]

# Rutas que requieren cliente (resuelto por ROOT_PATH/CLIENTE)
CLIENT_REQUIRED_PREFIXES = ("/emision", "/cancelacion")

# Rutas que no requieren validación de cliente
SKIP_ROUTES = ["/", "/docs", "/openapi.json", "/redoc", "/health"]


def _normalize_path_for_matching(path: str) -> str:
    """Normaliza paths para matching de rutas.

    Soporta escenarios donde el cliente viene como primer segmento del path,
    por ejemplo: '/llano_dla_torre/emision' -> '/emision'.
    """
    if not path:
        return path

    if DEFAULT_CLIENTE and path.startswith(f"/{DEFAULT_CLIENTE}/"):
        stripped = path[len(f"/{DEFAULT_CLIENTE}"):]
        return stripped if stripped.startswith("/") else f"/{stripped}"

    return path


class ClientContextMiddleware(BaseHTTPMiddleware):
    """
    Middleware que inyecta el contexto del cliente en cada request.
    
    - Resuelve cliente desde ruta legada o ROOT_PATH/CLIENTE
    - Carga configuración y mapping desde cache/MongoDB
    - Valida que el cliente exista
    - Inyecta datos en request.state
    """
    
    def __init__(self, app: ASGIApp, mongo_uri: str = None):
        """
        Inicializa el middleware.
        
        Args:
            app: Aplicación ASGI
            mongo_uri: URI de conexión a MongoDB (default: env var MONGODB_URI)
        """
        super().__init__(app)
        self.mongo_uri = mongo_uri or os.getenv("MONGODB_URI", "")
        self._mongo_client = None
        self._initialized = False
        self._mongo_lock = threading.Lock()
    
    def _get_mongo_client(self) -> MongoClient:
        """Obtiene o reconecta automáticamente el cliente MongoDB si dejó de ser Primario."""
        # Fast path sin lock cuando ya está conectado en modo Replica Set nativo
        if self._mongo_client is not None and not getattr(
            self._mongo_client.options, "direct_connection", False
        ):
            return self._mongo_client

        with self._mongo_lock:
            from utils.util_dependencies import ensure_primary_mongo_client

            previous_client = self._mongo_client
            self._mongo_client = ensure_primary_mongo_client(
                self._mongo_client, self.mongo_uri
            )
            if not self._initialized or self._mongo_client is not previous_client:
                # Inicializar/actualizar cache con el cliente activo
                init_config_cache(self._mongo_client)
                self._initialized = True
            return self._mongo_client
    
    def _extract_cliente(self, path: str) -> str | None:
        """
        Extrae cliente desde rutas legadas con parámetro explícito.
        
        Args:
            path: Path del request
            
        Returns:
            Nombre del cliente o None si no aplica
        """
        for pattern in LEGACY_CLIENT_ROUTE_PATTERNS:
            match = pattern.match(path)
            if match:
                return match.group(1)
        return None

    def _extract_cliente_from_root_path(self, request: Request) -> str | None:
        """Resuelve cliente exclusivamente desde root_path (sin '/')."""
        root_path_scope = (request.scope.get("root_path") or "").strip("/")
        root_path_env = (os.getenv("ROOT_PATH", "") or "").strip("/")

        for candidate_path in (root_path_scope, root_path_env):
            if not candidate_path:
                continue
            segments = [segment for segment in candidate_path.split("/") if segment]
            if not segments:
                continue
            candidate = segments[-1]
            if candidate.startswith("{") and candidate.endswith("}"):
                continue
            return candidate
        return None

    def _resolve_cliente(self, request: Request) -> str | None:
        """Resuelve cliente considerando rutas legadas y configuración de despliegue."""
        # Usar el path del scope (sin root_path) para que funcione detrás de
        # reverse proxies o cuando FastAPI se monta con root_path='/<cliente>'.
        raw_path = request.scope.get("path") or request.url.path
        path = _normalize_path_for_matching(raw_path)

        # Modo single-tenant: forzar el cliente para rutas que lo requieren
        if DEFAULT_CLIENTE and path.startswith(CLIENT_REQUIRED_PREFIXES):
            return DEFAULT_CLIENTE

        cliente = self._extract_cliente(path)
        if cliente:
            return cliente

        if path.startswith(CLIENT_REQUIRED_PREFIXES):
            return self._extract_cliente_from_root_path(request)

        return None
    
    async def dispatch(
        self, 
        request: Request, 
        call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """
        Procesa cada request, inyectando contexto de cliente si aplica.
        """
        # Path efectivo sin root_path; importante cuando el request llega como
        # '/<cliente>/emision' pero la ruta real es '/emision'.
        raw_path = request.scope.get("path") or request.url.path
        path = _normalize_path_for_matching(raw_path)
        
        # Saltar rutas que no requieren cliente
        if path in SKIP_ROUTES or path.startswith("/docs") or path.startswith("/openapi"):
            return await call_next(request)
        
        # Resolver cliente desde ruta legada o ROOT_PATH/CLIENTE
        cliente = self._resolve_cliente(request)
        
        if cliente is None:
            if path.startswith(CLIENT_REQUIRED_PREFIXES):
                return Response(
                    content="<error><mensaje>No se pudo resolver el cliente desde ROOT_PATH</mensaje></error>",
                    status_code=400,
                    media_type="application/xml"
                )
            return await call_next(request)
        
        try:
            # Obtener cliente MongoDB
            conn_mongo = self._get_mongo_client()
            
            # Obtener configuración y mapping desde cache/MongoDB
            client_config, client_mapping = get_client_config_cached(conn_mongo, cliente)
            
            # Validar que exista configuración para el cliente
            if client_config is None and client_mapping is None:
                return Response(
                    content=f"<error><mensaje>Cliente '{cliente}' no encontrado o sin configuración</mensaje></error>",
                    status_code=404,
                    media_type="application/xml"
                )
            
            # Inyectar datos en request.state
            request.state.cliente = cliente
            request.state.client_config = client_config
            request.state.client_mapping = client_mapping
            request.state.conn_mongo = conn_mongo
            
        except Exception as e:
            logging.getLogger("api_emision_global").exception(
                "Error en ClientContextMiddleware (path=%s raw_path=%s cliente=%s)",
                path,
                raw_path,
                cliente,
            )
            return Response(
                content=f"<error><mensaje>Error al cargar configuración del cliente: {str(e)}</mensaje></error>",
                status_code=500,
                media_type="application/xml"
            )
        
        return await call_next(request)


def get_client_from_state(request: Request) -> str:
    """
    Obtiene el nombre del cliente desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Nombre del cliente
        
    Raises:
        ValueError: Si no hay cliente en el request
    """
    cliente = getattr(request.state, "cliente", None)
    if cliente is None:
        raise ValueError("No se encontró cliente en el request state")
    return cliente


def get_client_config_from_state(request: Request) -> dict:
    """
    Obtiene la configuración del cliente desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Configuración del cliente (puede ser None)
    """
    return getattr(request.state, "client_config", None)


def get_client_mapping_from_state(request: Request) -> dict:
    """
    Obtiene el mapping del cliente desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Mapping del cliente (puede ser None)
    """
    return getattr(request.state, "client_mapping", None)


def get_mongo_from_state(request: Request) -> MongoClient:
    """
    Obtiene la conexión MongoDB desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Cliente MongoDB
    """
    return getattr(request.state, "conn_mongo", None)
