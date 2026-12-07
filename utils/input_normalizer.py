"""
input_normalizer.py - Normalizador de entrada multi-formato.

Soporta múltiples formatos de entrada para el XML:
- application/xml: XML raw (string)
- application/json: JSON con campo xml_b64 (base64)
- text/plain: Body completo en base64

Fase 1: Sin soporte para multipart/form-data (responde 415)
"""

import base64
import json
from typing import Tuple, Dict, Any, Optional
from fastapi import Request
import xml.etree.ElementTree as ET

from utils.client_config import get_client_input_config


class InputNormalizerError(Exception):
    """Excepción base para errores de normalización de entrada."""
    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(self.message)


class UnsupportedMediaTypeError(InputNormalizerError):
    """Error cuando el Content-Type no es soportado."""
    def __init__(self, message: str):
        super().__init__(message, status_code=415)


class PayloadTooLargeError(InputNormalizerError):
    """Error cuando el payload excede el tamaño máximo."""
    def __init__(self, message: str):
        super().__init__(message, status_code=413)


class InvalidXMLError(InputNormalizerError):
    """Error cuando el XML es inválido."""
    def __init__(self, message: str):
        super().__init__(message, status_code=400)


async def parse_input(request: Request) -> Tuple[str, Dict[str, Any]]:
    """
    Parsea la entrada del request y retorna el XML normalizado.
    
    Args:
        request: Request de FastAPI
        
    Returns:
        Tuple de (xml_body: str, meta: dict)
        meta incluye: input_format, raw_size_bytes, content_type
        
    Raises:
        InputNormalizerError: Si hay error al parsear
        UnsupportedMediaTypeError: Si el Content-Type no es soportado
        PayloadTooLargeError: Si el payload es muy grande
        InvalidXMLError: Si el XML es inválido
    """
    # Obtener configuración de entrada del cliente (si existe)
    client_config = getattr(request.state, "client_config", None)
    input_config = get_client_input_config(client_config)
    
    allowed_formats = input_config.get("allowed_formats", ["xml_raw", "xml_b64_json", "xml_b64_plain"])
    base64_field = input_config.get("base64_field", "xml_b64")
    max_payload_bytes = input_config.get("max_payload_bytes", 5242880)
    
    # Obtener Content-Type
    content_type = request.headers.get("content-type", "").lower()
    
    # Leer body raw
    body_bytes = await request.body()
    raw_size_bytes = len(body_bytes)
    
    # Validar tamaño del payload
    if raw_size_bytes > max_payload_bytes:
        raise PayloadTooLargeError(
            f"Payload excede el tamaño máximo permitido ({max_payload_bytes} bytes)"
        )
    
    meta = {
        "raw_size_bytes": raw_size_bytes,
        "content_type": content_type,
    }
    
    # Procesar según Content-Type
    if content_type.startswith("application/xml") or content_type.startswith("text/xml"):
        # XML raw
        if "xml_raw" not in allowed_formats:
            raise UnsupportedMediaTypeError("Formato xml_raw no permitido para este cliente")
        
        xml_body = body_bytes.decode("utf-8")
        meta["input_format"] = "xml_raw"
        
    elif content_type.startswith("application/json"):
        # JSON con campo base64
        if "xml_b64_json" not in allowed_formats:
            raise UnsupportedMediaTypeError("Formato xml_b64_json no permitido para este cliente")
        
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise InputNormalizerError(f"JSON inválido: {str(e)}")
        
        if base64_field not in payload:
            raise InputNormalizerError(f"Campo '{base64_field}' no encontrado en el JSON")
        
        try:
            xml_bytes = base64.b64decode(payload[base64_field])
            xml_body = xml_bytes.decode("utf-8")
        except Exception as e:
            raise InputNormalizerError(f"Error al decodificar base64: {str(e)}")
        
        meta["input_format"] = "xml_b64_json"
        meta["decoded_size_bytes"] = len(xml_bytes)
        
    elif content_type.startswith("text/plain"):
        # Body completo en base64
        if "xml_b64_plain" not in allowed_formats:
            raise UnsupportedMediaTypeError("Formato xml_b64_plain no permitido para este cliente")
        
        try:
            xml_bytes = base64.b64decode(body_bytes)
            xml_body = xml_bytes.decode("utf-8")
        except Exception as e:
            raise InputNormalizerError(f"Error al decodificar base64: {str(e)}")
        
        meta["input_format"] = "xml_b64_plain"
        meta["decoded_size_bytes"] = len(xml_bytes)
        
    elif content_type.startswith("multipart/form-data"):
        # Multipart - Fase 2
        raise UnsupportedMediaTypeError(
            "multipart/form-data disponible en fase 2. Use application/xml, application/json o text/plain"
        )
        
    else:
        raise UnsupportedMediaTypeError(
            f"Content-Type '{content_type}' no soportado. "
            "Use application/xml, application/json o text/plain"
        )
    
    # Validar XML básico (parse rápido)
    validate_xml_structure(xml_body)
    
    return xml_body, meta


def validate_xml_structure(xml_body: str) -> bool:
    """
    Valida que el XML tenga una estructura básica correcta.
    
    Args:
        xml_body: String XML a validar
        
    Returns:
        True si es válido
        
    Raises:
        InvalidXMLError: Si el XML es inválido
    """
    try:
        ET.fromstring(xml_body)
        return True
    except ET.ParseError as e:
        raise InvalidXMLError(f"XML mal formado: {str(e)}")


def decode_base64_xml(encoded: str) -> str:
    """
    Decodifica un string base64 a XML.
    
    Args:
        encoded: String en base64
        
    Returns:
        XML decodificado
        
    Raises:
        InputNormalizerError: Si hay error al decodificar
    """
    try:
        xml_bytes = base64.b64decode(encoded)
        return xml_bytes.decode("utf-8")
    except Exception as e:
        raise InputNormalizerError(f"Error al decodificar base64: {str(e)}")


def encode_xml_base64(xml_body: str) -> str:
    """
    Codifica un XML a base64.
    
    Args:
        xml_body: String XML
        
    Returns:
        String en base64
    """
    return base64.b64encode(xml_body.encode("utf-8")).decode("utf-8")
