"""
util_integration.py - Utilidades para integración con servicios externos

Maneja el envío de respuestas de timbrado a servicios externos (BF - Bóveda Fiscal)
"""

import requests
import logging
import base64
from typing import Tuple, Dict, Any

# Logger
integration_logger = logging.getLogger("api_emision_global.integration")


def envio_respuesta_pac_a_bf(
    endpoint_bf: str,
    response_pac: Dict[str, Any],
    status_code_pac: int,
    cliente: str,
    id_ticket: str
) -> Tuple[int, str]:
    """
    Envía la respuesta del PAC al servicio de Bóveda Fiscal (BF).
    
    El servicio BF espera un formato específico con los campos:
    - pdf: string (base64, opcional por ahora)
    - xml: string (XML del CFDI timbrado, decodificado)
    - mensaje: string (mensaje del PAC)
    - codigo: string (código de respuesta del PAC)
    - uuid: string (UUID del CFDI)
    - cliente: string (nombre del cliente)
    
    Este envío NO detiene el flujo principal. Si BF falla, se registra
    el error pero el timbrado ya se completó exitosamente.
    
    Args:
        endpoint_bf: URL del servicio de Bóveda Fiscal
        response_pac: Respuesta del PAC (puede ser dict de JSON o XML parseado)
        status_code_pac: Status code HTTP de la respuesta del PAC
        cliente: Nombre del cliente
        id_ticket: ID del ticket de la transacción
    
    Returns:
        Tuple de (status_code, response_text)
    """
    if not endpoint_bf:
        integration_logger.debug(f"[{cliente}] No se configuró endpoint BF, omitiendo envío")
        return 0, "endpoint_bf no configurado"
    
    # Extraer datos del response_pac
    try:
        # response_pac puede venir como dict (ya parseado) o necesitar parsing
        if isinstance(response_pac, dict):
            datos = response_pac
        else:
            # Si viene como string, intentar parsear
            import xmltodict
            datos = xmltodict.parse(str(response_pac))
            if "RepuestaAPIRest" in datos:
                datos = datos["RepuestaAPIRest"]
        
        # Extraer campos requeridos (tolerante a errores/formatos)
        codigo = str(datos.get("codigo", "") or "")
        mensaje = str(datos.get("mensaje", "") or "")
        uuid = str(datos.get("uuid", "") or datos.get("UUID", "") or "")
        xml_content = datos.get("xml", "") or ""

        # Si la respuesta viene como error plano, mapear a los campos esperados por BF
        if not mensaje and isinstance(datos, dict) and "error" in datos:
            mensaje = str(datos.get("error", ""))

        # Si no hay codigo en el payload, usar el status code HTTP del PAC como fallback
        if not codigo and status_code_pac:
            codigo = str(status_code_pac)
        
        # BF espera el campo "xml" en BASE64.
        # La respuesta del PAC puede venir con xml en texto plano o en base64.
        xml_decoded = ""
        xml_base64 = ""
        if xml_content:
            # 1) Si el contenido parece XML (texto plano), codificarlo a base64.
            if isinstance(xml_content, str) and (xml_content.lstrip().startswith("<") or "<?xml" in xml_content[:50]):
                xml_decoded = xml_content
                xml_base64 = base64.b64encode(xml_decoded.encode("utf-8")).decode("ascii")
                integration_logger.debug(f"[{cliente}] XML en texto plano -> base64 para BF")
            else:
                # 2) Intentar decodificar base64; si da XML válido, usamos el base64 original.
                try:
                    xml_bytes = base64.b64decode(str(xml_content))
                    xml_try = xml_bytes.decode('utf-8')
                    if xml_try.lstrip().startswith("<"):
                        xml_decoded = xml_try
                        xml_base64 = str(xml_content)
                        integration_logger.debug(f"[{cliente}] XML ya venía en base64 para BF")
                    else:
                        # No parece XML: tratarlo como texto y codificar
                        xml_decoded = str(xml_content)
                        xml_base64 = base64.b64encode(xml_decoded.encode("utf-8")).decode("ascii")
                        integration_logger.debug(f"[{cliente}] XML no identificable -> base64 por fallback")
                except Exception:
                    # Fallback total: asumir texto plano
                    xml_decoded = str(xml_content)
                    xml_base64 = base64.b64encode(xml_decoded.encode("utf-8")).decode("ascii")
                    integration_logger.debug(f"[{cliente}] XML fallback texto -> base64 para BF")
        
        # Preparar payload en el formato esperado por BF
        payload = {
            "pdf": "",  # Por ahora vacío, se puede agregar después
            "xml": xml_base64,
            "mensaje": mensaje,
            "codigo": codigo,
            "uuid": uuid,
            "cliente": cliente
        }

        # Console log (stdout) para ver exactamente qué se envía a BF
        # Nota: truncamos el XML para no saturar logs.
        try:
            xml_len = len(payload.get("xml") or "")
            xml_preview = (str(payload.get("xml") or "")[:120])
            print(
                "[BF][PAYLOAD] "
                f"endpoint={endpoint_bf} cliente={cliente} id_ticket={id_ticket} "
                f"codigo={codigo} uuid={uuid} mensaje={mensaje[:200]} xml_b64_len={xml_len} xml_b64_preview={xml_preview}"
            )
        except Exception:
            # No romper flujo por logging
            pass
        
        integration_logger.info(
            f"[{cliente}] Enviando respuesta PAC a BF: {endpoint_bf} "
            f"(codigo: {codigo}, uuid: {uuid[:8] if uuid else 'N/A'}...)"
        )
        integration_logger.debug(f"[{cliente}] Payload BF: codigo={codigo}, mensaje={mensaje}, uuid={uuid}")
        
    except Exception as e:
        integration_logger.error(
            f"[{cliente}] ❌ Error preparando payload para BF: {str(e)}. "
            f"No se enviará a BF pero el timbrado se completó correctamente.",
            exc_info=True
        )
        return 0, f"error_preparando_payload: {str(e)}"
    
    try:
        response = requests.post(
            endpoint_bf,
            json=payload,
            timeout=10
        )
        
        if response.status_code == 200:
            integration_logger.info(f"[{cliente}] ✅ BF respondió correctamente (200)")
        else:
            integration_logger.warning(
                f"[{cliente}] ⚠️ BF respondió con status {response.status_code}: {response.text[:200]}"
            )
        
        integration_logger.debug(f"[{cliente}] Respuesta BF completa: {response.text[:500]}")
        
        return response.status_code, response.text
        
    except requests.exceptions.Timeout:
        integration_logger.error(
            f"[{cliente}] ❌ Timeout al enviar a BF ({endpoint_bf}). "
            f"El servicio BF no respondió en 10 segundos. El timbrado se completó correctamente."
        )
        return 0, "timeout"
        
    except requests.exceptions.ConnectionError as e:
        integration_logger.error(
            f"[{cliente}] ❌ Error de conexión con BF ({endpoint_bf}): {str(e)}. "
            f"Verifique que el servicio BF esté disponible. El timbrado se completó correctamente."
        )
        return 0, f"connection_error: {str(e)}"
        
    except requests.exceptions.RequestException as e:
        integration_logger.error(
            f"[{cliente}] ❌ Error al enviar a BF ({endpoint_bf}): {str(e)}. "
            f"El timbrado se completó correctamente."
        )
        return 0, str(e)
        
    except Exception as e:
        integration_logger.error(
            f"[{cliente}] ❌ Error inesperado al enviar a BF: {str(e)}. "
            f"El timbrado se completó correctamente.",
            exc_info=True
        )
        return 0, str(e)


# Mantener alias para compatibilidad con código existente
envio_respuesta_pac_a_if = envio_respuesta_pac_a_bf
