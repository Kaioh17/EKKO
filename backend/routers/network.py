"""IPv6 health for the Home banner and the Re-check button (backend/netcheck.py)."""

from fastapi import APIRouter

from backend import netcheck

router = APIRouter(prefix="/api/network", tags=["network"])


@router.get("")
def status() -> dict:
    return netcheck.status()


@router.post("/check")
def recheck() -> dict:
    netcheck.check()
    return netcheck.status()
