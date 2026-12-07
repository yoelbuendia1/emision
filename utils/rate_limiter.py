"""
rate_limiter.py - Rate limiting para batch y concurrencia.

Implementa:
- Rate limit global
- Límite de concurrencia por cliente
- Semáforos para control de acceso
"""

import asyncio
from typing import Dict, Optional
from datetime import datetime, timedelta
from threading import Lock
from collections import defaultdict

from pymongo import MongoClient
from utils.client_config import fetch_global_config, get_client_batch_settings


class RateLimitExceeded(Exception):
    """Excepción cuando se excede el rate limit."""
    def __init__(self, message: str, retry_after_seconds: int = 60):
        self.message = message
        self.retry_after_seconds = retry_after_seconds
        super().__init__(self.message)


class ConcurrencyLimitExceeded(Exception):
    """Excepción cuando se excede el límite de concurrencia."""
    def __init__(self, message: str, current: int, max_limit: int):
        self.message = message
        self.current = current
        self.max_limit = max_limit
        super().__init__(self.message)


class TokenBucket:
    """
    Implementación de token bucket para rate limiting.
    """
    
    def __init__(self, rate: float, capacity: int):
        """
        Inicializa el token bucket.
        
        Args:
            rate: Tokens por segundo
            capacity: Capacidad máxima del bucket
        """
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.last_update = datetime.utcnow()
        self._lock = Lock()
    
    def _refill(self) -> None:
        """Rellena tokens basándose en el tiempo transcurrido."""
        now = datetime.utcnow()
        elapsed = (now - self.last_update).total_seconds()
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        self.last_update = now
    
    def consume(self, tokens: int = 1) -> bool:
        """
        Intenta consumir tokens.
        
        Args:
            tokens: Número de tokens a consumir
            
        Returns:
            True si se pudieron consumir, False si no hay suficientes
        """
        with self._lock:
            self._refill()
            if self.tokens >= tokens:
                self.tokens -= tokens
                return True
            return False
    
    def get_wait_time(self, tokens: int = 1) -> float:
        """
        Calcula el tiempo de espera para tener suficientes tokens.
        
        Args:
            tokens: Número de tokens necesarios
            
        Returns:
            Segundos a esperar (0 si hay suficientes tokens)
        """
        with self._lock:
            self._refill()
            if self.tokens >= tokens:
                return 0
            needed = tokens - self.tokens
            return needed / self.rate


class ClientSemaphore:
    """
    Semáforo asyncio para controlar concurrencia por cliente.
    """
    
    def __init__(self, max_concurrent: int):
        """
        Inicializa el semáforo.
        
        Args:
            max_concurrent: Número máximo de operaciones concurrentes
        """
        self.max_concurrent = max_concurrent
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._current = 0
        self._lock = asyncio.Lock()
    
    async def acquire(self, timeout: Optional[float] = None) -> bool:
        """
        Adquiere el semáforo.
        
        Args:
            timeout: Timeout en segundos (None = sin timeout)
            
        Returns:
            True si se adquirió, False si timeout
        """
        try:
            if timeout:
                await asyncio.wait_for(self._semaphore.acquire(), timeout)
            else:
                await self._semaphore.acquire()
            
            async with self._lock:
                self._current += 1
            return True
        except asyncio.TimeoutError:
            return False
    
    def release(self) -> None:
        """Libera el semáforo."""
        self._semaphore.release()
        # No usamos lock aquí porque release es sincrónico
    
    @property
    def current(self) -> int:
        """Número actual de operaciones en progreso."""
        return self.max_concurrent - self._semaphore._value
    
    async def __aenter__(self):
        await self.acquire()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


class RateLimiter:
    """
    Rate limiter global y por cliente.
    """
    
    def __init__(self, global_rate: int = 200):
        """
        Inicializa el rate limiter.
        
        Args:
            global_rate: Requests por segundo global
        """
        self._global_bucket = TokenBucket(rate=global_rate, capacity=global_rate * 2)
        self._client_semaphores: Dict[str, ClientSemaphore] = {}
        self._client_semaphore_lock = Lock()
    
    def check_global_rate(self, tokens: int = 1) -> bool:
        """
        Verifica y consume tokens del rate limit global.
        
        Args:
            tokens: Número de tokens a consumir
            
        Returns:
            True si está permitido, False si excede el límite
        """
        return self._global_bucket.consume(tokens)
    
    def get_global_wait_time(self, tokens: int = 1) -> float:
        """
        Obtiene el tiempo de espera para el rate limit global.
        
        Args:
            tokens: Número de tokens necesarios
            
        Returns:
            Segundos a esperar
        """
        return self._global_bucket.get_wait_time(tokens)
    
    def get_client_semaphore(self, cliente: str, max_concurrent: int = 50) -> ClientSemaphore:
        """
        Obtiene o crea el semáforo para un cliente.
        
        Args:
            cliente: Nombre del cliente
            max_concurrent: Límite de concurrencia para el cliente
            
        Returns:
            ClientSemaphore para el cliente
        """
        with self._client_semaphore_lock:
            if cliente not in self._client_semaphores:
                self._client_semaphores[cliente] = ClientSemaphore(max_concurrent)
            return self._client_semaphores[cliente]
    
    def get_stats(self) -> Dict:
        """Obtiene estadísticas del rate limiter."""
        stats = {
            "global_tokens_available": self._global_bucket.tokens,
            "global_capacity": self._global_bucket.capacity,
            "clients": {}
        }
        
        for cliente, sem in self._client_semaphores.items():
            stats["clients"][cliente] = {
                "current_concurrent": sem.current,
                "max_concurrent": sem.max_concurrent
            }
        
        return stats


# Instancia global del rate limiter
_rate_limiter: Optional[RateLimiter] = None


def get_rate_limiter() -> RateLimiter:
    """Obtiene la instancia global del rate limiter."""
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = RateLimiter()
    return _rate_limiter


def init_rate_limiter(conn_mongo: MongoClient) -> RateLimiter:
    """
    Inicializa el rate limiter con configuración de MongoDB.
    
    Args:
        conn_mongo: Conexión a MongoDB
        
    Returns:
        RateLimiter inicializado
    """
    global _rate_limiter
    
    global_config = fetch_global_config(conn_mongo)
    global_rate = global_config.get("global_rate_limit", 200)
    
    _rate_limiter = RateLimiter(global_rate=global_rate)
    return _rate_limiter


async def acquire_client_slot(
    cliente: str,
    client_config: Optional[Dict] = None,
    timeout: Optional[float] = None
) -> ClientSemaphore:
    """
    Adquiere un slot de concurrencia para un cliente.
    
    Args:
        cliente: Nombre del cliente
        client_config: Configuración del cliente (opcional)
        timeout: Timeout en segundos
        
    Returns:
        ClientSemaphore (debe ser liberado con release())
        
    Raises:
        ConcurrencyLimitExceeded: Si no se puede adquirir el slot
    """
    rate_limiter = get_rate_limiter()
    
    # Obtener límite de concurrencia
    batch_settings = get_client_batch_settings(client_config)
    max_concurrent = batch_settings.get("max_concurrent_per_client", 50)
    
    semaphore = rate_limiter.get_client_semaphore(cliente, max_concurrent)
    
    if not await semaphore.acquire(timeout=timeout):
        raise ConcurrencyLimitExceeded(
            f"Límite de concurrencia excedido para cliente '{cliente}'",
            current=semaphore.current,
            max_limit=max_concurrent
        )
    
    return semaphore


def check_global_rate_limit(tokens: int = 1) -> None:
    """
    Verifica el rate limit global.
    
    Args:
        tokens: Número de tokens a consumir
        
    Raises:
        RateLimitExceeded: Si se excede el límite
    """
    rate_limiter = get_rate_limiter()
    
    if not rate_limiter.check_global_rate(tokens):
        wait_time = rate_limiter.get_global_wait_time(tokens)
        raise RateLimitExceeded(
            "Rate limit global excedido",
            retry_after_seconds=int(wait_time) + 1
        )
