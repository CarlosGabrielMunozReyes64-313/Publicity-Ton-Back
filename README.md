# Publicity-Ton

API hecha con FastAPI.

## Cómo ejecutarlo

```bash
cd Publicity-Ton
python -m venv venv
# Windows:   venv\Scripts\activate
# Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
fastapi dev app/main.py
```

- API: http://127.0.0.1:8000
- Documentación interactiva: http://127.0.0.1:8000/docs

## Estructura

```
Publicity-Ton/
├── app/
│   ├── main.py          # crea la app e incluye los routers
│   ├── routers/
│   │   └── items.py     # endpoints /items
│   └── schemas/
│       └── item.py      # modelos Pydantic
├── requirements.txt
└── README.md
```
# Publicity-Ton-Back
