from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from decimal import Decimal

router = APIRouter(
    prefix="/orders",
    tags=["orders"]
)


class QuoteItem(BaseModel):
    unit_price: Decimal
    quantity: int


class QuoteRequest(BaseModel):
    items: list[QuoteItem]


class QuoteResponse(BaseModel):
    total_price: Decimal


@router.post("/quote", response_model=QuoteResponse)
async def quote(request: QuoteRequest):
    total = Decimal('0')
    for item in request.items:
        if item.quantity < 0 or item.unit_price < 0:
            raise HTTPException(status_code=400, detail="Quantity and unit price must be non-negative.")
        total += item.unit_price * item.quantity
    return QuoteResponse(total_price=total)