# telegram-instagram-story-generator

Servicio en Python que vigila un grupo de Telegram, detecta mensajes de
ofertas con un descuento **>= 50%** y genera automáticamente una imagen
PNG de **1080x1920** (formato historia de Instagram) por cada oferta
válida en la carpeta `output/`.

**Este proyecto NO publica nada en Instagram.** Solo genera las imágenes
listas para que las subas tú manualmente o con otra herramienta de tu
elección.

## Componentes

| Fichero              | Función                                                                 |
|----------------------|--------------------------------------------------------------------------|
| `config.yaml`         | Configuración: credenciales, horarios, filtros y estilo de las imágenes |
| `bot.py`              | Cliente de Telegram: obtiene solo los mensajes nuevos desde la última ejecución |
| `filter_offers.py`    | Detecta el % de descuento en cada mensaje y filtra las ofertas válidas   |
| `renderer.py`         | Renderiza cada oferta como PNG 1080x1920 con Pillow                     |
| `scheduler.py`        | Punto de entrada: programa la ejecución a las 12:00 y 18:00 locales      |
| `output/`             | Carpeta donde se guardan las imágenes PNG generadas                     |
| `state.json`          | (se crea solo) guarda el último mensaje procesado, para no duplicar     |

## Instalación

1. Clona/descarga el proyecto y entra en la carpeta:

   ```bash
   cd telegram-instagram-story-generator
   ```

2. Crea un entorno virtual e instala las dependencias:

   ```bash
   python3 -m venv venv
   source venv/bin/activate   # En Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```

   Dependencias usadas: `python-telegram-bot`, `Pillow`, `APScheduler`, `PyYAML`.

## Crear y configurar el bot de Telegram

1. Habla con **[@BotFather](https://t.me/BotFather)** en Telegram y crea un
   bot con `/newbot`. Copia el token que te da (algo como
   `123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`).
2. Añade el bot al grupo de Telegram que quieres monitorizar.
3. **Importante**: por defecto los bots de Telegram tienen activado el
   "modo privacidad", que les impide leer los mensajes normales de un
   grupo (solo ven comandos dirigidos a ellos). Para que el bot pueda leer
   todos los mensajes del grupo, tienes dos opciones:
   - Desactivar el modo privacidad: en BotFather, `/setprivacy` → elige tu
     bot → `Disable`. **Debes volver a añadir el bot al grupo después de
     cambiar esto** para que el cambio surta efecto.
   - O bien, hacer que el bot sea **administrador** del grupo (los admins
     siempre ven todos los mensajes, independientemente del modo privacidad).
4. Obtén el `telegram_group_id`. `telegram_group_id` acepta tres formatos, usa el que te resulte más cómodo:
   - **Enlace público del grupo**, si tiene uno: `"https://t.me/superchollazosysorteos"`.
   - **@usuario público**: `"@superchollazosysorteos"`.
   - **ID numérico** (funciona también con grupos privados sin usuario público): envía cualquier mensaje al grupo y reenvíalo a **[@userinfobot](https://t.me/userinfobot)**, o añade temporalmente **[@RawDataBot](https://t.me/RawDataBot)** al grupo y mira el campo `"chat":{"id": ...}` del mensaje que te envía. Normalmente es un número negativo, p. ej. `-1001234567890`.

5. Edita `config.yaml`:

   ```yaml
   telegram_bot_token: "123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
   telegram_group_id: "https://t.me/superchollazosysorteos"
   ```

### Limitación del API de bots de Telegram

Los bots **no pueden leer el historial** de mensajes anteriores a que
empezaran a recibir actualizaciones del grupo (no hay forma de "descargar"
mensajes antiguos vía Bot API). `bot.py` usa `get_updates` con un
`offset` calculado a partir del último `update_id` procesado (guardado en
`state.json`), así que:

- La primera vez que ejecutes el servicio, solo verá los mensajes que
  Telegram tenga en cola para el bot (normalmente hasta 24h).
- A partir de ahí, cada ejecución procesa **únicamente** los mensajes
  llegados desde la ejecución anterior, sin duplicados.

## Configuración adicional (`config.yaml`)

```yaml
schedule:
  timezone: "Europe/Madrid"   # zona horaria local
  hours:
    - "12:00"
    - "18:00"

filters:
  min_discount_percent: 50    # descuento mínimo para considerar la oferta válida

render:
  output_dir: "output"
  width: 1080
  height: 1920
  margin: 55
  topbar_height: 130
  bottombar_height: 110
  accent_color: "#E2101C"
  dark_red_color: "#A10C15"
  text_color: "#0D0D0D"
  muted_color: "#8A8A8A"
  card_bg_color: "#FAFAFA"
  brand_initials: "SC"
  brand_name: "SUPERCHOLLAZOS"
  brand_name_accent: "& SORTEOS"
  font_bold_path: "assets/fonts/Outfit-Bold.ttf"     # ver "Fuentes" abajo
  font_regular_path: "assets/fonts/Outfit-Regular.ttf"
```

- Cambia `min_discount_percent` si quieres un umbral distinto al 50%.
- Cambia `accent_color`, `brand_initials`, `brand_name` y `brand_name_accent`
  si quieres adaptar el diseño a otra marca/grupo.

### Fuentes (Outfit)

El diseño usa la fuente **Outfit** (Bold y Regular). No se distribuye con
el proyecto por licencia; descárgala gratis desde
[fonts.google.com/specimen/Outfit](https://fonts.google.com/specimen/Outfit),
copia `Outfit-Bold.ttf` y `Outfit-Regular.ttf` a `assets/fonts/`, y listo —
`config.yaml` ya apunta a esas rutas.

Si no añades esos ficheros, el renderer no falla: cae automáticamente a
una fuente del sistema visualmente próxima (Avenir Next en macOS). El
resultado se parecerá al diseño pero no será pixel-perfect hasta que
añadas la Outfit real.

### Diseño de las imágenes generadas

Cada PNG sigue la plantilla "Superchollazos & Sorteos": barra superior
negra con el círculo de iniciales y el nombre de la marca, badge de
descuento rojo rotado, precio final grande en negro, precio original
tachado en gris justo debajo, código de cupón opcional (si el mensaje lo
incluye), título del producto en negrita con una barra roja lateral, la
foto del producto recortada (sin bordes blancos sobrantes) dentro de una
tarjeta redondeada, y barra inferior roja con la marca centrada.

El título se extrae literalmente del texto del mensaje de Telegram (la
primera línea que no sea metadato de descuento/precio/enlace) — no se
reescribe con IA para sonar "más vendedor". Si quieres esa reescritura
automática de copy, es una funcionalidad aparte que requeriría integrar
una llamada a un modelo de lenguaje en el pipeline.

## Formato de los mensajes detectados como oferta

`filter_offers.py` busca un porcentaje de descuento en el texto o el
"caption" del mensaje, con patrones como:

```
🔥 Zapatillas XYZ -50% ahora 29,99€ (antes 59,99€)
Auriculares ABC 60% dto! 19€
```

Si detecta un `%` >= al umbral configurado, lo trata como oferta válida.
Además intenta extraer el precio original y el precio final si aparecen
en el texto (formatos con `€`, `$`, `EUR`, `USD`).

## Uso

### Ejecución normal (modo servicio)

Deja el proceso corriendo; se ejecutará automáticamente a las horas
configuradas (por defecto 12:00 y 18:00, hora de `schedule.timezone`):

```bash
python scheduler.py
```

Verás logs como:

```
2026-08-07 12:00:00 [INFO] scheduler: Consultando mensajes nuevos del grupo -1001234567890...
2026-08-07 12:00:01 [INFO] scheduler: Mensajes nuevos recibidos: 8
2026-08-07 12:00:01 [INFO] scheduler: Ofertas con descuento >= 50%: 2
2026-08-07 12:00:02 [INFO] renderer: Imagen generada: output/offer_1042_60pct.png
2026-08-07 12:00:02 [INFO] renderer: Imagen generada: output/offer_1043_75pct.png
2026-08-07 12:00:02 [INFO] scheduler: Listo. Recuerda: este servicio NO publica en Instagram, solo genera las imagenes en 'output'.
```

### Ejecutar una pasada inmediata (para probar)

Útil para verificar que todo funciona sin esperar a las 12:00 o 18:00:

```bash
python scheduler.py --run-now
```

Esto ejecuta el pipeline una vez nada más arrancar y después deja el
proceso programado a las horas habituales.

### Ejecutar solo el pipeline, sin dejar el proceso corriendo

```bash
python -c "from scheduler import run_pipeline; run_pipeline()"
```

### Ejecutar en segundo plano (Linux/macOS)

```bash
nohup python scheduler.py > scheduler.log 2>&1 &
```

O, para producción, usa un gestor de procesos como `systemd`, `supervisord`
o `pm2` para mantener `python scheduler.py` siempre activo.

## Resultado

Cada oferta válida genera un PNG en `output/` con el nombre:

```
output/offer_<message_id>_<descuento>pct.png
```

Por ejemplo: `output/offer_1042_60pct.png`.

Las imágenes son de **1080x1920 px** e incluyen: nombre de marca, badge de
descuento, título de la oferta (extraído de la primera línea del mensaje)
y los precios antes/después si se detectaron. Si el mensaje de Telegram
tenía una foto adjunta, se usa como imagen de fondo del producto.

## Preguntas frecuentes

**¿Publica algo en Instagram automáticamente?**
No. Este proyecto se detiene después de generar los PNG en `output/`. La
publicación en Instagram queda fuera de alcance a propósito.

**¿Qué pasa si no hay ofertas nuevas en una ejecución?**
El pipeline simplemente registra en el log que no hay ofertas que cumplan
el filtro y termina sin generar nada.

**¿Puedo cambiar el umbral del 50%?**
Sí, edita `filters.min_discount_percent` en `config.yaml`.
