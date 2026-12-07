"""
jwt_validator.py - Validación de tokens JWT OAuth2 M2M.

Este módulo implementa la validación local de tokens JWT para autenticación
de servicios (Machine-to-Machine). El token se valida verificando:
- Firma (usando JWT_SECRET_KEY compartido con auth-gateway)
- Expiración
- Tipo de token (debe ser "service_token")

Uso:
    from utils.jwt_validator import validate_service_token

    @router.post("/endpoint")
    async def my_endpoint(token_payload: dict = Depends(validate_service_token)):
        client_id = token_payload.get("client_id")
        # ...
"""

import os
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials


# Esquema de seguridad Bearer
security = HTTPBearer(auto_error=False)

# Secret key para validar JWT (debe ser el mismo que usa auth-gateway)
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "")


def validate_service_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """
    Dependency de FastAPI para validar tokens JWT de servicios.
    
    Valida:
    - Presencia del header Authorization: Bearer <token>
    - Firma del JWT usando JWT_SECRET_KEY
    - Que el token no haya expirado
    - Que el tipo de token sea "service_token"
    
    Returns:
        dict: Payload del token con información del servicio cliente
        
    Raises:
        HTTPException 401: Si el token es inválido, expirado o ausente
    """
    # Verificar que se proporcionó el token
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticación requerido",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    token = credentials.credentials
    
    # Verificar que JWT_SECRET_KEY esté configurado
    if not JWT_SECRET_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Configuración de autenticación incompleta (JWT_SECRET_KEY no configurado)",
        )
    
    try:
        # Decodificar y validar el JWT
        payload = jwt.decode(
            token,
            JWT_SECRET_KEY,
            algorithms=["HS256"],
        )
        
        # Verificar que sea un service token
        if payload.get("type") != "service_token":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token no es de tipo service_token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        return payload
        
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expirado",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )
