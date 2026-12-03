from fastapi import APIRouter, HTTPException

from app.schemas.item import Item

router = APIRouter(prefix="/items", tags=["items"])

# "Base de datos" en memoria (se borra al reiniciar el servidor)
items_db: list[Item] = []


@router.get("/")
def listar_items():
    return items_db


@router.get("/{item_id}")
def leer_item(item_id: int):
    if item_id < 0 or item_id >= len(items_db):
        raise HTTPException(status_code=404, detail="Item no encontrado")
    return items_db[item_id]


@router.post("/", status_code=201)
def crear_item(item: Item):
    items_db.append(item)
    return {"id": len(items_db) - 1, "item": item}
