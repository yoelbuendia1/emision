"""
config_cache.py - Cache LRU en memoria para configuración de clientes.

Implementa un cache con límite configurable (default 20) para evitar
consultas repetidas a MongoDB por cada request.
"""

from collections import OrderedDict
from typing import Dict, Any, Optional, Tuple
from threading import Lock
from pymongo import MongoClient
from datetime import datetime

from utils.client_config import fetch_client_config, fetch_client_mapping, fetch_global_config


class ClientConfigCache:
    """
    Cache LRU thread-safe para configuración y mapping de clientes.
    
    El límite del cache se obtiene de admin.system_config.runtime_limits.max_client_cache_size
    """
    
    def __init__(self, max_size: int = 20):
        """
        Inicializa el cache.
        
        Args:
            max_size: Tamaño máximo del cache (número de clientes)
        """
        self._cache: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._max_size = max_size
        self._lock = Lock()
        self._hits = 0
        self._misses = 0
        self._last_global_config_fetch: Optional[datetime] = None
        self._global_config_ttl_seconds = 300  # 5 minutos
    
    def get(self, cliente: str) -> Optional[Dict[str, Any]]:
        """
        Obtiene la configuración de un cliente del cache.
        
        Args:
            cliente: Nombre del cliente
            
        Returns:
            dict con 'config' y 'mapping' si existe en cache, None si no
        """
        with self._lock:
            if cliente in self._cache:
                # Mover al final (más reciente)
                self._cache.move_to_end(cliente)
                self._hits += 1
                return self._cache[cliente]
            self._misses += 1
            return None
    
    def set(self, cliente: str, config: Dict[str, Any], mapping: Dict[str, Any]) -> None:
        """
        Guarda la configuración de un cliente en el cache.
        
        Args:
            cliente: Nombre del cliente
            config: Configuración del cliente
            mapping: Mapping del cliente
        """
        with self._lock:
            if cliente in self._cache:
                # Actualizar y mover al final
                self._cache.move_to_end(cliente)
            else:
                # Evict si llegamos al límite
                while len(self._cache) >= self._max_size:
                    self._cache.popitem(last=False)  # Elimina el más antiguo
            
            self._cache[cliente] = {
                "config": config,
                "mapping": mapping,
                "cached_at": datetime.utcnow()
            }
    
    def invalidate(self, cliente: str) -> bool:
        """
        Invalida (elimina) la entrada de un cliente del cache.
        
        Args:
            cliente: Nombre del cliente
            
        Returns:
            True si se eliminó, False si no existía
        """
        with self._lock:
            if cliente in self._cache:
                del self._cache[cliente]
                return True
            return False
    
    def clear(self) -> int:
        """
        Limpia todo el cache.
        
        Returns:
            Número de entradas eliminadas
        """
        with self._lock:
            count = len(self._cache)
            self._cache.clear()
            return count
    
    def resize(self, new_max_size: int) -> None:
        """
        Cambia el tamaño máximo del cache.
        
        Args:
            new_max_size: Nuevo tamaño máximo
        """
        with self._lock:
            self._max_size = new_max_size
            # Evict entradas excedentes
            while len(self._cache) > self._max_size:
                self._cache.popitem(last=False)
    
    def get_stats(self) -> Dict[str, Any]:
        """
        Obtiene estadísticas del cache.
        
        Returns:
            dict con estadísticas del cache
        """
        with self._lock:
            total_requests = self._hits + self._misses
            hit_rate = (self._hits / total_requests * 100) if total_requests > 0 else 0
            
            return {
                "current_size": len(self._cache),
                "max_size": self._max_size,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate_percent": round(hit_rate, 2),
                "clients_cached": list(self._cache.keys())
            }
    
    @property
    def max_size(self) -> int:
        """Retorna el tamaño máximo actual del cache."""
        return self._max_size


# Instancia global del cache
_config_cache: Optional[ClientConfigCache] = None


def get_config_cache() -> ClientConfigCache:
    """
    Obtiene la instancia global del cache de configuración.
    
    Returns:
        ClientConfigCache: Instancia del cache
    """
    global _config_cache
    if _config_cache is None:
        _config_cache = ClientConfigCache()
    return _config_cache


def init_config_cache(conn_mongo: MongoClient) -> ClientConfigCache:
    """
    Inicializa el cache con la configuración de tamaño desde MongoDB.
    
    Args:
        conn_mongo: Conexión a MongoDB
        
    Returns:
        ClientConfigCache: Instancia del cache inicializada
    """
    global _config_cache
    
    # Obtener límite desde MongoDB
    global_config = fetch_global_config(conn_mongo)
    max_size = global_config.get("max_client_cache_size", 20)
    
    _config_cache = ClientConfigCache(max_size=max_size)
    return _config_cache


def get_client_config_cached(
    conn_mongo: MongoClient, 
    cliente: str,
    force_refresh: bool = False
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Obtiene configuración y mapping de un cliente, usando cache.
    
    Args:
        conn_mongo: Conexión a MongoDB
        cliente: Nombre del cliente
        force_refresh: Si True, ignora el cache y consulta MongoDB
        
    Returns:
        Tuple de (config, mapping), ambos pueden ser None si no existen
    """
    cache = get_config_cache()
    
    # Intentar obtener del cache
    if not force_refresh:
        cached = cache.get(cliente)
        if cached:
            return cached.get("config"), cached.get("mapping")
    
    # Cache miss o force_refresh - consultar MongoDB
    config = fetch_client_config(conn_mongo, cliente)
    mapping = fetch_client_mapping(conn_mongo, cliente)
    
    # Guardar en cache solo si tenemos al menos config o mapping
    if config is not None or mapping is not None:
        cache.set(cliente, config, mapping)
    
    return config, mapping
