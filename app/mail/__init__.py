"""Rutas de envío: correos por sector con pasos y ramas según el botón que pulse cada contacto.

- `models`: buzones (SMTP), rutas (con sus pasos en JSON), inscripciones (un correo = una ruta)
  y eventos (registro de envíos, clics, bajas y rebotes).
- `render`: plantillas sin IA (variables {{sitio}}, {{pais}}…), botones, pie legal y cabeceras de baja.
- `links`: enlaces firmados de los botones.
- `smtp`: envío por cualquier servidor SMTP (Google Workspace, Microsoft 365, Zoho, Mailpit…).
- `engine`: motor continuo que elige a quién escribir (nivel A→B→C, luego antigüedad) según la
  capacidad de los buzones, y aplica las ramas.
- `router`: API del panel (/api/mail/…) y páginas públicas de los botones (/api/mail/r/…).
"""
