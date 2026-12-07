"""
client_config.py - Funciones para obtener configuración y mapping por cliente desde MongoDB.

Este módulo reemplaza la lectura de config.ini por consultas a MongoDB,
donde cada cliente tiene su propia base de datos con la colección `cu_config`.
"""

from pymongo import MongoClient
from typing import Optional, Dict, Any


def fetch_client_mapping(conn_mongo: MongoClient, cliente: str) -> Optional[Dict[str, Any]]:
    """
    Obtiene el mapping de emisión CFDI 4.0 para un cliente específico.
    
    Args:
        conn_mongo: Conexión a MongoDB
        cliente: Nombre del cliente (corresponde al nombre de la base de datos)
    
    Returns:
        dict: Documento de mapping si existe, None si no se encuentra
    """
    try:
        db = conn_mongo[cliente]
        collection = db["cu_config"]
        
        doc = collection.find_one({"propiedad": "emision_cfdi40_api"})
        
        if doc and "mapping" in doc:
            return doc["mapping"]
        elif doc:
            # Si el documento existe pero no tiene campo "mapping", retornar el doc completo
            return doc
        return None
    except Exception as e:
        raise Exception(f"Error al obtener mapping para cliente '{cliente}': {str(e)}")


def fetch_client_config(conn_mongo: MongoClient, cliente: str) -> Optional[Dict[str, Any]]:
    """
    Obtiene la configuración de aplicación para un cliente específico.
    
    Args:
        conn_mongo: Conexión a MongoDB
        cliente: Nombre del cliente (corresponde al nombre de la base de datos)
    
    Returns:
        dict: Documento de configuración si existe, None si no se encuentra
    """
    try:
        db = conn_mongo[cliente]
        collection = db["cu_config"]
        
        doc = collection.find_one({"propiedad": "application_configuration"})
        
        return doc
    except Exception as e:
        raise Exception(f"Error al obtener configuración para cliente '{cliente}': {str(e)}")


def fetch_global_config(conn_mongo: MongoClient) -> Dict[str, Any]:
    """
    Obtiene la configuración global del sistema desde admin.system_config.
    
    Args:
        conn_mongo: Conexión a MongoDB
    
    Returns:
        dict: Configuración global con valores por defecto si no existe
    """
    default_config = {
        "_id": "runtime_limits",
        "max_client_cache_size": 20,
        "global_rate_limit": 200,
    }
    
    try:
        db = conn_mongo["admin"]
        collection = db["system_config"]
        
        doc = collection.find_one({"_id": "runtime_limits"})
        
        if doc:
            # Merge con defaults para asegurar que todos los campos existan
            return {**default_config, **doc}
        return default_config
    except Exception:
        return default_config


def get_client_endpoint(client_config: Dict[str, Any], endpoint_key: str) -> Optional[str]:
    """
    Obtiene un endpoint específico de la configuración del cliente.
    
    Args:
        client_config: Configuración del cliente
        endpoint_key: Clave del endpoint (ej: "emision_timbrado", "cancelacion")
    
    Returns:
        str: URL del endpoint si existe, None si no se encuentra
    """
    if not client_config:
        return None
    
    endpoints = client_config.get("endpoints", {})
    return endpoints.get(endpoint_key)


def get_client_mysql_config(client_config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Obtiene la configuración MySQL del cliente.
    
    Args:
        client_config: Configuración del cliente
    
    Returns:
        dict: Configuración MySQL si existe, None si no se encuentra
    """
    if not client_config:
        return None
    
    return client_config.get("mysql")


def get_client_db_name(client_config: Dict[str, Any]) -> Optional[str]:
    """
    Obtiene el nombre de la base de datos de entidades del cliente.
    
    Args:
        client_config: Configuración del cliente
    
    Returns:
        str: Nombre de la base de datos si existe, None si no se encuentra
    """
    if not client_config:
        return None
    
    mysql_config = client_config.get("mysql", {})
    return mysql_config.get("database") or mysql_config.get("db_name")


def get_client_input_config(client_config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Obtiene la configuración de entrada del cliente con valores por defecto.
    
    Args:
        client_config: Configuración del cliente
    
    Returns:
        dict: Configuración de entrada con defaults aplicados
    """
    defaults = {
        "allowed_formats": ["xml_raw", "xml_b64_json", "xml_b64_plain"],
        "base64_field": "xml_b64",
        "max_payload_bytes": 5242880  # 5MB
    }
    
    if not client_config:
        return defaults
    
    input_config = client_config.get("input", {})
    return {**defaults, **input_config}


def get_client_batch_settings(client_config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Obtiene la configuración de batch del cliente con valores por defecto.
    
    Args:
        client_config: Configuración del cliente
    
    Returns:
        dict: Configuración de batch con defaults aplicados
    """
    defaults = {
        "max_items": 500,
        "timeout_per_item_seconds": 30,
        "max_concurrent_per_client": 50
    }
    
    if not client_config:
        return defaults
    
    batch_settings = client_config.get("batch_settings", {})
    return {**defaults, **batch_settings}


def get_client_logging_config(client_config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Obtiene la configuración de logging del cliente con valores por defecto.
    
    Args:
        client_config: Configuración del cliente
    
    Returns:
        dict: Configuración de logging con defaults aplicados
    """
    defaults = {
        "level": "INFO"
    }
    
    if not client_config:
        return defaults
    
    logging_config = client_config.get("logging", {})
    return {**defaults, **logging_config}
