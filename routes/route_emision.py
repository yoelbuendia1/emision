"""
route_emision.py - Endpoints de emisión refactorizados para multi-cliente.

Endpoints:
- POST /emision - Emite un CFDI individual
- POST /emision/batch - Emite múltiples CFDIs en batch
- POST /emision/batch/retry - Reintenta items fallidos de un batch

Formatos de entrada soportados (Fase 1):
- application/xml: XML raw
- application/json: JSON con campo xml_b64 (base64)
- text/plain: Body en base64

multipart/form-data: Responde 415 (disponible en Fase 2)
"""

import time
import asyncio
import uuid
import xml.dom.minidom
from datetime import datetime
from typing import List, Optional
from io import StringIO
from traceback import print_exc

from fastapi import APIRouter, Request, Response, HTTPException, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from utils.util_dependencies import (
    logger_dependency,
    get_cliente_from_request,
    get_client_config_from_request,
    get_client_mapping_from_request,
    get_mongo_from_request,
    get_mysql_client_direct,
    api_logger,
)
from utils.client_config import get_client_endpoint, get_client_mysql_config, get_client_batch_settings, get_client_db_name
from utils.input_normalizer import (
    parse_input,
    InputNormalizerError,
    UnsupportedMediaTypeError,
    PayloadTooLargeError,
    InvalidXMLError,
)
from utils.metrics import MetricsRecorder, record_simple_event
from utils.rate_limiter import (
    get_rate_limiter,
    check_global_rate_limit,
    acquire_client_slot,
    RateLimitExceeded,
    ConcurrencyLimitExceeded,
)
from utils.util_emision import (
    procesa_xml_v1,
    enviar_peticion_xml,
    guarda_response_mongo,
    obtiene_customer_trx_id,
    recupera_emision_por_customer_trx_id,
)
from utils.jwt_validator import validate_service_token


emision = APIRouter()


# ============================================================================
# Modelos Pydantic para Batch
# ============================================================================

class BatchItem(BaseModel):
    """Item individual en un batch de emisión."""
    xml_b64: Optional[str] = Field(None, description="XML en base64 (usar este O xml_raw)")
    xml_raw: Optional[str] = Field(None, description="XML directo sin codificar (usar este O xml_b64)")
    id_externo: Optional[str] = Field(None, description="ID externo opcional para tracking")
    
    def model_post_init(self, __context):
        """Validar que al menos uno de xml_b64 o xml_raw esté presente."""
        if not self.xml_b64 and not self.xml_raw:
            raise ValueError("Debe proporcionar 'xml_b64' o 'xml_raw'")
        if self.xml_b64 and self.xml_raw:
            raise ValueError("Debe proporcionar solo 'xml_b64' O 'xml_raw', no ambos")
    
    def get_xml_body(self) -> str:
        """Obtiene el XML decodificado, independientemente del formato de entrada."""
        if self.xml_raw:
            return self.xml_raw
        elif self.xml_b64:
            import base64
            xml_bytes = base64.b64decode(self.xml_b64)
            return xml_bytes.decode("utf-8")
        else:
            raise ValueError("No hay XML disponible")


class BatchRequest(BaseModel):
    """Request para emisión batch."""
    items: List[BatchItem] = Field(..., max_length=500, description="Lista de items a procesar")


class BatchRetryRequest(BaseModel):
    """Request para reintentar items de un batch."""
    batch_id: str = Field(..., description="ID del batch original")
    retry_indices: List[int] = Field(..., description="Índices de items a reintentar")


class BatchItemResult(BaseModel):
    """Resultado de un item en batch."""
    index: int
    id_externo: Optional[str] = None
    status: str  # ok, error, timeout
    http_status: int
    message: Optional[str] = None
    response_xml: Optional[str] = None
    latency_ms: float


class BatchResponse(BaseModel):
    """Respuesta de emisión batch."""
    batch_id: str
    total_items: int
    processed: int
    success: int
    errors: int
    timeouts: int
    results: List[BatchItemResult]


# ============================================================================
# Endpoint: POST /emision
# ============================================================================

@emision.post(
    '/emision',
    summary="Emitir un CFDI individual",
    description="""
Emite un CFDI para el cliente especificado.

**Formatos de entrada soportados:**
1. `application/xml` - XML directo (recomendado)
2. `application/json` - JSON con campo `xml_b64` (XML en base64)
3. `text/plain` - Body completo en base64
    """,
    responses={
        200: {
            "description": "CFDI timbrado correctamente",
            "content": {
                "application/json": {
                    "example": {
                        "success": True,
                        "cliente": "cliente_ejemplo",
                        "id_ticket": "12345678-1234-1234-1234-123456789abc",
                        "timestamp": "2026-01-16T20:59:38.123456",
                        "response_xml": "<?xml version=\"1.0\"?><cfdi:Comprobante>...</cfdi:Comprobante>",
                        "pac_codigo": "10",
                        "pac_mensaje": "Correcto",
                        "message": "CFDI procesado exitosamente"
                    }
                }
            }
        },
        400: {"description": "XML mal formado o error de validación"},
        415: {"description": "Content-Type no soportado"},
        503: {"description": "Error al comunicarse con el servicio de timbrado"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/xml": {
                    "schema": {"type": "string"},
                    "example": """<?xml version="1.0"?>
<tns:factura xmlns:tns="http://tempuri.org/" xmlns:fx="http://www.fact.com.mx/schema/fx">
    <fx:Comprobante TipoComprobante="I" FormaPago="03" MetodoPago="PUE" Serie="A" Folio="123">
        <fx:Emisor Rfc="XAXX010101000" Nombre="Empresa Test"/>
        <fx:Receptor Rfc="XAXX010101000" Nombre="Cliente Test" UsoCfdi="G03"/>
        <fx:Conceptos>
            <fx:Concepto ClaveProdServ="01010101" Cantidad="1" ClaveUnidad="H87" 
                         Descripcion="Producto" ValorUnitario="100.00" Importe="100.00"/>
        </fx:Conceptos>
    </fx:Comprobante>
</tns:factura>"""
                },
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "xml_b64": {"type": "string", "description": "XML en base64"}
                        },
                        "required": ["xml_b64"]
                    },
                    "example": {"xml_b64": "PD94bWwgdmVyc2lvbj0iMS4wIj8+PHRuczpmYWN0dXJhPi4uLjwvdG5zOmZhY3R1cmE+"}
                },
                "text/plain": {
                    "schema": {"type": "string"},
                    "example": "PD94bWwgdmVyc2lvbj0iMS4wIj8+PHRuczpmYWN0dXJhPi4uLjwvdG5zOmZhY3R1cmE+"
                }
            }
        }
    }
)
async def emision_cliente(request: Request, token_payload: dict = Depends(validate_service_token)):
    """
    Emite un CFDI para el cliente especificado.
    
    Soporta múltiples formatos de entrada:
    - application/xml: XML raw
    - application/json: JSON con campo xml_b64 (base64)
    - text/plain: Body completo en base64
    """
    start_time = time.perf_counter()
    
    # Obtener datos del request state (inyectados por middleware)
    cliente = get_cliente_from_request(request)
    client_config = get_client_config_from_request(request)
    client_mapping = get_client_mapping_from_request(request)
    conn_mongo = get_mongo_from_request(request)
    
    # Verificar que tengamos lo necesario
    if conn_mongo is None:
        return Response(
            content="<error><mensaje>Error interno: conexión MongoDB no disponible</mensaje></error>",
            status_code=500,
            media_type="application/xml"
        )
    
    # Variables para métricas
    outcome = "ok"
    http_status = 200
    input_format = "unknown"
    mensaje_log = ""
    
    try:
        # Parsear entrada (multi-formato)
        try:
            xml_body, meta = await parse_input(request)
            input_format = meta.get("input_format", "unknown")
        except UnsupportedMediaTypeError as e:
            outcome = "validation_error"
            http_status = e.status_code
            return Response(
                content=f"<error><mensaje>{e.message}</mensaje></error>",
                status_code=e.status_code,
                media_type="application/xml"
            )
        except PayloadTooLargeError as e:
            outcome = "validation_error"
            http_status = e.status_code
            return Response(
                content=f"<error><mensaje>{e.message}</mensaje></error>",
                status_code=e.status_code,
                media_type="application/xml"
            )
        except InvalidXMLError as e:
            outcome = "validation_error"
            http_status = e.status_code
            return Response(
                content=f"<error><mensaje>{e.message}</mensaje></error>",
                status_code=e.status_code,
                media_type="application/xml"
            )
        except InputNormalizerError as e:
            outcome = "validation_error"
            http_status = e.status_code
            return Response(
                content=f"<error><mensaje>{e.message}</mensaje></error>",
                status_code=e.status_code,
                media_type="application/xml"
            )

        # Idempotencia para facturas globales: no reenviar al PAC cuando el
        # folio de adenda ya tiene una respuesta persistida.
        customer_trx_id = obtiene_customer_trx_id(xml_body)
        emision_anterior = recupera_emision_por_customer_trx_id(
            customer_trx_id, cliente, conn_mongo
        )
        if emision_anterior and emision_anterior.get("response"):
            api_logger.info(
                f"[{cliente}] Emisión recuperada por customer_trx_id={customer_trx_id}"
            )
            raw_response = emision_anterior.get("response")
            decoded_xml = raw_response
            pac_codigo = None
            pac_mensaje = None
            pdf_value = None
            uuid_value = None

            try:
                import xmltodict
                import base64
                import json

                def _get_ci_value(data, *keys):
                    if not isinstance(data, dict):
                        return None
                    for key in keys:
                        if key in data and data.get(key) not in [None, ""]:
                            return data.get(key)
                        for dk, dv in data.items():
                            if isinstance(dk, str) and dk.lower() == str(key).lower() and dv not in [None, ""]:
                                return dv
                    return None

                repuesta_api = {}
                if isinstance(raw_response, dict):
                    repuesta_api = raw_response.get("RepuestaAPIRest", raw_response)
                elif isinstance(raw_response, str):
                    response_text = raw_response.strip()
                    if response_text.startswith("{"):
                        try:
                            response_obj = json.loads(response_text)
                            repuesta_api = response_obj.get("RepuestaAPIRest", response_obj)
                        except Exception:
                            repuesta_api = {}
                    else:
                        response_dict = xmltodict.parse(raw_response)
                        repuesta_api = response_dict.get("RepuestaAPIRest", {})

                pac_codigo = _get_ci_value(repuesta_api, "codigo")
                pac_mensaje = _get_ci_value(repuesta_api, "mensaje")
                uuid_value = _get_ci_value(repuesta_api, "uuid")
                pdf_value = _get_ci_value(repuesta_api, "pdf", "pdf_b64")

                if not pdf_value and isinstance(repuesta_api, dict):
                    nested_response = repuesta_api.get("response")
                    pdf_value = _get_ci_value(nested_response, "pdf", "pdf_b64")
                    if not uuid_value:
                        uuid_value = _get_ci_value(nested_response, "uuid")

                xml_content = _get_ci_value(repuesta_api, "xml") or ""
                if xml_content:
                    try:
                        decoded_bytes = base64.b64decode(xml_content)
                        decoded_xml = decoded_bytes.decode('utf-8')
                        api_logger.info(f"[{cliente}] XML recuperado y decodificado desde base64")
                    except Exception:
                        decoded_xml = xml_content
                        api_logger.info(f"[{cliente}] XML recuperado como texto plano")
                else:
                    api_logger.warning(f"[{cliente}] No se encontró campo 'xml' en la emisión recuperada")
            except Exception as e:
                api_logger.warning(f"[{cliente}] No se pudo extraer/decodificar XML de emisión recuperada: {str(e)}")

            mensaje_uuid = uuid_value or pac_mensaje or "CFDI procesado exitosamente"
            mensaje_log = mensaje_uuid

            return JSONResponse(
                content={
                    "success": True,
                    "cliente": cliente,
                    "id_ticket": emision_anterior.get("_id"),
                    "timestamp": datetime.utcnow().isoformat(),
                    "response_xml": decoded_xml,
                    "pdf": pdf_value,
                    "pac_codigo": pac_codigo,
                    "pac_mensaje": pac_mensaje,
                    "message": mensaje_uuid
                },
                status_code=200
            )
        
        # Obtener configuración MySQL y endpoint
        mysql_config = get_client_mysql_config(client_config)
        endpoint = get_client_endpoint(client_config, "emision_timbrado")
        
        if endpoint is None:
            outcome = "error"
            http_status = 500
            return Response(
                content="<error><mensaje>Endpoint de timbrado no configurado para este cliente</mensaje></error>",
                status_code=500,
                media_type="application/xml"
            )
        
        # Procesar XML
        try:
            conn_mysql = get_mysql_client_direct(mysql_config) if mysql_config else None
            
            # Obtener nombre de la BD de entidades desde la configuración
            db_name = get_client_db_name(client_config)
            
            # Llamar a procesa_xml_v1 con todos los parámetros del cliente
            xml_timbrar, id_ticket = procesa_xml_v1(
                xml_body, 
                conn_mysql, 
                conn_mongo, 
                cliente=cliente,
                mapping=client_mapping,
                db_name=db_name
            )
            
            # Log consolidado: XML entrada y transformado completos
            try:
                import xml.dom.minidom
                import xml.etree.ElementTree as ET
                
                # Parsear XML transformado para extraer info clave
                root_transformado = ET.fromstring(xml_timbrar)
                
                # Extraer atributos clave del XML transformado
                # Extraer datos para el log (intentar varios posibles nombres de atributo)
                tipo_comp = root_transformado.get('TipoDeComprobante') or root_transformado.get('tipoComprobante', 'N/A')
                serie = root_transformado.get('Serie') or root_transformado.get('serie', 'N/A')
                folio = root_transformado.get('Folio') or root_transformado.get('folio', 'N/A')
                
                api_logger.info(
                    f"[{cliente}] 📄 XML Procesado | Tipo: {tipo_comp} | Serie: {serie} | Folio: {folio} | "
                    f"Entrada: {len(xml_body)} bytes ({input_format}) → Dovela: {len(xml_timbrar)} bytes"
                )
                
                # Mostrar XML de entrada completo
                api_logger.info(f"\n{'='*80}")
                api_logger.info(f"[{cliente}] XML DE ENTRADA ({input_format}):")
                api_logger.info(f"{'='*80}")
                try:
                    pretty_entrada = xml.dom.minidom.parseString(xml_body).toprettyxml(indent="  ")
                    # Eliminar líneas vacías
                    lines_entrada = [line for line in pretty_entrada.splitlines() if line.strip()]
                    for line in lines_entrada:
                        api_logger.info(line)
                except Exception:
                    # Si falla el pretty print, mostrar raw
                    api_logger.info(xml_body)
                
                # Mostrar XML transformado completo
                api_logger.info(f"\n{'='*80}")
                api_logger.info(f"[{cliente}] XML TRANSFORMADO PARA DOVELA:")
                api_logger.info(f"{'='*80}")
                pretty_dovela = xml.dom.minidom.parseString(xml_timbrar).toprettyxml(indent="  ")
                lines_dovela = [line for line in pretty_dovela.splitlines() if line.strip()]
                for line in lines_dovela:
                    api_logger.info(line)
                api_logger.info(f"{'='*80}\n")
                    
            except Exception as e:
                api_logger.warning(f"[{cliente}] No se pudo formatear XML: {str(e)}")
            
            if conn_mysql:
                conn_mysql.close()
                
        except Exception as e:
            outcome = "error"
            http_status = 400
            with StringIO() as buf:
                print_exc(file=buf)
                api_logger.error(f"[{cliente}] {buf.getvalue()}")
            
            return Response(
                content="<error><mensaje>DOCUMENTO MAL FORMADO</mensaje></error>",
                status_code=400,
                media_type="application/xml"
            )
        
        # Enviar a timbrar
        try:
            response, mensaje_log = enviar_peticion_xml(
                endpoint, xml_timbrar, id_ticket, cliente, conn_mongo
            )
            api_logger.info(f"[{cliente}] TERMINE DE TIMBRAR: {mensaje_log}")
        except Exception as e:
            outcome = "error"
            http_status = 503
            with StringIO() as buf:
                print_exc(file=buf)
                api_logger.error(f"[{cliente}] {buf.getvalue()}")
            
            return Response(
                content="<error><mensaje>LA PETICION SE PROCESO DE MANERA CORRECTA, PERO NO PUDO OBTENER UNA RESPUESTA DE API_DOVELA</mensaje></error>",
                status_code=503,
                media_type="application/xml"
            )
        
        # Guardar respuesta en MongoDB
        try:
            guarda_response_mongo(
                response, id_ticket, cliente, conn_mongo, xml_body, customer_trx_id
            )
            api_logger.info(f"[{cliente}] GUARDE RESPONSE EN MONGO")
        except Exception:
            with StringIO() as buf:
                print_exc(file=buf)
                api_logger.error(f"[{cliente}] {buf.getvalue()}")
        
        # Extraer y decodificar el XML del CFDI timbrado
        decoded_xml = response  # Por defecto, usar la respuesta completa
        pac_codigo = None
        pac_mensaje = None
        pdf_value = None
        
        try:
            import xmltodict
            import base64
            import json

            def _get_ci_value(data, *keys):
                """Obtiene el primer valor encontrado por llave, ignorando mayúsculas/minúsculas."""
                if not isinstance(data, dict):
                    return None
                for key in keys:
                    if key in data and data.get(key) not in [None, ""]:
                        return data.get(key)
                    for dk, dv in data.items():
                        if isinstance(dk, str) and dk.lower() == str(key).lower() and dv not in [None, ""]:
                            return dv
                return None
            
            # Normalizar respuesta del PAC (puede venir como XML o JSON)
            repuesta_api = {}
            if isinstance(response, dict):
                repuesta_api = response.get("RepuestaAPIRest", response)
            elif isinstance(response, str):
                response_text = response.strip()
                if response_text.startswith("{"):
                    try:
                        response_obj = json.loads(response_text)
                        repuesta_api = response_obj.get("RepuestaAPIRest", response_obj)
                    except Exception:
                        repuesta_api = {}
                else:
                    response_dict = xmltodict.parse(response)
                    repuesta_api = response_dict.get("RepuestaAPIRest", {})
            
            # Extraer codigo y mensaje del PAC
            pac_codigo = _get_ci_value(repuesta_api, "codigo")
            pac_mensaje = _get_ci_value(repuesta_api, "mensaje")
            pdf_value = _get_ci_value(repuesta_api, "pdf", "pdf_b64")

            # Fallback adicional: algunas respuestas anidan el payload útil en 'response'
            if not pdf_value and isinstance(repuesta_api, dict):
                nested_response = repuesta_api.get("response")
                pdf_value = _get_ci_value(nested_response, "pdf", "pdf_b64")
            
            # Extraer el XML del campo <xml>
            xml_content = _get_ci_value(repuesta_api, "xml") or ""
            
            if xml_content:
                # El XML puede estar en base64 o como texto plano en CDATA
                # Intentar decodificar como base64
                try:
                    decoded_bytes = base64.b64decode(xml_content)
                    decoded_xml = decoded_bytes.decode('utf-8')
                    api_logger.info(f"[{cliente}] XML decodificado desde base64")
                except Exception:
                    # Si falla la decodificación base64, asumir que ya está en texto plano
                    decoded_xml = xml_content
                    api_logger.info(f"[{cliente}] XML extraído como texto plano")
            else:
                api_logger.warning(f"[{cliente}] No se encontró campo 'xml' en la respuesta del PAC")
        except Exception as e:
            api_logger.warning(f"[{cliente}] No se pudo extraer/decodificar XML: {str(e)}, usando respuesta completa")
        
        # Devolver respuesta en formato JSON
        return JSONResponse(
            content={
                "success": True,
                "cliente": cliente,
                "id_ticket": id_ticket,
                "timestamp": datetime.utcnow().isoformat(),
                "response_xml": decoded_xml,
                "pdf": pdf_value,
                "pac_codigo": pac_codigo,
                "pac_mensaje": pac_mensaje,
                "message": mensaje_log if mensaje_log else "CFDI procesado exitosamente"
            },
            status_code=200
        )
        
    finally:
        # Registrar métricas
        latency_ms = (time.perf_counter() - start_time) * 1000
        try:
            record_simple_event(
                conn_mongo=conn_mongo,
                cliente=cliente,
                route="/emision/{cliente}",
                http_status=http_status,
                outcome=outcome,
                latency_ms=latency_ms,
                kind="emision",
                extra={
                    "input_format": input_format,
                    "mensaje_log": mensaje_log[:200] if mensaje_log else None
                }
            )
        except Exception:
            pass


# ============================================================================
# Endpoint: POST /emision/batch
# ============================================================================

@emision.post('/emision/batch', response_model=BatchResponse)
async def emision_batch(request: Request, batch_request: BatchRequest, token_payload: dict = Depends(validate_service_token)):
    """
    Emite múltiples CFDIs en batch para el cliente especificado.
    
    - Máximo 500 items por batch
    - Timeout de 30s por item
    - Items con timeout tienen estado 'timeout' para retry posterior
    """
    start_time = time.perf_counter()
    
    # Obtener datos del request state
    cliente = get_cliente_from_request(request)
    client_config = get_client_config_from_request(request)
    client_mapping = get_client_mapping_from_request(request)
    conn_mongo = get_mongo_from_request(request)
    
    if conn_mongo is None:
        raise HTTPException(status_code=500, detail="Conexión MongoDB no disponible")
    
    # Obtener configuración de batch
    batch_settings = get_client_batch_settings(client_config)
    max_items = batch_settings.get("max_items", 500)
    timeout_per_item = batch_settings.get("timeout_per_item_seconds", 30)
    max_concurrent = batch_settings.get("max_concurrent_per_client", 50)
    
    # Validar número de items
    if len(batch_request.items) > max_items:
        raise HTTPException(
            status_code=400,
            detail=f"Número de items ({len(batch_request.items)}) excede el máximo permitido ({max_items})"
        )
    
    # Generar batch_id
    batch_id = str(uuid.uuid4())
    
    # Obtener configuración
    mysql_config = get_client_mysql_config(client_config)
    endpoint = get_client_endpoint(client_config, "emision_timbrado")
    db_name = get_client_db_name(client_config)  # Obtener nombre de BD
    
    if endpoint is None:
        raise HTTPException(
            status_code=500,
            detail="Endpoint de timbrado no configurado para este cliente"
        )
    
    # Procesar items
    results: List[BatchItemResult] = []
    success_count = 0
    error_count = 0
    timeout_count = 0
    
    # Usar semáforo para limitar concurrencia
    semaphore = asyncio.Semaphore(max_concurrent)
    
    async def process_item(index: int, item: BatchItem) -> BatchItemResult:
        nonlocal success_count, error_count, timeout_count
        
        item_start = time.perf_counter()
        
        try:
            async with semaphore:
                # Obtener XML (soporta tanto xml_b64 como xml_raw)
                try:
                    xml_body = item.get_xml_body()
                except Exception as e:
                    error_count += 1
                    return BatchItemResult(
                        index=index,
                        id_externo=item.id_externo,
                        status="error",
                        http_status=400,
                        message=f"Error obteniendo XML: {str(e)}",
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )

                customer_trx_id = obtiene_customer_trx_id(xml_body)
                emision_anterior = recupera_emision_por_customer_trx_id(
                    customer_trx_id, cliente, conn_mongo
                )
                if emision_anterior and emision_anterior.get("response"):
                    success_count += 1
                    return BatchItemResult(
                        index=index,
                        id_externo=item.id_externo,
                        status="ok",
                        http_status=200,
                        message="Emisión previamente procesada; respuesta recuperada de MongoDB",
                        response_xml=emision_anterior["response"][:500],
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                
                # Procesar con timeout
                try:
                    conn_mysql = get_mysql_client_direct(mysql_config) if mysql_config else None
                    
                    # Ejecutar en thread pool para no bloquear
                    loop = asyncio.get_event_loop()
                    
                    xml_timbrar, id_ticket = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            lambda: procesa_xml_v1(xml_body, conn_mysql, conn_mongo, cliente=cliente, mapping=client_mapping, db_name=db_name)
                        ),
                        timeout=timeout_per_item
                    )
                    
                    response, mensaje_log = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            lambda: enviar_peticion_xml(endpoint, xml_timbrar, id_ticket, cliente, conn_mongo)
                        ),
                        timeout=timeout_per_item
                    )
                    
                    # Guardar en mongo
                    try:
                        await loop.run_in_executor(
                            None,
                            lambda: guarda_response_mongo(
                                response, id_ticket, cliente, conn_mongo, xml_body, customer_trx_id
                            )
                        )
                    except Exception:
                        pass
                    
                    if conn_mysql:
                        conn_mysql.close()
                    
                    success_count += 1
                    return BatchItemResult(
                        index=index,
                        id_externo=item.id_externo,
                        status="ok",
                        http_status=200,
                        response_xml=response[:500] if response else None,  # Truncar
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
                except asyncio.TimeoutError:
                    timeout_count += 1
                    return BatchItemResult(
                        index=index,
                        id_externo=item.id_externo,
                        status="timeout",
                        http_status=504,
                        message=f"Timeout después de {timeout_per_item}s",
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
                except Exception as e:
                    error_count += 1
                    return BatchItemResult(
                        index=index,
                        id_externo=item.id_externo,
                        status="error",
                        http_status=500,
                        message=str(e)[:200],
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
        except Exception as e:
            error_count += 1
            return BatchItemResult(
                index=index,
                id_externo=item.id_externo,
                status="error",
                http_status=500,
                message=str(e)[:200],
                latency_ms=(time.perf_counter() - item_start) * 1000
            )
    
    # Procesar todos los items
    tasks = [process_item(i, item) for i, item in enumerate(batch_request.items)]
    results = await asyncio.gather(*tasks)
    results.sort(key=lambda x: x.index)
    
    # Guardar batch en MongoDB
    try:
        batch_doc = {
            "_id": batch_id,
            "cliente": cliente,
            "created_at": datetime.utcnow(),
            "total_items": len(batch_request.items),
            "processed": len(results),
            "success": success_count,
            "errors": error_count,
            "timeouts": timeout_count,
            "items": [item.model_dump() for item in batch_request.items],
            "results": [r.model_dump() for r in results],
            "retry_history": []
        }
        conn_mongo[cliente]["batch_emissions"].insert_one(batch_doc)
    except Exception:
        pass
    
    # Registrar métrica
    latency_ms = (time.perf_counter() - start_time) * 1000
    try:
        record_simple_event(
            conn_mongo=conn_mongo,
            cliente=cliente,
            route="/emision/{cliente}/batch",
            http_status=200,
            outcome="ok" if error_count == 0 and timeout_count == 0 else "partial",
            latency_ms=latency_ms,
            kind="batch",
            extra={
                "batch_id": batch_id,
                "total": len(batch_request.items),
                "success": success_count,
                "errors": error_count,
                "timeouts": timeout_count
            }
        )
    except Exception:
        pass
    
    return BatchResponse(
        batch_id=batch_id,
        total_items=len(batch_request.items),
        processed=len(results),
        success=success_count,
        errors=error_count,
        timeouts=timeout_count,
        results=results
    )


# ============================================================================
# Endpoint: POST /emision/batch/retry
# ============================================================================

@emision.post('/emision/batch/retry', response_model=BatchResponse)
async def emision_batch_retry(request: Request, retry_request: BatchRetryRequest, token_payload: dict = Depends(validate_service_token)):
    """
    Reintenta items fallidos de un batch anterior.
    
    Solo permite reintentar items con estado 'error' o 'timeout'.
    Mantiene historial de hasta 10 intentos por batch.
    """
    start_time = time.perf_counter()
    
    # Obtener datos del request state
    cliente = get_cliente_from_request(request)
    client_config = get_client_config_from_request(request)
    client_mapping = get_client_mapping_from_request(request)
    conn_mongo = get_mongo_from_request(request)
    
    if conn_mongo is None:
        raise HTTPException(status_code=500, detail="Conexión MongoDB no disponible")
    
    # Buscar batch original
    batch_collection = conn_mongo[cliente]["batch_emissions"]
    batch_doc = batch_collection.find_one({"_id": retry_request.batch_id})
    
    if batch_doc is None:
        raise HTTPException(
            status_code=404,
            detail=f"Batch '{retry_request.batch_id}' no encontrado"
        )
    
    # Verificar índices válidos para retry
    original_results = batch_doc.get("results", [])
    items = batch_doc.get("items", [])
    
    valid_indices = []
    for idx in retry_request.retry_indices:
        if idx < 0 or idx >= len(original_results):
            raise HTTPException(
                status_code=400,
                detail=f"Índice {idx} fuera de rango"
            )
        
        result = original_results[idx]
        if result.get("status") not in ["error", "timeout"]:
            raise HTTPException(
                status_code=400,
                detail=f"Índice {idx} tiene status '{result.get('status')}', solo se pueden reintentar 'error' o 'timeout'"
            )
        
        valid_indices.append(idx)
    
    if not valid_indices:
        raise HTTPException(status_code=400, detail="No hay índices válidos para reintentar")
    
    # Crear items para retry
    retry_items = [
        BatchItem(
            xml_b64=items[idx].get("xml_b64"),
            id_externo=items[idx].get("id_externo")
        )
        for idx in valid_indices
    ]
    
    # Reutilizar lógica de batch
    retry_batch_request = BatchRequest(items=retry_items)
    
    # Procesar (reutilizamos la lógica de emision_batch pero adaptada)
    batch_settings = get_client_batch_settings(client_config)
    timeout_per_item = batch_settings.get("timeout_per_item_seconds", 30)
    max_concurrent = batch_settings.get("max_concurrent_per_client", 50)
    
    mysql_config = get_client_mysql_config(client_config)
    endpoint = get_client_endpoint(client_config, "emision_timbrado")
    db_name = get_client_db_name(client_config)  # Obtener nombre de BD
    
    if endpoint is None:
        raise HTTPException(
            status_code=500,
            detail="Endpoint de timbrado no configurado"
        )
    
    results: List[BatchItemResult] = []
    success_count = 0
    error_count = 0
    timeout_count = 0
    
    semaphore = asyncio.Semaphore(max_concurrent)
    
    async def process_retry_item(original_index: int, item: BatchItem) -> BatchItemResult:
        nonlocal success_count, error_count, timeout_count
        
        item_start = time.perf_counter()
        
        try:
            async with semaphore:
                # Obtener XML (soporta tanto xml_b64 como xml_raw)
                try:
                    xml_body = item.get_xml_body()
                except Exception as e:
                    error_count += 1
                    return BatchItemResult(
                        index=original_index,
                        id_externo=item.id_externo,
                        status="error",
                        http_status=400,
                        message=f"Error obteniendo XML: {str(e)}",
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )

                customer_trx_id = obtiene_customer_trx_id(xml_body)
                emision_anterior = recupera_emision_por_customer_trx_id(
                    customer_trx_id, cliente, conn_mongo
                )
                if emision_anterior and emision_anterior.get("response"):
                    success_count += 1
                    return BatchItemResult(
                        index=original_index,
                        id_externo=item.id_externo,
                        status="ok",
                        http_status=200,
                        message="Emisión previamente procesada; respuesta recuperada de MongoDB",
                        response_xml=emision_anterior["response"][:500],
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                
                try:
                    conn_mysql = get_mysql_client_direct(mysql_config) if mysql_config else None
                    loop = asyncio.get_event_loop()
                    
                    xml_timbrar, id_ticket = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            lambda: procesa_xml_v1(xml_body, conn_mysql, conn_mongo, cliente=cliente, mapping=client_mapping, db_name=db_name)
                        ),
                        timeout=timeout_per_item
                    )
                    
                    response, mensaje_log = await asyncio.wait_for(
                        loop.run_in_executor(
                            None,
                            lambda: enviar_peticion_xml(endpoint, xml_timbrar, id_ticket, cliente, conn_mongo)
                        ),
                        timeout=timeout_per_item
                    )
                    
                    try:
                        await loop.run_in_executor(
                            None,
                            lambda: guarda_response_mongo(
                                response, id_ticket, cliente, conn_mongo, xml_body, customer_trx_id
                            )
                        )
                    except Exception:
                        pass
                    
                    if conn_mysql:
                        conn_mysql.close()
                    
                    success_count += 1
                    return BatchItemResult(
                        index=original_index,
                        id_externo=item.id_externo,
                        status="ok",
                        http_status=200,
                        response_xml=response[:500] if response else None,
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
                except asyncio.TimeoutError:
                    timeout_count += 1
                    return BatchItemResult(
                        index=original_index,
                        id_externo=item.id_externo,
                        status="timeout",
                        http_status=504,
                        message=f"Timeout después de {timeout_per_item}s",
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
                except Exception as e:
                    error_count += 1
                    return BatchItemResult(
                        index=original_index,
                        id_externo=item.id_externo,
                        status="error",
                        http_status=500,
                        message=str(e)[:200],
                        latency_ms=(time.perf_counter() - item_start) * 1000
                    )
                    
        except Exception as e:
            error_count += 1
            return BatchItemResult(
                index=original_index,
                id_externo=item.id_externo,
                status="error",
                http_status=500,
                message=str(e)[:200],
                latency_ms=(time.perf_counter() - item_start) * 1000
            )
    
    # Procesar retries
    tasks = [
        process_retry_item(valid_indices[i], item) 
        for i, item in enumerate(retry_items)
    ]
    results = await asyncio.gather(*tasks)
    
    # Actualizar batch original con resultados del retry
    retry_record = {
        "timestamp": datetime.utcnow(),
        "indices": valid_indices,
        "results": [r.model_dump() for r in results]
    }
    
    # Actualizar resultados en el batch original
    updates = {}
    for result in results:
        updates[f"results.{result.index}"] = result.model_dump()
    
    # Push al historial con $slice para mantener solo los últimos 10
    batch_collection.update_one(
        {"_id": retry_request.batch_id},
        {
            "$set": updates,
            "$push": {
                "retry_history": {
                    "$each": [retry_record],
                    "$slice": -10
                }
            }
        }
    )
    
    # Registrar métrica
    latency_ms = (time.perf_counter() - start_time) * 1000
    try:
        record_simple_event(
            conn_mongo=conn_mongo,
            cliente=cliente,
            route="/emision/{cliente}/batch/retry",
            http_status=200,
            outcome="ok" if error_count == 0 and timeout_count == 0 else "partial",
            latency_ms=latency_ms,
            kind="batch_retry",
            extra={
                "batch_id": retry_request.batch_id,
                "retried": len(valid_indices),
                "success": success_count,
                "errors": error_count,
                "timeouts": timeout_count
            }
        )
    except Exception:
        pass
    
    return BatchResponse(
        batch_id=retry_request.batch_id,
        total_items=len(valid_indices),
        processed=len(results),
        success=success_count,
        errors=error_count,
        timeouts=timeout_count,
        results=results
    )
