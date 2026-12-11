# rifa-posada

Sistema web de la rifa de la Posada (uso interno de Mr Lucky). Complementa a **CheckInApp**, la app móvil que registra la asistencia y asigna el boleto.

Un solo archivo (`app.py`), Python 3.6+ con biblioteca estándar y SQLite. La única dependencia, `segno` (QR, licencia BSD), viene incluida en `vendor/`. No requiere instalar nada.

## Flujo

1. **Registro (app móvil):** al llegar, cada empleado escanea su credencial y recibe un número de boleto. La app exporta «Participantes con boleto (.csv)».
2. **Carga (panel `/admin`):** se sube ese CSV (manual, cuantas veces haga falta; no duplica) y la lista de premios.
3. **Entrega de boletos:** el organizador abre la fase «boletos». Los empleados escanean el QR de la pantalla (`/qr`), capturan su nómina, confirman su nombre y reciben su boleto.
4. **Revelado:** el organizador abre «revelado». El servidor sortea al azar los premios entre todos los participantes registrados, hayan reclamado su boleto o no (una sola vez). Los empleados vuelven a escanear el mismo QR y rascan su boleto en el celular. Para quienes no tienen celular o señal, la pantalla `/sorteo` se proyecta y muestra los ganadores: aparecen solos al rascar en el celular, o los revela el organizador desde el panel (1, 5 o todos).

## Diseño

Sigue la imagen de mrlucky.com.mx (azul `#003ca6`, rojo `#db0632`, amarillo `#ffd52f`, tipografías Roboto y Pacifico, botones redondeados, logotipo) con tema navideño: luces, nieve, boleto dorado y confeti al ganar. Respeta `prefers-reduced-motion`.

Todo se sirve desde `static/` (logotipos, `roboto.woff2` —Apache 2.0— y `pacifico.woff2` —SIL OFL—); no depende de Google ni de ningún CDN. Los logotipos son de Mr Lucky.

## Rutas

| Ruta | Uso |
|---|---|
| `/` | Página pública del empleado |
| `/static/*` | Logotipos y fuentes (lista fija de archivos) |
| `/qr` | Pantalla con el QR para proyectar (se actualiza según la fase) |
| `/sorteo` | Pantalla de resultados para proyectar. Solo muestra ganadores en fase «revelado» y ya revelados (rascados en celular o revelados desde el panel) |
| `/api/sorteo` | Datos de esa pantalla (público; incluye nombre completo de los ganadores visibles) |
| `/admin` | Panel de administración (contraseña) |

## Formato del CSV de participantes

Columnas: `nomina,nombre,departamento,boleto,hora_registro`. Obligatorias: `nomina` y `nombre`.
Si un boleto ya está asignado a otra nómina, el servidor asigna el siguiente disponible; el número que vale es el de la web.

## Premios

Un premio por línea. Para repetir: `5x Tarjeta de regalo`. Cada empleado recibe como máximo un premio. Si hay menos participantes registrados que premios, el resto queda sin asignar.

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

## Publicación detrás de Apache (puerto compartido)

Si el servidor ya expone Apache hacia internet (por ejemplo el puerto 81), la rifa se puede publicar bajo `/rifa/` sin abrir otro puerto ni cambiar la configuración de Apache. Requiere PHP en Apache.

```bash
sudo mkdir -p /var/www/html/rifa
sudo install -m 644 apache/index.php /var/www/html/rifa/index.php
```

`apache/index.php` reenvía `/rifa/index.php/...` al servicio local (`127.0.0.1:8085`). La URL pública queda como `http://IP-PUBLICA:81/rifa/index.php/`; escríbela en el panel («URL que lleva el QR»). Para quitarla: `sudo rm -r /var/www/html/rifa`.

La aplicación toma la ruta base del encabezado `X-Rifa-Base` (solo si la petición viene de 127.0.0.1) y usa direcciones relativas, por lo que funciona igual directo o detrás del reenvío.

## Seguridad y datos

- Los datos de empleados (nómina, nombre, departamento) son de uso interno: aloja el servicio solo en un servidor de la empresa.
- Los teléfonos deben poder alcanzar la URL del QR (misma red Wi-Fi o una dirección publicada por TI).
- La nómina es la única credencial del empleado. La página pública muestra el nombre **enmascarado** (2 primeras letras de cada palabra, p. ej. «GO*** JA*** AL***») para que se reconozca sin exponer el nombre completo.
- El inicio de sesión del panel se bloquea 10 minutos tras 5 intentos fallidos por IP (30 en total entre todas las IP).
- Es HTTP sin cifrar; publícala solo durante el evento y retira el acceso al terminar.
- `rifa.db`, `admin.txt` y los registros están en `.gitignore`. No subas credenciales ni datos de empleados.
