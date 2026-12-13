import os, json, base64, time
from datetime import datetime, timezone
from flask import Flask, request, jsonify
import requests
from pymongo import MongoClient
from flask_socketio import SocketIO, emit

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*")

@socketio.on('connect')
def handle_connect():
    print("Bot conectado via SocketIO")
    emit('connected', {'ok': True})

@socketio.on('disconnect')
def handle_disconnect():
    print("Bot desconectou")

@socketio.on('auth_log')
def handle_auth_log(data):
    print(f"Auth log recebido: {data}")
    emit('auth_log_received', {'ok': True})

CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "")
MONGO_URL = os.environ.get("MONGO_URL", "")
REDIRECT_URI = os.environ.get("REDIRECT_URI", "")  # ex: https://teu-cloud.onrender.com/api/auth/callback

# Mongo
mongo = None
db = None
try:
    if MONGO_URL:
        mongo = MongoClient(MONGO_URL)
        try:
            db = mongo.get_default_database()
        except Exception:
            db = mongo["relikia"]
except Exception as e:
    print(f"Erro Mongo init: {e}")
    mongo = None
    db = None

def parse_state(state):
    # tenta 3 formatos: base64(json), json puro, "guild_id:user_id"
    if not state:
        return {}
    try:
        # base64
        padded = state + "=" * (-len(state) % 4)
        decoded = base64.urlsafe_b64decode(padded).decode()
        return json.loads(decoded)
    except Exception:
        pass
    try:
        return json.loads(state)
    except Exception:
        pass
    if ":" in state:
        g, u = state.split(":", 1)
        return {"guild_id": g, "user_id": u}
    if "_" in state:
        g, u = state.split("_", 1)
        return {"guild_id": g, "user_id": u}
    return {"user_id": state}

@app.route("/")
def home():
    return "Cloud online ✅ - Relikia Verification", 200

@app.route("/health")
def health():
    return jsonify({"ok": True, "mongo": bool(mongo)})

@app.route("/api/auth/callback")
def callback():
    code = request.args.get("code")
    state_raw = request.args.get("state", "")
    error = request.args.get("error")

    if error:
        return f"Erro no Discord: {error}", 400
    if not code:
        return "Faltou o code", 400

    state = parse_state(state_raw)
    guild_id = str(state.get("guild_id") or state.get("guildId") or state.get("server_id") or "")
    user_id = str(state.get("user_id") or state.get("userId") or state.get("discord_id") or "")

    # 1. Troca code por token
    data = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    }
    r = requests.post("https://discord.com/api/oauth2/token", data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=15)
    if r.status_code != 200:
        return f"Erro ao trocar code: {r.text}", 400
    token_data = r.json()
    access_token = token_data.get("access_token")

    # 2. Pega dados do usuário
    u = requests.get("https://discord.com/api/users/@me", headers={"Authorization": f"Bearer {access_token}"}, timeout=15)
    if u.status_code != 200:
        return f"Erro ao pegar usuário: {u.text}", 400
    user = u.json()
    discord_id = str(user.get("id"))
    if not user_id:
        user_id = discord_id

    # 3. Tenta colocar no servidor (guilds.join)
    joined = False
    join_error = None
    if guild_id and BOT_TOKEN and access_token:
        jr = requests.put(
            f"https://discord.com/api/guilds/{guild_id}/members/{discord_id}",
            headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
            json={"access_token": access_token},
            timeout=15
        )
        if jr.status_code in (201, 204):
            joined = True
        else:
            join_error = jr.text

    # 4. Salva no Mongo - formato que o bot do Relikia lê
    doc = {
        "guild_id": guild_id,
        "user_id": user_id,
        "discord_id": discord_id,
        "username": user.get("username"),
        "discriminator": user.get("discriminator"),
        "avatar": user.get("avatar"),
        "email": user.get("email"),
        "access_token": access_token,
        "joined": joined,
        "join_error": join_error,
        "verified": True,
        "status": "ok",
        "created_at": datetime.now(timezone.utc),
        "timestamp": int(time.time()),
    }
    try:
        if db is not None:
            # coleção que o bot verifica
            db["auth_logs"].insert_one(doc)
            db["verified_users"].update_one(
                {"guild_id": guild_id, "user_id": user_id},
                {"$set": doc},
                upsert=True
            )
    except Exception as e:
        print(f"Erro Mongo: {e}")
        # mesmo se falhar o Mongo, mostra sucesso pro usuário
        # o bot ainda pode ver pelo /api/auth/logs se usar API

    return f"""
    <html><body style="font-family:sans-serif;text-align:center;padding:50px;background:#111;color:#fff">
    <h1>✅ Verificação concluída!</h1>
    <p>Olá <b>{user.get('username')}</b>, você foi verificado.</p>
    <p>Servidor: {guild_id}<br>ID: {discord_id}<br>Entrou no servidor: {'Sim' if joined else 'Já estava / erro'}</p>
    <p>Pode voltar pro Discord e fechar essa aba.</p>
    </body></html>
    """

@app.route("/api/auth/status")
def status():
    user_id = request.args.get("user_id") or request.args.get("userId")
    guild_id = request.args.get("guild_id") or request.args.get("guildId")
    if db is None:
        return jsonify({"verified": False, "error": "sem mongo"})
    q = {}
    if user_id: q["user_id"] = user_id
    if guild_id: q["guild_id"] = guild_id
    doc = db["verified_users"].find_one(q, {"_id": 0, "access_token": 0})
    return jsonify({"verified": bool(doc), "data": doc})

@app.route("/api/auth/logs")
def logs():
    guild_id = request.args.get("guild_id")
    q = {}
    if guild_id: q["guild_id"] = guild_id
    if db is None:
        return jsonify([])
    docs = list(db["auth_logs"].find(q, {"_id": 0}).sort("created_at", -1).limit(50))
    # converte datetime pra string
    for d in docs:
        if isinstance(d.get("created_at"), datetime):
            d["created_at"] = d["created_at"].isoformat()
    return jsonify(docs)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))    
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)
