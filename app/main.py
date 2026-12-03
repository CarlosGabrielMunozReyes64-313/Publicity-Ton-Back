from fastapi import FastAPI

from app.routers import items

app = FastAPI(
    title="Publicity-Ton",
    description="API del proyecto Publicity-Ton",
    version="0.1.0",
)

app.include_router(items.router)


@app.get("/")
def inicio():
    return {"mensaje": "¡Bienvenido a Publicity-Ton!"}
