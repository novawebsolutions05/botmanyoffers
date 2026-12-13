from flask import Flask, request, jsonify, render_template, redirect, url_for, session, flash
from flask_cors import CORS
from datetime import datetime, timedelta
import resend
import base64
import os
import uuid
import json
import hashlib
import hmac
import threading
import sqlite3
from functools import wraps
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "manyoffers_secret_2026")
CORS(app)

# --- Email (Resend) ---
resend.api_key = os.environ.get("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.environ.get("RESEND_FROM", "noreply@manyoffers.shop")

# --- WooCommerce Secret ---
WC_SECRET = os.environ.get("WC_SECRET", "")

# --- Admin credentials ---
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "manyoffers2026")

# --- Rutas de assets ---
LOGO_PATH     = os.path.join(os.path.dirname(__file__), "Logo-Zippy-Blanco-total.png")
TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "email_cupon.html")

# Pre-cargar logo
try:
    with open(LOGO_PATH, "rb") as f:
        LOGO_B64 = base64.b64encode(f.read()).decode()
    print(f"✅ Logo cargado correctamente")
except Exception as e:
    LOGO_B64 = ""
    print(f"⚠️ No se pudo cargar el logo: {e}")

# =========================
# 🗄️ BASE DE DATOS SQLite
# =========================
DB_PATH = os.path.join(os.path.dirname(__file__), "manyoffers.db")

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()

    # Tabla de establecimientos
    c.execute("""
        CREATE TABLE IF NOT EXISTS establecimientos (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre      TEXT NOT NULL,
            email       TEXT NOT NULL UNIQUE,
            password    TEXT NOT NULL,
            aprobado    INTEGER DEFAULT 0,
            fecha_registro  TEXT NOT NULL,
            fecha_vencimiento TEXT NOT NULL
        )
    """)

    # Tabla de cupones
    c.execute("""
        CREATE TABLE IF NOT EXISTS cupones (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id        TEXT UNIQUE,
            cliente_nombre  TEXT,
            cliente_email   TEXT,
            producto        TEXT,
            codigo          TEXT NOT NULL UNIQUE,
            monto           TEXT,
            fecha           TEXT,
            canjeado        INTEGER DEFAULT 0,
            establecimiento TEXT
        )
    """)

    conn.commit()
    conn.close()
    print("✅ Base de datos inicializada")

init_db()

# =========================
# 🔐 HELPERS AUTH
# =========================
def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "establecimiento_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return decorated

def extraer_establecimiento(producto):
    """Extrae el nombre del establecimiento del nombre del producto.
    Asume formato: 'NombreEstablecimiento-Descripción' o 'NombreEstablecimiento-Descripción-$precio'
    """
    if not producto:
        return "General"
    parte = producto.split("-")[0].strip()
    return parte if parte else "General"

# =========================
# 🔐 Verificar firma WooCommerce
# =========================
def verificar_firma_wc(payload_bytes, signature_header):
    if not WC_SECRET:
        return True
    mac = hmac.new(WC_SECRET.encode("utf-8"), payload_bytes, hashlib.sha256)
    expected_b64 = base64.b64encode(mac.digest()).decode()
    return hmac.compare_digest(expected_b64, signature_header or "")

# =========================
# 🔥 WEBHOOK WOOCOMMERCE
# =========================
@app.route("/webhook", methods=["POST"])
def webhook():
    payload_bytes = request.get_data()
    signature = request.headers.get("X-Wc-Webhook-Signature", "")

    if WC_SECRET and not verificar_firma_wc(payload_bytes, signature):
        print("❌ Firma inválida")
        return jsonify({"status": "error", "message": "Firma inválida"}), 401

    try:
        data = json.loads(payload_bytes) if payload_bytes else {}
    except (json.JSONDecodeError, Exception):
        print("⚠️ Payload no es JSON válido, ignorando")
        return jsonify({"status": "ok", "message": "Ping recibido"}), 200

    print("📩 Webhook WooCommerce recibido:", data.get("id", "sin id"))

    if not data or ("id" not in data and "status" not in data):
        return jsonify({"status": "ok", "message": "Ping recibido"}), 200

    estado = data.get("status", "")
    if estado not in ("completed", "processing"):
        print(f"⏭️ Pedido ignorado, estado: {estado}")
        return jsonify({"status": "ignored"}), 200

    threading.Thread(target=procesar_pedido, args=(data,)).start()
    return jsonify({"status": "ok"}), 200

# =========================
# ⚙️ PROCESAR PEDIDO
# =========================
def procesar_pedido(data):
    try:
        billing    = data.get("billing", {})
        nombre     = f"{billing.get('first_name', '')} {billing.get('last_name', '')}".strip() or "Cliente"
        correo     = billing.get("email", "")
        order_id   = str(data.get("id", ""))

        line_items = data.get("line_items", [])
        productos  = ", ".join([f"{item.get('name', '')} x{item.get('quantity', 1)}" for item in line_items])

        total      = data.get("total", "0")
        fecha_raw  = data.get("date_created", "")
        try:
            fecha = datetime.fromisoformat(fecha_raw.replace("Z", "")).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            fecha = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        print(f"\n🧾 Pedido: {order_id} | {nombre} | {correo} | {productos} | ${total}")

        if not correo:
            print("❌ No hay correo, omitiendo")
            return

        # Generar código único
        codigo_unico  = str(uuid.uuid4())[:8].upper()
        url_qr        = f"https://manyoffers.shop/validar?codigo={codigo_unico}"
        establecimiento = extraer_establecimiento(productos)

        # Guardar en SQLite
        conn = get_db()
        try:
            conn.execute("""
                INSERT OR IGNORE INTO cupones
                (order_id, cliente_nombre, cliente_email, producto, codigo, monto, fecha, canjeado, establecimiento)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """, (order_id, nombre, correo, productos, codigo_unico, total, fecha, establecimiento))
            conn.commit()
        finally:
            conn.close()

        # Enviar email
        send_email_with_qr(
            to_email=correo, nombre=nombre, producto=productos,
            codigo_unico=codigo_unico, monto=total, fecha=fecha, url_qr=url_qr
        )

        print(f"✅ Pedido procesado: {codigo_unico}")

    except Exception as e:
        import traceback
        print("❌ Error procesando pedido:", str(e))
        traceback.print_exc()

# =========================
# 📧 ENVIAR EMAIL CON QR
# =========================
def send_email_with_qr(to_email, nombre, producto, codigo_unico, monto, fecha, url_qr):
    subject       = f"🎉 Tu cupón de Many Offers: {producto}"
    qr_url_publica = f"https://api.qrserver.com/v1/create-qr-code/?size=200x200&data={url_qr}&color=221c5b&bgcolor=ffffff&margin=10"
    logo_url      = "https://manyoffers.shop/wp-content/uploads/2026/08/Logo-escogido-Many-Offers-v.png"

    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_body = f.read()

    html_body = (html_body
        .replace("{{NOMBRE}}", nombre)
        .replace("{{PRODUCTO}}", producto)
        .replace("{{MONTO}}", str(monto))
        .replace("{{FECHA}}", fecha)
        .replace("{{CODIGO}}", codigo_unico)
        .replace("cid:cupon_qr", qr_url_publica)
        .replace("cid:logo_many_offers", logo_url)
    )

    body_text = (
        f"Hola {nombre},\n\n¡Gracias por tu compra en Many Offers!\n\n"
        f"Cupón: {producto}\nCódigo único: {codigo_unico}\nMonto: ${monto}\nFecha: {fecha}\n\n"
        f"Presenta este código en el establecimiento.\nEl equipo de Many Offers — https://manyoffers.shop"
    )

    params = {
        "from": RESEND_FROM_EMAIL, "to": [to_email],
        "subject": subject, "html": html_body, "text": body_text,
    }
    response = resend.Emails.send(params)
    print(f"📧 Email enviado a {to_email} — ID: {response.get('id', 'N/A')}")

# =========================
# 🔍 OBTENER CÓDIGO POR ORDER ID
# =========================
@app.route("/codigo/<order_id>", methods=["GET"])
def obtener_codigo(order_id):
    try:
        conn = get_db()
        row  = conn.execute("SELECT codigo FROM cupones WHERE order_id = ?", (order_id,)).fetchone()
        conn.close()
        if not row:
            return jsonify({"status": "pending", "message": "Código aún no generado"}), 202
        return jsonify({"status": "ok", "codigo": row["codigo"]}), 200
    except Exception as e:
        print("Error en /codigo:", e)
        return jsonify({"status": "error"}), 500

# =========================
# ✅ VALIDAR CUPÓN (API)
# =========================
@app.route("/validar", methods=["POST"])
def validar():
    payload = request.get_json(force=True, silent=True) or {}
    codigo  = payload.get("codigo", "").strip().upper()
    establecimiento_id = session.get("establecimiento_id")

    if not codigo:
        return jsonify({"status": "error", "message": "Código no enviado"}), 400

    try:
        conn   = get_db()
        cupon  = conn.execute("SELECT * FROM cupones WHERE codigo = ?", (codigo,)).fetchone()

        if not cupon:
            conn.close()
            return jsonify({"status": "error", "message": "Código no encontrado"}), 404

        # Si hay sesión de establecimiento, verificar que el cupón pertenece a ese establecimiento
        if establecimiento_id:
            est = conn.execute("SELECT nombre FROM establecimientos WHERE id = ?", (establecimiento_id,)).fetchone()
            if est and est["nombre"].lower() not in (cupon["establecimiento"] or "").lower():
                conn.close()
                return jsonify({"status": "error", "message": "Este cupón no pertenece a tu establecimiento"}), 403

        if cupon["canjeado"]:
            conn.close()
            return jsonify({"status": "invalid", "message": "Este código ya fue canjeado"}), 403

        conn.execute("UPDATE cupones SET canjeado = 1 WHERE codigo = ?", (codigo,))
        conn.commit()
        conn.close()
        return jsonify({"status": "valid", "message": "Código válido y marcado como canjeado", "producto": cupon["producto"]}), 200

    except Exception as e:
        print("Error en /validar:", e)
        return jsonify({"status": "error", "message": "Error interno"}), 500

# =========================
# 🏪 AUTH ESTABLECIMIENTOS
# =========================
@app.route("/registro", methods=["GET", "POST"])
def registro():
    if request.method == "POST":
        nombre   = request.form.get("nombre", "").strip()
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not nombre or not email or not password:
            flash("Todos los campos son obligatorios.", "error")
            return render_template("registro.html")

        fecha_registro    = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        fecha_vencimiento = (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")

        try:
            conn = get_db()
            conn.execute("""
                INSERT INTO establecimientos (nombre, email, password, aprobado, fecha_registro, fecha_vencimiento)
                VALUES (?, ?, ?, 0, ?, ?)
            """, (nombre, email, hash_password(password), fecha_registro, fecha_vencimiento))
            conn.commit()
            conn.close()
            flash("✅ Registro exitoso. Espera la aprobación del administrador.", "success")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("❌ Ese email ya está registrado.", "error")
            return render_template("registro.html")

    return render_template("registro.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        conn = get_db()
        est  = conn.execute(
            "SELECT * FROM establecimientos WHERE email = ? AND password = ?",
            (email, hash_password(password))
        ).fetchone()
        conn.close()

        if not est:
            flash("❌ Email o contraseña incorrectos.", "error")
            return render_template("login.html")

        if not est["aprobado"]:
            flash("⏳ Tu cuenta aún no ha sido aprobada por el administrador.", "warning")
            return render_template("login.html")

        # Verificar vencimiento
        vencimiento = datetime.strptime(est["fecha_vencimiento"], "%Y-%m-%d %H:%M:%S")
        if datetime.now() > vencimiento:
            flash("❌ Tu contrato ha vencido. Contacta a Many Offers para renovar.", "error")
            return render_template("login.html")

        session["establecimiento_id"]     = est["id"]
        session["establecimiento_nombre"] = est["nombre"]
        return redirect(url_for("dashboard"))

    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def dashboard():
    conn = get_db()
    est_id = session["establecimiento_id"]
    est    = conn.execute("SELECT * FROM establecimientos WHERE id = ?", (est_id,)).fetchone()
    nombre = session["establecimiento_nombre"]

    cupones = conn.execute(
        "SELECT * FROM cupones WHERE LOWER(establecimiento) LIKE ? ORDER BY fecha DESC",
        (f"%{nombre.lower()}%",)
    ).fetchall()
    conn.close()

    vendidos  = len(cupones)
    canjeados = sum(1 for c in cupones if c["canjeado"])
    dias_restantes = (datetime.strptime(est["fecha_vencimiento"], "%Y-%m-%d %H:%M:%S") - datetime.now()).days

    return render_template("dashboard.html",
        establecimiento=est,
        cupones=cupones,
        vendidos=vendidos,
        canjeados=canjeados,
        dias_restantes=dias_restantes
    )

@app.route("/web")
@login_required
def web():
    return render_template("validador.html")

# =========================
# 👑 PANEL ADMIN
# =========================
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        user = request.form.get("username", "")
        pwd  = request.form.get("password", "")
        if user == ADMIN_USER and pwd == ADMIN_PASS:
            session["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        flash("❌ Credenciales incorrectas.", "error")
    return render_template("admin_login.html")

@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin_login"))

@app.route("/admin")
@admin_required
def admin_dashboard():
    conn = get_db()
    establecimientos = conn.execute("SELECT * FROM establecimientos ORDER BY fecha_registro DESC").fetchall()
    cupones          = conn.execute("SELECT * FROM cupones ORDER BY fecha DESC").fetchall()
    conn.close()

    total_est        = len(establecimientos)
    aprobados        = sum(1 for e in establecimientos if e["aprobado"])
    total_cupones    = len(cupones)
    total_canjeados  = sum(1 for c in cupones if c["canjeado"])

    return render_template("admin_dashboard.html",
        establecimientos=establecimientos,
        cupones=cupones,
        total_est=total_est,
        aprobados=aprobados,
        total_cupones=total_cupones,
        total_canjeados=total_canjeados,
        now=datetime.now(),
        timedelta=timedelta
    )

@app.route("/admin/aprobar/<int:est_id>")
@admin_required
def admin_aprobar(est_id):
    conn = get_db()
    conn.execute("UPDATE establecimientos SET aprobado = 1 WHERE id = ?", (est_id,))
    conn.commit()
    conn.close()
    flash("✅ Establecimiento aprobado.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/rechazar/<int:est_id>")
@admin_required
def admin_rechazar(est_id):
    conn = get_db()
    conn.execute("DELETE FROM establecimientos WHERE id = ?", (est_id,))
    conn.commit()
    conn.close()
    flash("🗑️ Establecimiento eliminado.", "success")
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/renovar/<int:est_id>")
@admin_required
def admin_renovar(est_id):
    nueva_fecha = (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    conn.execute("UPDATE establecimientos SET fecha_vencimiento = ? WHERE id = ?", (nueva_fecha, est_id))
    conn.commit()
    conn.close()
    flash("🔄 Contrato renovado por 3 meses.", "success")
    return redirect(url_for("admin_dashboard"))

# =========================
# 🚀 ARRANQUE
# =========================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
