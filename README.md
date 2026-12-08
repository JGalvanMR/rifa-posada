# rifa-posada

Sistema web de la rifa de la Posada (uso interno de Mr Lucky). Complementa a **CheckInApp**, la app móvil que registra la asistencia y asigna el boleto.

Un solo archivo (`app.py`), Python 3.6+ con biblioteca estándar y SQLite. La única dependencia, `segno` (QR, licencia BSD), viene incluida en `vendor/`. No requiere instalar nada.

## Flujo

1. **Registro (app móvil):** al llegar, cada empleado escanea su credencial y recibe un número de boleto. La app exporta «Participantes con boleto (.csv)».
2. **Carga (panel `/admin`):** se sube ese CSV (manual, cuantas veces haga falta; no duplica) y la lista de premios.
3. **Entrega de boletos:** el organizador abre la fase «boletos». Los empleados escanean el QR de la pantalla (`/qr`), capturan su nómina, confirman su nombre y reciben su boleto.
4. **Revelado:** el organizador abre «revelado». El servidor sortea al azar los premios entre quienes ya reclamaron su boleto (una sola vez). Los empleados vuelven a escanear el mismo QR y rascan su boleto en pantalla.

## Rutas

| Ruta | Uso |
|---|---|
| `/` | Página pública del empleado |
| `/qr` | Pantalla con el QR para proyectar (se actualiza según la fase) |
| `/admin` | Panel de administración (contraseña) |

## Formato del CSV de participantes

Columnas: `nomina,nombre,departamento,boleto,hora_registro`. Obligatorias: `nomina` y `nombre`.
Si un boleto ya está asignado a otra nómina, el servidor asigna el siguiente disponible; el número que vale es el de la web.

## Premios

Un premio por línea. Para repetir: `5x Tarjeta de regalo`. Cada empleado recibe como máximo un premio. Si hay menos boletos reclamados que premios, el resto queda sin asignar.

## Ejecución

```bash
python3 app.py                       # puerto 8085
RIFA_PORT=9000 RIFA_URL=http://servidor:9000/ python3 app.py
```

- `RIFA_PORT`: puerto (por defecto `8085`).
- `RIFA_URL`: dirección a la que apunta el QR en la primera ejecución; después se cambia desde el panel.
- En el primer arranque se genera `admin.txt` (permiso 600) con la contraseña del panel. Cámbiala editando ese archivo.
- Para dejarla como servicio: ver la sección siguiente.

## Servicio (systemd)

`rifa-posada.service` es la unidad usada en `gabira1` (Ubuntu 18.04). Ajusta `User`, `WorkingDirectory` y `ExecStart` si cambias la ruta.

```bash
sudo cp rifa-posada.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rifa-posada
systemctl status rifa-posada      # estado
journalctl -u rifa-posada         # registros
sudo systemctl restart rifa-posada
```

Se reinicia sola si el proceso se cae y arranca con el servidor. La base de datos (`rifa.db`) queda en la carpeta de la aplicación.

## Seguridad y datos

- Los datos de empleados (nómina, nombre, departamento) son de uso interno: aloja el servicio solo en un servidor de la empresa.
- Los teléfonos deben poder alcanzar la URL del QR (misma red Wi-Fi o una dirección publicada por TI).
- La nómina es la única credencial del empleado; la página muestra el nombre para que confirme su identidad.
- `rifa.db`, `admin.txt` y los registros están en `.gitignore`. No subas credenciales ni datos de empleados.
