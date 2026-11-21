# imapshift — Migrador masivo de cuentas IMAP

**Idioma:** [English](README.md) | Español

Aplicación CLI en Python 3.11+ para automatizar migraciones paralelas de cuentas de correo IMAP a IMAP en servidores Linux utilizando `imapsync`.

## Características principales

- **Configuración única en `config.yaml`**: indexada directamente por dirección de correo bajo `accounts`, almacenando credenciales y servidores en un solo archivo (sin `.env`, sin CSV, sin TOML y sin listas complejas).
- **Seguridad por defecto**:
  - Las contraseñas en `config.yaml` se encapsulan con `SecretStr` de Pydantic y se ocultan en consola y logs del wrapper.
  - Uso de archivos temporales `--passfile1` y `--passfile2` con permisos `0600`, sobrescritos y eliminados incluso tras errores o `Ctrl+C`.
  - Nunca se usa `shell=True` ni se pasan contraseñas como argumentos de proceso.
  - Validación estricta de certificados TLS (`SSL_verify_mode=1`) y puerto `993` con SSL/TLS activados por defecto.
  - Nunca borra correos del servidor de origen.
  - La migración real nunca se inicia accidentalmente sin `--real` explícito.
- **Migración completa e idempotente**: migra todos los mensajes, carpetas, fechas originales (`--syncinternaldates`), flags de leído/no leído, mensajes marcados y carpetas especiales (`--automap`), y puede repetirse sin duplicar correos (`--useuid`).
- **Ejecución paralela y observable**: workers configurables, logs independientes por cuenta, reintentos controlados ante fallos temporales, manejo limpio de `Ctrl+C` y registro persistente para reintentar cuentas fallidas con `retry`.

---

## Requisitos en Linux

1. **Python 3.11 o superior**
2. **Docker** (`gilleslamiral/imapsync`, recomendado — sin dependencias Perl) **o el binario `imapsync` local** en el `PATH`

### Opción A: Docker (Recomendado — cero dependencias en el host)

Con Docker instalado (`backend: auto` usa Docker automáticamente si no hay `imapsync` local, o configura `backend: docker`):

```bash
docker pull gilleslamiral/imapsync
```

`imapshift` ejecuta `gilleslamiral/imapsync` con `--rm --init --network host`, montando en solo lectura (`:ro`) únicamente el directorio temporal `0700` de passfiles y `logs/` con tu mismo UID/GID, y elimina el contenedor limpiamente ante `Ctrl+C`.

### Opción B: Instalación local de `imapsync`

- **RHEL / AlmaLinux / Rocky / Fedora** (con repositorio EPEL habilitado en derivados de RHEL):
  ```bash
  sudo dnf install -y epel-release
  sudo dnf install -y imapsync
  ```
- **Debian / Ubuntu** (`imapsync` ya no viene empaquetado en los repositorios `apt` modernos de Ubuntu/Debian; instala sus dependencias Perl y el repositorio oficial):
  ```bash
  sudo apt update
  sudo apt install -y \
    libauthen-ntlm-perl libclass-load-perl libcrypt-openssl-rsa-perl \
    libdata-uniqid-perl libdigest-hmac-perl libdist-checkconflicts-perl \
    libencode-imaputf7-perl libfile-copy-recursive-perl libfile-tail-perl \
    libio-compress-perl libio-socket-inet6-perl libio-socket-ssl-perl \
    libio-tee-perl libjson-webtoken-perl libmail-imapclient-perl \
    libmodule-scandeps-perl libnet-dbus-perl libnet-dns-perl \
    libnet-ssleay-perl libproc-processtable-perl libreadonly-perl \
    libregexp-common-perl libsys-meminfo-perl libterm-readkey-perl \
    libunicode-string-perl liburi-perl make git wget

  git clone https://github.com/imapsync/imapsync.git /tmp/imapsync
  sudo make -C /tmp/imapsync install
  rm -rf /tmp/imapsync
  ```

Comprueba que `docker image inspect gilleslamiral/imapsync` o `imapsync --version` responde correctamente.

---

## Instalación del proyecto

Clona o copia el repositorio en el servidor Linux y crea un entorno virtual:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

También puedes instalar el paquete en modo editable para disponer del comando `imapshift`:

```bash
pip install -e .
```

---

## Configuración (`config.yaml`)

1. Copia la plantilla y restringe los permisos del archivo, ya que `config.yaml` almacena las contraseñas:

```bash
cp config.yaml.example config.yaml
chmod 600 config.yaml
```

> Nunca subas `config.yaml` con contraseñas reales al control de versiones (`.gitignore` ya lo ignora por defecto).

2. Edita `config.yaml` definiendo cada cuenta bajo `accounts` usando su dirección de correo como clave principal:

```yaml
settings:
  dry_run: true
  workers: 3
  continue_on_error: true
  automap: true

accounts:
  info@example.com:
    source:
      host: imap.source.example.com
      user: info@example.com
      password: "source-password"

    destination:
      host: imap.dest.example.com
      user: info@example.com
      password: "destination-password"

  sales@example.com:
    source:
      host: imap.other-source.example.org
      port: 993
      user: sales@example.com
      password: "sales-source-password"

    destination:
      host: imap.other-dest.example.org
      port: 993
      user: sales@example.com
      password: "sales-destination-password"
```

### Referencia de configuración

#### Sección `settings`

| Clave | Por defecto | Descripción |
| :--- | :--- | :--- |
| `dry_run` | `true` | Si es `true`, `sync` sin flags ejecuta en modo simulación (`--dry`). |
| `workers` | `3` | Número de cuentas procesadas en paralelo (`1..32`). |
| `continue_on_error` | `true` | Si es `false`, deja de encolar nuevas cuentas tras un fallo definitivo. |
| `automap` | `true` | Activa `imapsync --automap` para mapear carpetas especiales. |
| `backend` | `auto` | Motor de ejecución: `auto` (`imapsync` local o Docker), `local` o `docker`. |
| `docker_image` | `gilleslamiral/imapsync` | Imagen Docker utilizada cuando se ejecuta con el backend `docker`. |
| `connect_timeout` | `10.0` | Tiempo máximo en segundos para el test previo de conexión y login IMAP. |
| `retries` | `2` | Reintentos automáticos ante errores temporales (red/timeouts). |
| `retry_delay` | `5.0` | Segundos iniciales de espera entre reintentos (backoff exponencial). |
| `log_dir` | `logs` | Directorio donde se guarda un log independiente por cuenta. |
| `state_file` | `.imapshift/state.json` | Registro JSON persistente de la última ejecución real para `retry`. |

#### Sección `accounts.<correo>`

| Clave | Por defecto | Descripción |
| :--- | :--- | :--- |
| `active` | `true` | Pon `false` para desactivar temporalmente la migración de esa cuenta. |
| `automap` | *(global)* | Sobrescribe opcionalmente `settings.automap` para esta cuenta. |
| `exclude_folders` | `[]` | Lista opcional de carpetas excluidas mediante `--exclude`. |
| `source` / `destination` | *(obligatorio)* | Configuración independiente de cada servidor IMAP. |

#### Opciones de `source` y `destination`

| Clave | Por defecto | Descripción |
| :--- | :--- | :--- |
| `host` | *(obligatorio)* | Nombre de host o IP del servidor IMAP. |
| `port` | `993` | Puerto IMAP (`1..65535`). |
| `user` | `<correo de la cuenta>` | Usuario de autenticación IMAP. Si se omite, usa el correo clave. |
| `password` | *(obligatorio)* | Contraseña IMAP del extremo (no vacía y en una sola línea). |
| `tls` | `ssl` | Modo de cifrado: `ssl` (IMAPS), `starttls` (STARTTLS) o `none` (sin cifrado). |
| `verify_tls` | `true` | Valida el certificado TLS del servidor (`SSL_verify_mode=1`). |

---

## Uso de la CLI

Todos los comandos aceptan `--config <ruta>` para usar otro archivo YAML:

```bash
# Mostrar cuentas configuradas y su último estado real
python main.py list

# Validar YAML, permisos del archivo y backend imapsync
python main.py check

# Validar configuración Y probar conexión/login IMAP real en las cuentas activas
python main.py check --connect

# Simular todas las migraciones (ejecuta antes el test de conexión)
python main.py sync --dry-run

# Migrar todas las cuentas activas (aborta antes de copiar si alguna falla el test de conexión)
python main.py sync --real

# Omitir puntualmente el test previo de conexión si fuera necesario
python main.py sync --real --skip-connection-test

# Migrar una cuenta concreta
python main.py sync info@example.com --real

# Migrar con 5 procesos simultáneos
python main.py sync --workers 5 --real

# Reintentar únicamente cuentas fallidas o interrumpidas
python main.py retry --real

# Usar otro archivo de configuración YAML
python main.py check --config production.yaml
python main.py sync --config production.yaml --real
```

> **Protección frente a ejecuciones accidentales**: si `settings.dry_run` es `false` y ejecutas `python main.py sync` sin `--real` ni `--dry-run`, `imapshift` rechazará iniciar la migración real y pedirá confirmación explícita con `--real`.

---

## Logs, reintentos, `Ctrl+C` y `retry`

- **Logs independientes**: cada ejecución crea un archivo en `logs/<cuenta>_<timestamp>.log` con la salida de `imapsync` y eventos redactados sin contraseñas.
- **Reintentos controlados**: fallos temporales (timeouts, cortes de socket) se reintentan automáticamente con espera exponencial; los fallos permanentes (errores de autenticación o certificado TLS) fallan de inmediato.
- **Gestión de `Ctrl+C` (`SIGINT`)**: detiene el lanzamiento de nuevas cuentas, envía terminación ordenada a los subprocesos `imapsync` activos, elimina todos los archivos temporales de credenciales y marca las cuentas afectadas como `interrupted` en el archivo de estado.
- **Reanudar y repetir migraciones**:
  - `python main.py retry --real` procesa únicamente cuentas registradas como `failed` o `interrupted` en ejecuciones reales (las simulaciones `--dry-run` nunca sobrescriben este estado).
  - Volver a ejecutar `python main.py sync --real` es seguro e incremental mediante `--useuid`, sin duplicar mensajes ni borrar correos en origen.

---

## Ejecutar pruebas automatizadas

Todas las pruebas simulan las llamadas a `imapsync` sin conectarse a servidores reales:

```bash
pytest -v
```
