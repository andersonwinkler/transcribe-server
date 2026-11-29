"""Bearer token authentication dependency for transcribe-server.

This module provides a FastAPI dependency that:
- Extracts Bearer token from Authorization header
- Validates token against config keys via hmac.compare_digest
- Returns the key label on success
- Returns 401 JSON error on failure

Empty-string tokens in config are disabled and never authenticate.
"""

from __future__ import annotations

import hmac
from collections.abc import Sequence
from typing import Any, Callable

from fastapi import Depends, HTTPException, Request, status
from pydantic import BaseModel

from .config import AuthKey


class AuthResult(BaseModel):
    """The result of successful authentication.

    Contains the label of the matched API key for provenance tracking.
    """
    label: str


def make_auth_dependency(keys: Sequence[AuthKey]) -> Callable[[Request], Any]:
    """Create a FastAPI dependency for Bearer token authentication.

    Args:
        keys: Sequence of AuthKey instances from config.auth.keys.

    Returns:
        A dependency function that can be used in endpoint signatures.
        On success, returns AuthResult with the key label.
        On failure, raises HTTPException with 401 status and JSON error body.

    Note:
        - Empty tokens in keys are treated as disabled and never match.
        - The dependency stores the key label on request.state.key_label
          for later provenance use (e.g., job creation).
    """
    # Precompute a lookup dict for efficient token matching
    # Only include keys with non-empty tokens
    valid_keys = {key.token: key.label for key in keys if key.token}

    def auth_dependency(request: Request) -> AuthResult:
        """Extract and validate Bearer token from Authorization header.

        Args:
            request: FastAPI Request with Authorization header.

        Returns:
            AuthResult containing the matched key's label.

        Raises:
            HTTPException: 401 with JSON error if:
                - Header is missing
                - Header format is invalid (not 'Bearer <token>')
                - Token doesn't match any key
        """
        auth_header = request.headers.get("Authorization")

        if not auth_header:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": {
                        "code": "auth.invalid_key",
                        "message": "Missing Authorization header",
                        "detail": None,
                    }
                },
            )

        # Validate header format: must be "Bearer <token>"
        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": {
                        "code": "auth.invalid_key",
                        "message": "Invalid Authorization header format",
                        "detail": "Expected 'Bearer <token>'",
                    }
                },
            )

        token = parts[1]

        # Check for empty token
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": {
                        "code": "auth.invalid_key",
                        "message": "Empty token in Authorization header",
                        "detail": None,
                    }
                },
            )

        # Verify token against valid keys using timing-attack-safe comparison
        matched_label = None
        for key_token, key_label in valid_keys.items():
            if hmac.compare_digest(key_token, token):
                matched_label = key_label
                break

        if matched_label is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "error": {
                        "code": "auth.invalid_key",
                        "message": "Invalid or expired API key",
                        "detail": None,
                    }
                },
            )

        # Store label on request.state for later provenance use
        request.state.key_label = matched_label

        return AuthResult(label=matched_label)

    return auth_dependency
