from fastapi import FastAPI
from app.quote import router as quote_router  # New import for the quote router

app = FastAPI()

# Include the new quote router with its prefix
app.include_router(quote_router)