"""
metrics.py - Sistema de métricas persistidas en MongoDB.

Métricas mínimas:
- requests_total
- errors_total
- timeouts_total
- latency_ms

Incluye:
- Inserción de eventos crudos en admin.metrics_events
- Rollup diario a admin.metrics_daily
- Compactación automática de eventos antiguos
"""

from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Literal
from pymongo import MongoClient, UpdateOne
from pymongo.collection import Collection
import time
import threading


# Tipos de outcome posibles
OutcomeType = Literal["ok", "error", "timeout", "validation_error"]


class MetricsEvent:
    """Representa un evento de métricas."""
    
    def __init__(
        self,
        cliente: str,
        route: str,
        http_status: int,
        outcome: OutcomeType,
        latency_ms: float,
        kind: str = "emision",
        extra: Optional[Dict[str, Any]] = None
    ):
        self.ts = datetime.utcnow()
        self.cliente = cliente
        self.route = route
        self.http_status = http_status
        self.outcome = outcome
        self.latency_ms = latency_ms
        self.kind = kind
        self.extra = extra or {}
    
    def to_dict(self) -> Dict[str, Any]:
        """Convierte el evento a diccionario para inserción en MongoDB."""
        return {
            "ts": self.ts,
            "cliente": self.cliente,
            "route": self.route,
            "http_status": self.http_status,
            "outcome": self.outcome,
            "latency_ms": self.latency_ms,
            "kind": self.kind,
            "extra": self.extra
        }


class MetricsRecorder:
    """
    Registrador de métricas en MongoDB.
    
    Diseñado para ser usado como context manager para medir latencia automáticamente.
    """
    
    def __init__(
        self,
        conn_mongo: MongoClient,
        cliente: str,
        route: str,
        kind: str = "emision"
    ):
        self.conn_mongo = conn_mongo
        self.cliente = cliente
        self.route = route
        self.kind = kind
        self.start_time: Optional[float] = None
        self.extra: Dict[str, Any] = {}
        self._http_status = 200
        self._outcome: OutcomeType = "ok"
    
    def __enter__(self):
        """Inicia el timer al entrar al context."""
        self.start_time = time.perf_counter()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Registra el evento al salir del context."""
        latency_ms = (time.perf_counter() - self.start_time) * 1000
        
        # Si hubo excepción, marcar como error
        if exc_type is not None:
            self._outcome = "error"
            self._http_status = 500
            self.extra["exception"] = str(exc_val)
        
        # Registrar el evento
        event = MetricsEvent(
            cliente=self.cliente,
            route=self.route,
            http_status=self._http_status,
            outcome=self._outcome,
            latency_ms=latency_ms,
            kind=self.kind,
            extra=self.extra
        )
        
        try:
            record_event(self.conn_mongo, event)
        except Exception:
            # No fallar si no se pueden guardar métricas
            pass
        
        # No suprimir excepciones
        return False
    
    def set_status(self, http_status: int, outcome: OutcomeType):
        """Establece el status y outcome del request."""
        self._http_status = http_status
        self._outcome = outcome
    
    def add_extra(self, key: str, value: Any):
        """Agrega información extra al evento."""
        self.extra[key] = value


def get_metrics_events_collection(conn_mongo: MongoClient) -> Collection:
    """Obtiene la colección de eventos de métricas."""
    return conn_mongo["admin"]["metrics_events"]


def get_metrics_daily_collection(conn_mongo: MongoClient) -> Collection:
    """Obtiene la colección de métricas diarias."""
    return conn_mongo["admin"]["metrics_daily"]


def record_event(conn_mongo: MongoClient, event: MetricsEvent) -> None:
    """
    Inserta un evento de métricas en la colección.
    
    Args:
        conn_mongo: Conexión a MongoDB
        event: Evento a insertar
    """
    collection = get_metrics_events_collection(conn_mongo)
    collection.insert_one(event.to_dict())


def record_simple_event(
    conn_mongo: MongoClient,
    cliente: str,
    route: str,
    http_status: int,
    outcome: OutcomeType,
    latency_ms: float,
    kind: str = "emision",
    extra: Optional[Dict[str, Any]] = None
) -> None:
    """
    Registra un evento simple de métricas.
    
    Args:
        conn_mongo: Conexión a MongoDB
        cliente: Nombre del cliente
        route: Ruta del endpoint
        http_status: Código HTTP de respuesta
        outcome: Resultado (ok, error, timeout, validation_error)
        latency_ms: Latencia en milisegundos
        kind: Tipo de operación (emision, cancelacion, batch)
        extra: Información adicional
    """
    event = MetricsEvent(
        cliente=cliente,
        route=route,
        http_status=http_status,
        outcome=outcome,
        latency_ms=latency_ms,
        kind=kind,
        extra=extra
    )
    record_event(conn_mongo, event)


def rollup_day(conn_mongo: MongoClient, day: Optional[str] = None) -> Dict[str, int]:
    """
    Realiza el rollup de métricas del día especificado.
    
    Agrega todos los eventos del día en documentos resumen en metrics_daily.
    
    Args:
        conn_mongo: Conexión a MongoDB
        day: Día en formato YYYY-MM-DD (default: ayer)
        
    Returns:
        dict con estadísticas del rollup (events_processed, documents_created)
    """
    if day is None:
        yesterday = datetime.utcnow() - timedelta(days=1)
        day = yesterday.strftime("%Y-%m-%d")
    
    # Calcular rango de fechas
    day_start = datetime.strptime(day, "%Y-%m-%d")
    day_end = day_start + timedelta(days=1)
    
    events_collection = get_metrics_events_collection(conn_mongo)
    daily_collection = get_metrics_daily_collection(conn_mongo)
    
    # Pipeline de agregación
    pipeline = [
        {
            "$match": {
                "ts": {"$gte": day_start, "$lt": day_end}
            }
        },
        {
            "$group": {
                "_id": {
                    "cliente": "$cliente",
                    "route": "$route"
                },
                "requests_total": {"$sum": 1},
                "errors_total": {
                    "$sum": {"$cond": [{"$eq": ["$outcome", "error"]}, 1, 0]}
                },
                "timeouts_total": {
                    "$sum": {"$cond": [{"$eq": ["$outcome", "timeout"]}, 1, 0]}
                },
                "latency_ms_sum": {"$sum": "$latency_ms"},
                "latency_ms_count": {"$sum": 1},
                "latency_ms_min": {"$min": "$latency_ms"},
                "latency_ms_max": {"$max": "$latency_ms"}
            }
        }
    ]
    
    results = list(events_collection.aggregate(pipeline))
    
    # Insertar/actualizar documentos diarios
    operations = []
    for result in results:
        doc = {
            "day": day,
            "cliente": result["_id"]["cliente"],
            "route": result["_id"]["route"],
            "requests_total": result["requests_total"],
            "errors_total": result["errors_total"],
            "timeouts_total": result["timeouts_total"],
            "latency_ms_sum": result["latency_ms_sum"],
            "latency_ms_count": result["latency_ms_count"],
            "latency_ms_min": result["latency_ms_min"],
            "latency_ms_max": result["latency_ms_max"]
        }
        
        operations.append(
            UpdateOne(
                {
                    "day": day,
                    "cliente": result["_id"]["cliente"],
                    "route": result["_id"]["route"]
                },
                {"$set": doc},
                upsert=True
            )
        )
    
    if operations:
        daily_collection.bulk_write(operations)
    
    return {
        "events_processed": sum(r["requests_total"] for r in results),
        "documents_created": len(results),
        "day": day
    }


def cleanup_old_events(
    conn_mongo: MongoClient,
    older_than_days: int = 7
) -> int:
    """
    Elimina eventos de métricas más antiguos que el número de días especificado.
    
    Args:
        conn_mongo: Conexión a MongoDB
        older_than_days: Eliminar eventos más antiguos que este número de días
        
    Returns:
        Número de eventos eliminados
    """
    cutoff = datetime.utcnow() - timedelta(days=older_than_days)
    
    collection = get_metrics_events_collection(conn_mongo)
    result = collection.delete_many({"ts": {"$lt": cutoff}})
    
    return result.deleted_count


def create_metrics_indexes(conn_mongo: MongoClient) -> None:
    """
    Crea índices necesarios para las colecciones de métricas.
    
    Debe ejecutarse una vez al inicio de la aplicación.
    """
    events_collection = get_metrics_events_collection(conn_mongo)
    daily_collection = get_metrics_daily_collection(conn_mongo)
    
    # Índice para búsqueda por fecha (y TTL opcional)
    events_collection.create_index("ts", expireAfterSeconds=604800)  # 7 días TTL
    
    # Índice compuesto para agregaciones
    events_collection.create_index([("cliente", 1), ("ts", -1)])
    
    # Índice único para documentos diarios
    daily_collection.create_index(
        [("day", 1), ("cliente", 1), ("route", 1)],
        unique=True
    )


class DailyMetricsJob:
    """
    Job diario para rollup y limpieza de métricas.
    
    Se ejecuta en un hilo separado.
    """
    
    def __init__(self, conn_mongo: MongoClient, run_hour: int = 2):
        """
        Inicializa el job diario.
        
        Args:
            conn_mongo: Conexión a MongoDB
            run_hour: Hora UTC a la que ejecutar el job (default: 2 AM)
        """
        self.conn_mongo = conn_mongo
        self.run_hour = run_hour
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
    
    def start(self) -> None:
        """Inicia el job en un hilo separado."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
    
    def stop(self) -> None:
        """Detiene el job."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
    
    def _run(self) -> None:
        """Loop principal del job."""
        while not self._stop_event.is_set():
            now = datetime.utcnow()
            
            # Calcular próxima ejecución
            next_run = now.replace(hour=self.run_hour, minute=0, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)
            
            # Esperar hasta la próxima ejecución
            wait_seconds = (next_run - now).total_seconds()
            if self._stop_event.wait(timeout=wait_seconds):
                break  # Stop requested
            
            # Ejecutar rollup y limpieza
            try:
                rollup_day(self.conn_mongo)
                cleanup_old_events(self.conn_mongo)
            except Exception:
                pass  # Log error pero continuar
    
    def run_now(self) -> Dict[str, Any]:
        """Ejecuta el rollup y limpieza inmediatamente."""
        rollup_result = rollup_day(self.conn_mongo)
        deleted_count = cleanup_old_events(self.conn_mongo)
        
        return {
            "rollup": rollup_result,
            "events_deleted": deleted_count
        }
