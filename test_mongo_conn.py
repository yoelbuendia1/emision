import os
import sys
from dotenv import load_dotenv
from pymongo.errors import ServerSelectionTimeoutError, ConnectionFailure
from utils.util_dependencies import get_resilient_mongo_client

# Cargar variables de entorno desde el archivo .env
load_dotenv()

def test_mongodb_connection():
    """
    Prueba la conexión a MongoDB y verifica si se conecta al nodo Primario.
    """
    mongo_uri = os.getenv("MONGODB_URI")
    
    if not mongo_uri:
        print("ERROR: La variable de entorno MONGODB_URI no está configurada o está vacía.")
        sys.exit(1)
    
    print(f"\nProbando conexión con get_resilient_mongo_client()...")
    print(f"URI original (ofuscada): {mongo_uri[:30]}...")

    try:
        # Intentamos obtener el cliente buscando el nodo Primario
        client = get_resilient_mongo_client(mongo_uri, timeout_ms=3000)
        
        # Consultar el estado hello del nodo conectado
        status = client.admin.command('hello')
        is_primary = status.get("isWritablePrimary", status.get("ismaster", False))
        host_conectado = status.get("me", "Desconocido")
        
        print(f"\n¡Conexión Exitosa!")
        print(f"Host conectado: {host_conectado}")
        print(f"¿Es nodo Primario (Writable)?: {is_primary}")
        print(f"Versión de MongoDB: {client.server_info().get('version')}")
        
        client.close()
        
        if not is_primary:
            print("\nADVERTENCIA: La conexión fue exitosa pero se realizó a un nodo SECUNDARIO (Solo Lectura).")
            print("Las operaciones de escritura fallarán en este nodo.")
        
    except Exception as e:
        print(f"ERROR: Fallo de conexión resiliente a MongoDB: {e}")
        sys.exit(1)

if __name__ == "__main__":
    test_mongodb_connection()
