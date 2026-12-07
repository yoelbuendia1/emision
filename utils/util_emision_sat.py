"""
util_emision_sat.py - Procesamiento de XMLs en formato SAT directo

Este módulo maneja XMLs que vienen en formato estándar del SAT (CFDI 4.0)
sin wrapper personalizado, donde el nodo raíz es directamente <cfdi:Comprobante>.

IMPORTANTE: Este procesador envía el XML TAL CUAL al PAC, sin transformaciones.
El PAC de este tipo de clientes acepta el formato SAT estándar directamente.
"""

import logging
from pymysql import connect
from typing import Tuple
from datetime import datetime

# Logger
api_logger = logging.getLogger("api_emision_global")


def procesa_xml_sat_directo(
    xml_body: str,
    conn_mysql: connect,
    db_name: str,
    cliente: str
) -> Tuple[str, str]:
    """
    Procesa un XML en formato SAT directo (CFDI 4.0 estándar).
    
    Este procesador NO transforma el XML. Lo envía tal cual está al PAC.
    Solo genera un id_ticket para tracking interno.
    
    Args:
        xml_body: XML en formato SAT directo (se envía sin modificar)
        conn_mysql: Conexión MySQL (no se usa actualmente)
        db_name: Nombre de la base de datos de entidades (no se usa actualmente)
        cliente: Nombre del cliente
    
    Returns:
        Tuple de (xml_original, id_ticket_dummy)
    """
    api_logger.info(f"[{cliente}] [SAT DIRECTO] Cliente usa formato SAT estándar")
    api_logger.info(f"[{cliente}] [SAT DIRECTO] XML se enviará al PAC sin transformaciones")
    api_logger.info(f"[{cliente}] [SAT DIRECTO] Tamaño del XML: {len(xml_body)} bytes")
    
    # Generar un id_ticket dummy para tracking
    # El PAC generará su propio ID de transacción
    id_ticket_dummy = f"SAT_{cliente}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    
    api_logger.info(f"[{cliente}] [SAT DIRECTO] ID de tracking interno: {id_ticket_dummy}")
    
    # Devolver el XML original sin modificaciones
    return xml_body, id_ticket_dummy
