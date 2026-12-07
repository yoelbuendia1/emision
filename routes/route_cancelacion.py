"""
route_cancelacion.py - Endpoints de cancelación refactorizados para multi-cliente.

Endpoints:
- POST /cancelacion - Cancela un CFDI para el cliente especificado

La configuración (endpoints, etc.) se obtiene desde MongoDB según el cliente.
"""

import time
from io import StringIO
from traceback import print_exc

from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse

from utils.util_dependencies import (
    logger_dependency,
    get_cliente_from_request,
    get_client_config_from_request,
    get_mongo_from_request,
    api_logger,
)
from utils.client_config import get_client_endpoint
from utils.metrics import record_simple_event
from models.model_cancelacion import InputV1Cancelacion
from utils.util_cancelacion import procesa_cancelacion_v1, enviar_solicitud_cancelacion, guarda_response_mongo
from utils.jwt_validator import validate_service_token


cancelacion = APIRouter()


@cancelacion.post("/cancelacion")
def cancelacion_cliente(
    request: Request,
    input_cancelacion: InputV1Cancelacion,
    logger: logger_dependency,
    token_payload: dict = Depends(validate_service_token)
):
    """
    Cancela un CFDI para el cliente especificado.
    
    La configuración (endpoint de cancelación, ambiente, etc.) se obtiene
    desde MongoDB según el cliente.
    """
    start_time = time.perf_counter()
    cliente = get_cliente_from_request(request)
    
    # Obtener datos del request state (inyectados por middleware)
    client_config = get_client_config_from_request(request)
    conn_mongo = get_mongo_from_request(request)
    
    # Variables para métricas
    outcome = "ok"
    http_status = 200
    
    # Verificar configuración
    if client_config is None:
        outcome = "error"
        http_status = 404
        return JSONResponse(
            status_code=404,
            content={
                "message": f"Configuración no encontrada para cliente '{cliente}'"
            }
        )
    
    if conn_mongo is None:
        outcome = "error"
        http_status = 500
        return JSONResponse(
            status_code=500,
            content={
                "message": "Error interno: conexión MongoDB no disponible"
            }
        )
    
    # Obtener endpoints de cancelación
    endpoint = get_client_endpoint(client_config, "cancelacion")
    endpoint_archivos = get_client_endpoint(client_config, "cancelacion_archivos")
    
    # El modo de cancelación es explícito e independiente del ambiente.
    config_cancelacion = client_config.get("cancelacion", {})
    if not isinstance(config_cancelacion, dict) or config_cancelacion.get("modo") not in ("dummy", "real"):
        return JSONResponse(
            status_code=500,
            content={"message": "Configure cancelacion.modo como 'dummy' o 'real' para este cliente"}
        )
    modo = config_cancelacion["modo"]
    base_url_dummy = config_cancelacion.get("base_url_acuses_dummy", "https://apps.com")
    if modo == "dummy" and (not isinstance(base_url_dummy, str) or not base_url_dummy.startswith(("https://", "http://"))):
        return JSONResponse(
            status_code=500,
            content={"message": "cancelacion.base_url_acuses_dummy debe ser una URL HTTP o HTTPS"}
        )
    
    if modo == "real" and not endpoint:
        outcome = "error"
        http_status = 500
        return JSONResponse(
            status_code=500,
            content={
                "message": "Endpoint de cancelación no configurado para este cliente"
            }
        )
    
    try:
        logger.info(f"[{cliente}] INICIANDO CANCELACION CON PAYLOAD: ")
        logger.info(f"[{cliente}] {input_cancelacion}")
        logger.info(f"[{cliente}] SOLICITUD PARA ENVIO DOVELA: ")
        solicitud_cancelacion = procesa_cancelacion_v1(input_cancelacion)
        logger.info(f"[{cliente}] {solicitud_cancelacion}")
    except Exception:
        outcome = "validation_error"
        http_status = 400
        with StringIO() as buf:
            print_exc(file=buf)
            logger.error(f"[{cliente}] {buf.getvalue()}")
        return JSONResponse(
            status_code=400,
            content={
                "message": "DOCUMENTO MAL FORMADO"
            }
        )

    try:
        logger.info(f"[{cliente}] MODO CANCELACION: {modo}")
        response, uuid_solicitud = enviar_solicitud_cancelacion(
            endpoint, 
            solicitud_cancelacion, 
            endpoint_archivos,
            modo,
            cliente,
            base_url_dummy
        )
        logger.info(f"[{cliente}] RESPUESTA: ")
        logger.info(f"[{cliente}] {response}")
    except Exception:
        outcome = "error"
        http_status = 503
        with StringIO() as buf:
            print_exc(file=buf)
            logger.error(f"[{cliente}] {buf.getvalue()}")
        return JSONResponse(
            status_code=503,
            content={
                "message": "LA PETICION SE PROCESO DE MANERA CORRECTA, PERO NO PUDO OBTENER UNA RESPUESTA DE API_DOVELA"
            }
        )

    try:
        guarda_response_mongo(
            response, 
            uuid_solicitud, 
            cliente, 
            conn_mongo, 
            input_cancelacion.model_dump_json(),
            modo=modo
        )
        logger.info(f"[{cliente}] GUARDE RESPONSE EN MONGO")
    except Exception:
        with StringIO() as buf:
            print_exc(file=buf)
            logger.error(f"[{cliente}] {buf.getvalue()}")
    
    # Registrar métricas
    latency_ms = (time.perf_counter() - start_time) * 1000
    try:
        record_simple_event(
            conn_mongo=conn_mongo,
            cliente=cliente,
            route="/cancelacion/{cliente}",
            http_status=http_status,
            outcome=outcome,
            latency_ms=latency_ms,
            kind="cancelacion",
            extra={
                "modo_cancelacion": modo,
                "uuid_solicitud": str(uuid_solicitud) if uuid_solicitud else None
            }
        )
    except Exception:
        pass
    
    return response
