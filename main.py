"""
main.py - Punto de entrada de la API de Emisión Global.

Cambios del refactor:
- Registra middleware ClientContextMiddleware
- Registra job diario de métricas (rollup/cleanup)
- Endpoints multi-cliente: /emision, /cancelacion
"""

import os
from dotenv import load_dotenv
from contextlib import asynccontextmanager
from fastapi import FastAPI
from pymongo import MongoClient

from routes.route_emision import emision
from routes.route_cancelacion import cancelacion
from middlewares.client_context import ClientContextMiddleware
from utils.metrics import DailyMetricsJob, create_metrics_indexes
from utils.config_cache import init_config_cache
from utils.rate_limiter import init_rate_limiter
from utils.util_dependencies import get_resilient_mongo_client


load_dotenv()

ROOT_PATH = os.getenv("ROOT_PATH", "")


def _build_openapi_servers() -> list[dict]:
    """Construye servidores OpenAPI usando solo ROOT_PATH."""
    if not ROOT_PATH:
        return []

    return [{"url": ROOT_PATH}]


OPENAPI_SERVERS = _build_openapi_servers()

# Variable global para el job de métricas
_metrics_job = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Maneja el ciclo de vida de la aplicación.
    
    - Al iniciar: configura métricas, cache, rate limiter
    - Al cerrar: detiene jobs en background
    """
    global _metrics_job
    
    # Obtener URI de MongoDB
    mongo_uri = os.getenv("MONGODB_URI", "")
    
    # Crear conexión temporal para inicialización
    conn_mongo = get_resilient_mongo_client(mongo_uri)
    
    try:
        # Inicializar cache de configuración
        init_config_cache(conn_mongo)
        
        # Inicializar rate limiter
        init_rate_limiter(conn_mongo)
        
        # Crear índices de métricas
        create_metrics_indexes(conn_mongo)
        
        # Iniciar job diario de métricas
        _metrics_job = DailyMetricsJob(conn_mongo, run_hour=2)  # 2 AM UTC
        _metrics_job.start()
        
        print("✓ API Emisión Global inicializada correctamente")
        print(f"  - MongoDB URI: {mongo_uri[:30]}...")
        print("  - Cache de configuración: OK")
        print("  - Rate limiter: OK")
        print("  - Métricas: OK")
        print("  - Job diario de rollup: Iniciado (2 AM UTC)")
        
    except Exception as e:
        print(f"⚠ Error durante inicialización: {e}")
        # Continuar de todos modos, algunos componentes pueden funcionar
    
    yield  # La aplicación se ejecuta aquí
    
    # Cleanup al cerrar
    if _metrics_job:
        _metrics_job.stop()
        print("✓ Job de métricas detenido")
    
    conn_mongo.close()
    print("✓ Conexión MongoDB cerrada")


# Crear aplicación FastAPI
app = FastAPI(
    title="API Emisión Global",
    description="API multi-cliente para emisión y cancelación de CFDI 4.0",
    version="2.0.0",
    lifespan=lifespan,
    root_path=ROOT_PATH,
    servers=OPENAPI_SERVERS if OPENAPI_SERVERS else None,
)

# Registrar middleware de contexto de cliente
app.add_middleware(ClientContextMiddleware)


@app.get("/")
def read_root():
    """Endpoint raíz para verificar que la API está funcionando."""
    return {
        "app": "API Emisión Global",
        "version": "2.0.0",
        "status": "running",
        "root_path": ROOT_PATH,
        "cliente_from_root_path": ROOT_PATH.strip("/").split("/")[-1] if ROOT_PATH.strip("/") else "",
        "endpoints": {
            "emision": "/emision",
            "emision_batch": "/emision/batch",
            "emision_retry": "/emision/batch/retry",
            "cancelacion": "/cancelacion"
        }
    }


@app.get("/health")
def health_check():
    """Endpoint de salud para monitoreo."""
    mongo_uri = os.getenv("MONGODB_URI", "")
    
    # Verificar conexión MongoDB
    try:
        client = get_resilient_mongo_client(mongo_uri, timeout_ms=2000)
        client.admin.command('ping')
        mongo_status = "connected"
        client.close()
    except Exception as e:
        mongo_status = f"error: {str(e)}"
    
    return {
        "status": "healthy" if mongo_status == "connected" else "degraded",
        "mongodb": mongo_status,
        "metrics_job": "running" if _metrics_job else "not_started"
    }


@app.get("/admin/cache/stats")
def cache_stats():
    """Obtiene estadísticas del cache de configuración."""
    from utils.config_cache import get_config_cache
    
    cache = get_config_cache()
    return cache.get_stats()


@app.post("/admin/cache/invalidate/{cliente}")
def cache_invalidate(cliente: str):
    """Invalida el cache de un cliente específico."""
    from utils.config_cache import get_config_cache
    
    cache = get_config_cache()
    invalidated = cache.invalidate(cliente)
    
    return {
        "cliente": cliente,
        "invalidated": invalidated
    }


@app.post("/admin/metrics/rollup")
def metrics_rollup_now():
    """Ejecuta el rollup de métricas manualmente."""
    if _metrics_job:
        result = _metrics_job.run_now()
        return {
            "status": "completed",
            "result": result
        }
    return {
        "status": "error",
        "message": "Metrics job not running"
    }


@app.get("/admin/rate-limiter/stats")
def rate_limiter_stats():
    """Obtiene estadísticas del rate limiter."""
    from utils.rate_limiter import get_rate_limiter
    
    rate_limiter = get_rate_limiter()
    return rate_limiter.get_stats()


# Registrar routers
app.include_router(emision)
app.include_router(cancelacion)
