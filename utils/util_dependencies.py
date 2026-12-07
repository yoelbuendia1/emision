"""
util_dependencies.py - Dependencias refactorizadas para multi-cliente.

Cambios principales:
- Eliminada lectura de config.ini
- MongoDB se conecta via env var MONGODB_URI
- MySQL se configura por cliente desde MongoDB
- Integración con el sistema de cache y middleware
"""

import os
import re
import time
import logging
from os import path, makedirs
from typing import Annotated, Optional, Generator
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv
from pymongo import MongoClient, ReadPreference
from pymongo.errors import ServerSelectionTimeoutError, ConnectionFailure, NotPrimaryError
from pymysql import connect, cursors
from fastapi import Request, Depends

from utils.client_config import get_client_mysql_config


load_dotenv()
# ============================================================================
# MongoDB - Conexión via env var MONGODB_URI
# ============================================================================

def get_hosts_from_uri(uri: str) -> list[str]:
    """Extrae la lista de hosts individuales de la URI de MongoDB."""
    if not uri.startswith("mongodb://") and not uri.startswith("mongodb+srv://"):
        return []
    
    parts = uri.split("://", 1)[1]
    if "@" in parts:
        parts = parts.split("@", 1)[1]
        
    if "/" in parts:
        hosts_part = parts.split("/", 1)[0]
    elif "?" in parts:
        hosts_part = parts.split("?", 1)[0]
    else:
        hosts_part = parts
        
    hosts = hosts_part.split(",")
    # Priorizar mcluster3 para evitar esperas por timeouts de mcluster1 que está caído
    hosts.sort(key=lambda h: 0 if "mcluster3" in h else (1 if "mcluster2" in h else 2))
    return hosts


def build_single_host_uri(original_uri: str, single_host: str) -> str:
    """Construye una URI para un único host removiendo replicaSet."""
    parts = original_uri.split("://", 1)
    scheme = parts[0]
    rest = parts[1]
    
    if "@" in rest:
        creds, hosts_and_options = rest.split("@", 1)
        creds_prefix = f"{creds}@"
    else:
        creds_prefix = ""
        hosts_and_options = rest
        
    options_delim = "/"
    if "/" in hosts_and_options:
        path_and_options = hosts_and_options.split("/", 1)[1]
    elif "?" in hosts_and_options:
        path_and_options = hosts_and_options.split("?", 1)[1]
        options_delim = "?"
    else:
        path_and_options = ""
        options_delim = ""
        
    direct_uri = f"{scheme}://{creds_prefix}{single_host}"
    if path_and_options:
        direct_uri += f"{options_delim}{path_and_options}"
        
    if "replicaSet=" in direct_uri:
        direct_uri = re.sub(r'([?&])replicaSet=[^&]*(&?)', r'\1', direct_uri)
        direct_uri = direct_uri.replace("&&", "&").replace("?&", "?").rstrip("?").rstrip("&")
        
    return direct_uri


def get_resilient_mongo_client(uri: str, timeout_ms: int = 5000) -> MongoClient:
    """
    Obtiene un MongoClient con failover automático.

    1. Primero intenta conexión nativa de Replica Set (sin directConnection=True),
       que permite a PyMongo detectar automáticamente cambios de nodo Primario
       sin requerir reinicios de la aplicación.
    2. Si el descubrimiento de Replica Set falla (p. ej. hostnames internos no
       resolubles desde Docker), hace fallback a conexión directa buscando el
       nodo Primario (Writable) y, en último recurso, un Secundario.
    """
    logger = logging.getLogger("api_emision_global")
    last_error = None

    # 1. Modo óptimo: conexión nativa de Replica Set (failover automático sin reinicios)
    if "replicaSet=" in uri or uri.startswith("mongodb+srv://"):
        rs_client = None
        try:
            rs_client = MongoClient(
                uri,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=max(timeout_ms * 2, 10000),
                retryWrites=True,
                retryReads=True,
                readPreference="primaryPreferred",
            )
            status = rs_client.admin.command("hello", read_preference=ReadPreference.PRIMARY)
            is_primary = status.get("isWritablePrimary", status.get("ismaster", False))
            if is_primary:
                logger.info(
                    "Conectado exitosamente al Replica Set de MongoDB (PRIMARIO actual: %s)",
                    status.get("me", "desconocido"),
                )
                return rs_client
            rs_client.close()
        except Exception as e:
            last_error = e
            logger.warning(
                "No se pudo conectar en modo Replica Set nativo (%s). Intentando fallback directo por host.",
                e,
            )
            if rs_client is not None:
                try:
                    rs_client.close()
                except Exception:
                    pass

    hosts = get_hosts_from_uri(uri)
    if not hosts:
        return MongoClient(uri, directConnection=True, serverSelectionTimeoutMS=timeout_ms)

    # 2. Fallback directo: buscamos si alguno de los hosts es el Primario (Writable)
    for host in hosts:
        single_uri = build_single_host_uri(uri, host)
        try:
            client = MongoClient(
                single_uri,
                directConnection=True,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
                socketTimeoutMS=max(timeout_ms * 2, 10000),
            )
            # El comando 'hello' (o 'isMaster') devuelve el estado del nodo en el Replica Set
            status = client.admin.command('hello')
            is_primary = status.get("isWritablePrimary", status.get("ismaster", False))

            if is_primary:
                logger.info("Conectado exitosamente al nodo PRIMARIO de MongoDB (modo directo): %s", host)
                return client

            client.close()  # Si no es primario, cerramos y seguimos buscando
        except Exception as e:
            last_error = e
            logger.warning("Fallo al evaluar nodo %s como primario: %s", host, e)

    # 3. Último recurso: conectar a cualquier nodo secundario disponible (modo lectura)
    logger.warning("No se encontró ningún nodo Primario accesible. Intentando conectar a cualquier nodo secundario disponible.")
    for host in hosts:
        single_uri = build_single_host_uri(uri, host)
        try:
            client = MongoClient(
                single_uri,
                directConnection=True,
                serverSelectionTimeoutMS=timeout_ms,
                connectTimeoutMS=timeout_ms,
            )
            client.admin.command('ping')
            logger.info("Conectado a nodo SECUNDARIO de MongoDB (Solo Lectura): %s", host)
            return client
        except Exception as e:
            last_error = e

    raise ConnectionFailure(f"No se pudo conectar a ningún nodo de MongoDB (ni Primario ni Secundarios). Último error: {last_error}")


_LAST_DIRECT_RECONNECT_ATTEMPT = 0.0
_DIRECT_RECONNECT_COOLDOWN_SECONDS = 5.0


def ensure_primary_mongo_client(
    client: Optional[MongoClient],
    uri: str,
    timeout_ms: int = 5000,
) -> MongoClient:
    """
    Garantiza que el cliente MongoDB pueda resolver al nodo Primario.

    - Si el cliente está en modo Replica Set nativo (directConnection=False),
      retorna inmediatamente porque PyMongo gestiona el failover automáticamente.
    - Si está en modo fallback directo (directConnection=True) y dejó de ser
      Primario tras una elección, reconecta automáticamente sin reiniciar.
    """
    global _LAST_DIRECT_RECONNECT_ATTEMPT

    if client is None:
        return get_resilient_mongo_client(uri, timeout_ms=timeout_ms)

    # En modo Replica Set nativo, PyMongo maneja el failover automáticamente
    if not getattr(client.options, "direct_connection", False):
        return client

    try:
        if client.is_primary:
            return client
    except Exception:
        pass

    now = time.monotonic()
    if now - _LAST_DIRECT_RECONNECT_ATTEMPT < _DIRECT_RECONNECT_COOLDOWN_SECONDS:
        return client

    _LAST_DIRECT_RECONNECT_ATTEMPT = now
    logger = logging.getLogger("api_emision_global")
    logger.warning("El cliente MongoDB en modo directo ya no apunta al nodo PRIMARIO. Reconectando automáticamente...")

    new_client = get_resilient_mongo_client(uri, timeout_ms=timeout_ms)
    try:
        client.close()
    except Exception:
        pass
    return new_client


def get_mongo_uri() -> str:
    """
    Obtiene la URI de MongoDB desde variable de entorno.
    
    Returns:
        URI de conexión a MongoDB
    """
    return os.getenv("MONGODB_URI", "")


def get_mongo_client() -> Generator[MongoClient, None, None]:
    """
    Dependency que provee un cliente MongoDB.
    
    La conexión se obtiene de la variable de entorno MONGODB_URI.
    """
    client = get_resilient_mongo_client(get_mongo_uri())
    try:
        yield client
    finally:
        client.close()


mongo_client_dependency = Annotated[MongoClient, Depends(get_mongo_client)]


# ============================================================================
# MySQL - Conexión por cliente desde MongoDB
# ============================================================================

def get_mysql_client_for_request(request: Request) -> Generator[connect, None, None]:
    """
    Dependency que provee un cliente MySQL configurado según el cliente del request.
    
    La configuración MySQL se obtiene desde request.state.client_config
    que fue inyectado por el middleware ClientContextMiddleware.
    """
    client_config = getattr(request.state, "client_config", None)
    mysql_config = get_client_mysql_config(client_config)
    
    if mysql_config is None:
        raise ValueError("Configuración MySQL no encontrada para este cliente")
    
    client = connect(
        host=mysql_config.get("host"),
        port=mysql_config.get("port", 3306),
        user=mysql_config.get("user"),
        passwd=mysql_config.get("password"),
        charset=mysql_config.get("charset", "utf8mb4"),
        cursorclass=cursors.DictCursor
    )
    try:
        yield client
    finally:
        client.close()


mysql_client_dependency = Annotated[connect, Depends(get_mysql_client_for_request)]


def get_mysql_client_direct(mysql_config: dict) -> connect:
    """
    Crea un cliente MySQL directamente con la configuración proporcionada.
    
    Útil para código que no está en contexto de request.
    
    Args:
        mysql_config: Diccionario con configuración MySQL
        
    Returns:
        Conexión MySQL
    """
    return connect(
        host=mysql_config.get("host"),
        port=mysql_config.get("port", 3306),
        user=mysql_config.get("user"),
        passwd=mysql_config.get("password"),
        charset=mysql_config.get("charset", "utf8mb4"),
        cursorclass=cursors.DictCursor
    )


# ============================================================================
# Logging
# ============================================================================

def setup_logging() -> logging.Logger:
    """
    Configura el logger de la aplicación.
    
    Returns:
        Logger configurado
    """
    LOG_DIR = "logs"
    LOG_FILE = path.join(LOG_DIR, "api_emision.log")
    makedirs(LOG_DIR, exist_ok=True)

    logger = logging.getLogger("api_emision_global")

    # Mantener configuración idempotente incluso si otros frameworks (uvicorn)
    # ya añadieron handlers al mismo logger.
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # Formato completo para archivo (con timestamp y metadata)
    file_formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - [%(cliente)s] %(message)s",
        defaults={"cliente": "system"}
    )

    # Formato simple para consola (solo mensaje)
    console_formatter = logging.Formatter(
        "%(message)s"
    )

    # Detectar handlers existentes para evitar duplicados
    normalized_target = str(Path(LOG_FILE).resolve())
    has_file_handler = False
    has_stream_handler = False
    for handler in logger.handlers:
        if isinstance(handler, TimedRotatingFileHandler):
            existing_path = getattr(handler, "baseFilename", "")
            try:
                existing_resolved = str(Path(existing_path).resolve())
            except Exception:
                existing_resolved = existing_path
            if existing_resolved == normalized_target:
                has_file_handler = True
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            has_stream_handler = True

    if not has_file_handler:
        file_handler = TimedRotatingFileHandler(
            filename=LOG_FILE,
            when="midnight",
            interval=1,
            backupCount=7,
            encoding="utf8",
        )
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)

    if not has_stream_handler:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(console_formatter)
        logger.addHandler(stream_handler)

    return logger


# Instancia global del logger
api_logger = setup_logging()


def get_configured_logger() -> logging.Logger:
    """
    Dependency que retorna el logger configurado.
    """
    return api_logger


logger_dependency = Annotated[logging.Logger, Depends(get_configured_logger)]


class ClientLoggerAdapter(logging.LoggerAdapter):
    """
    Adaptador de logger que incluye el nombre del cliente en cada mensaje.
    """
    
    def process(self, msg, kwargs):
        extra = kwargs.get("extra", {})
        extra["cliente"] = self.extra.get("cliente", "unknown")
        kwargs["extra"] = extra
        return msg, kwargs


def get_client_logger(request: Request) -> logging.Logger:
    """
    Obtiene un logger adaptado para incluir el cliente en los mensajes.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Logger con adaptador de cliente
    """
    cliente = getattr(request.state, "cliente", "unknown")
    return ClientLoggerAdapter(api_logger, {"cliente": cliente})


client_logger_dependency = Annotated[logging.Logger, Depends(get_client_logger)]


# ============================================================================
# Helpers para obtener datos del request state
# ============================================================================

def get_cliente_from_request(request: Request) -> str:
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
    if cliente is not None:
        return cliente

    # Fallback single-tenant: permitir un cliente por defecto por env var.
    default_cliente = (os.getenv("DEFAULT_CLIENTE", "") or "").strip()
    if default_cliente:
        return default_cliente

    raise ValueError("No se encontró cliente en el request state")


def get_client_config_from_request(request: Request) -> Optional[dict]:
    """
    Obtiene la configuración del cliente desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Configuración del cliente o None
    """
    return getattr(request.state, "client_config", None)


def get_client_mapping_from_request(request: Request) -> Optional[dict]:
    """
    Obtiene el mapping del cliente desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Mapping del cliente o None
    """
    return getattr(request.state, "client_mapping", None)


def get_mongo_from_request(request: Request) -> Optional[MongoClient]:
    """
    Obtiene la conexión MongoDB desde request.state.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Cliente MongoDB o None
    """
    return getattr(request.state, "conn_mongo", None)


# ============================================================================
# Funciones de compatibilidad (DEPRECATED)
# ============================================================================

def get_config_var(seccion: str, clave: str) -> str:
    """
    DEPRECATED: Esta función existe solo para compatibilidad temporal.
    
    Debe ser eliminada una vez que toda la configuración se lea de MongoDB.
    
    Raises:
        RuntimeError: Siempre, indicando que debe usar MongoDB
    """
    raise RuntimeError(
        f"get_config_var() está deprecada. "
        f"La configuración '{seccion}.{clave}' debe leerse desde MongoDB. "
        f"Use request.state.client_config en su lugar."
    )
